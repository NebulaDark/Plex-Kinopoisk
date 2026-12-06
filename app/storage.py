import copy
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import ssl
import tempfile
import threading
import time

DEFAULTS = {
    'language': 'ru', 'kp_key': '', 'tmdb_key': '', 'fanart_key': '', 'omdb_key': '',
    'rating_source': 'kp', 'review_source': 'kp', 'trailer_source': 'all',
    'actors_eng': False, 'poster_priority': 'localized', 'poster_limit': 5,
    'trailer_limit': 5, 'extra_all': True, 'lookup_by_kinopoisk_id': True,
    'desc_show_slogan': False, 'desc_rating_kp': True, 'desc_rating_imdb': True,
    'desc_rating_vote_count': True, 'desc_rating_newline': True,
    'content_rating': 'age', 'collections': True, 'load_staff': True,
    'load_images': True, 'load_similar': True, 'cache_hours': 24,
    'requests_per_second': 2, 'search_pages': 3, 'match_threshold': 85,
    'proxy_url': '', 'provider_ip_allowlist': '',
}
SECRETS = {'kp_key', 'tmdb_key', 'fanart_key', 'omdb_key', 'proxy_url'}
TLS_CERT_LIMIT = 256 * 1024
TLS_KEY_LIMIT = 64 * 1024
ENUMS = {'language': {'ru','en'}, 'rating_source': {'kp','imdb','tmdb','rt'},
         'review_source': {'kp','off'}, 'trailer_source': {'kp','tmdb','all','off'},
         'poster_priority': {'localized','textless','quality'}, 'content_rating': {'age','mpaa','off'}}
RANGES = {'poster_limit': (1,30), 'trailer_limit': (0,30), 'cache_hours': (1,720),
          'requests_per_second': (0.2,10), 'search_pages': (1,10), 'match_threshold': (50,100)}

MAX_PROVIDER_IP_NETWORKS = 64
MAX_PROVIDER_IP_ALLOWLIST_LENGTH = 4096


def normalize_provider_ip_allowlist(value):
    if not isinstance(value, str) or len(value) > MAX_PROVIDER_IP_ALLOWLIST_LENGTH:
        raise ValueError('invalid_provider_ip_allowlist')
    entries = [part.strip() for part in re.split(r'[\s,]+', value) if part.strip()]
    if len(entries) > MAX_PROVIDER_IP_NETWORKS:
        raise ValueError('invalid_provider_ip_allowlist')
    networks = []
    for entry in entries:
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            raise ValueError('invalid_provider_ip_allowlist') from None
        canonical = str(network)
        if canonical not in networks:
            networks.append(canonical)
    return '\n'.join(networks)



class Store:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = threading.RLock()
        self.path = self.directory / 'settings.json'
        self.tls_path = self.directory / 'tls.json'
        self.settings = copy.deepcopy(DEFAULTS)
        if self.path.exists():
            loaded = json.loads(self.path.read_text())
            if not isinstance(loaded, dict):
                raise RuntimeError('invalid_saved_settings')
            if 'provider_ip_allowlist' in loaded:
                try:
                    loaded['provider_ip_allowlist'] = normalize_provider_ip_allowlist(
                        loaded['provider_ip_allowlist']
                    )
                except ValueError:
                    raise RuntimeError('invalid_saved_provider_ip_allowlist') from None
            self.settings.update(loaded)
        token_path = self.directory / 'admin-token'
        if not token_path.exists():
            self.atomic(token_path, secrets.token_urlsafe(32))
        self.admin_token = token_path.read_text().strip()
        self.db = sqlite3.connect(self.directory/'cache.sqlite3', check_same_thread=False)
        self.db.executescript('CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT, expires REAL);'
                             'CREATE TABLE IF NOT EXISTS mappings (hint TEXT PRIMARY KEY, kp INTEGER);'
                             'CREATE TABLE IF NOT EXISTS events (ts REAL, source TEXT, code TEXT);'
                             'CREATE TABLE IF NOT EXISTS request_logs (ts REAL, method TEXT, path TEXT, status INTEGER);')
        self.db.commit()

    @staticmethod
    def atomic(path, text):
        tmp = path.with_suffix('.tmp')
        fd = os.open(tmp, os.O_WRONLY|os.O_CREAT|os.O_TRUNC, 0o600)
        if hasattr(os, 'fchmod'):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def get(self):
        with self.lock:
            return copy.deepcopy(self.settings)

    def public(self):
        conf = self.get()
        for key in SECRETS:
            conf[key + '_configured'] = bool(conf.pop(key, ''))
        return conf

    def update(self, patch):
        if not isinstance(patch, dict) or set(patch) - set(DEFAULTS):
            raise ValueError('invalid_settings')
        from urllib.parse import urlsplit
        with self.lock:
            conf = self.get()
            for k,v in patch.items():
                if k in SECRETS:
                    if not isinstance(v,str) or len(v)>2048: raise ValueError('invalid_'+k)
                    # Blank means keep; explicit null is not accepted. UI uses clear endpoint.
                    if not v: continue
                elif k=='provider_ip_allowlist':
                    v=normalize_provider_ip_allowlist(v)
                elif k in ENUMS:
                    if v not in ENUMS[k]: raise ValueError('invalid_'+k)
                elif k in RANGES:
                    lo,hi=RANGES[k]
                    if isinstance(v,bool) or not isinstance(v,(float,int)) or not lo<=v<=hi: raise ValueError('invalid_'+k)
                    if k!='requests_per_second' and int(v)!=v: raise ValueError('invalid_'+k)
                elif isinstance(DEFAULTS[k],bool) and not isinstance(v,bool):
                    raise ValueError('invalid_'+k)
                if k=='proxy_url' and v:
                    u=urlsplit(v)
                    if u.scheme not in {'http','https'} or not u.hostname: raise ValueError('invalid_proxy_url')
                conf[k]=v
            self.atomic(self.path, json.dumps(conf, ensure_ascii=False, indent=2))
            self.settings=conf
            self.db.execute('DELETE FROM cache')
            self.db.commit()

    def clear_secret(self, name):
        if name not in SECRETS: raise ValueError('invalid_secret')
        with self.lock:
            self.settings[name]=''
            self.atomic(self.path,json.dumps(self.settings,ensure_ascii=False,indent=2))
            self.db.execute('DELETE FROM cache'); self.db.commit()

    def tls_configured(self):
        return self.tls_path.is_file()

    def tls_material(self):
        try:
            value = json.loads(self.tls_path.read_text(encoding='utf-8'))
            certificate, private_key = value['certificate'], value['private_key']
        except (OSError, ValueError, KeyError, TypeError):
            raise RuntimeError('invalid_saved_tls_config') from None
        if not isinstance(certificate, str) or not isinstance(private_key, str):
            raise RuntimeError('invalid_saved_tls_config')
        return certificate, private_key

    def save_tls(self, certificate, private_key):
        if not isinstance(certificate, str) or not isinstance(private_key, str):
            raise ValueError('invalid_tls_material')
        certificate = certificate.strip() + '\n'
        private_key = private_key.strip() + '\n'
        if len(certificate.encode('utf-8')) > TLS_CERT_LIMIT or len(private_key.encode('utf-8')) > TLS_KEY_LIMIT:
            raise ValueError('tls_material_too_large')
        if '-----BEGIN CERTIFICATE-----' not in certificate:
            raise ValueError('invalid_tls_certificate')
        if not re.search(r'-----BEGIN (?:RSA |EC )?PRIVATE KEY-----', private_key):
            raise ValueError('invalid_tls_private_key')

        # Validate the pair before replacing the active stored configuration.
        # Temporary files are private and removed immediately after OpenSSL loads them.
        with tempfile.TemporaryDirectory(prefix='plex-kinopois-tls-') as temp_dir:
            cert_path = Path(temp_dir) / 'fullchain.pem'
            key_path = Path(temp_dir) / 'privkey.pem'
            self.atomic(cert_path, certificate)
            self.atomic(key_path, private_key)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            try:
                context.load_cert_chain(str(cert_path), str(key_path))
            except (ssl.SSLError, OSError):
                raise ValueError('invalid_tls_pair') from None

        with self.lock:
            self.atomic(self.tls_path, json.dumps(
                {'certificate': certificate, 'private_key': private_key},
                ensure_ascii=False,
            ))

    def clear_tls(self):
        with self.lock:
            try:
                self.tls_path.unlink()
            except FileNotFoundError:
                pass

    def tls_fingerprint(self):
        certificate, private_key = self.tls_material()
        return hashlib.sha256(
            (certificate + '\0' + private_key).encode('utf-8')
        ).hexdigest()

    def provider_ip_allowed(self, client_ip):
        value = self.get().get('provider_ip_allowlist', '')
        if not value:
            return True
        try:
            address = ipaddress.ip_address(client_ip)
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                address = address.ipv4_mapped
            networks = [ipaddress.ip_network(entry) for entry in value.splitlines()]
        except ValueError:
            return False
        return any(address.version == network.version and address in network for network in networks)

    def cached(self, key):
        with self.lock:
            row=self.db.execute('SELECT value FROM cache WHERE key=? AND expires>?',(key,time.time())).fetchone()
            return json.loads(row[0]) if row else None

    def put(self, key, value, ttl):
        with self.lock:
            self.db.execute('INSERT OR REPLACE INTO cache VALUES (?,?,?)',(key,json.dumps(value),time.time()+ttl))
            self.db.execute('DELETE FROM cache WHERE expires<?',(time.time(),))
            self.db.commit()

    def event(self, source, code):
        with self.lock:
            self.db.execute('INSERT INTO events VALUES (?,?,?)',(time.time(),source,str(code)))
            self.db.execute('DELETE FROM events WHERE rowid NOT IN (SELECT rowid FROM events ORDER BY ts DESC LIMIT 100)')
            self.db.commit()

    def diagnostics(self):
        with self.lock:
            return {'cache_entries': self.db.execute('SELECT count(*) FROM cache').fetchone()[0],
                    'events': [dict(zip(['time','source','code'],r)) for r in self.db.execute('SELECT * FROM events ORDER BY ts DESC LIMIT 20')]}

    def request_log(self, method, path, status):
        # Store only the method and URL path. Queries, headers and bodies may
        # contain API keys or administrator credentials and are never retained.
        api_paths={'/api/login','/api/logout','/api/settings','/api/clear-secret','/api/check',
                   '/api/mappings','/api/preview','/api/cache-clear','/api/tls','/api/clear-tls'}
        provider_path=re.fullmatch(
            r'/providers/(movies|shows)(?:/providers/\1)?(?:/library/metadata(?:/(?:matches|kp-\d+'
            r'(?:-s\d+(?:-e\d+)?)?(?:/(?:children|grandchildren|images|extras))?))?)?',str(path))
        if path not in api_paths and not provider_path:
            return
        safe_path=''.join(c for c in str(path)[:500] if c>=' ' and c!='\x7f')
        with self.lock:
            self.db.execute('INSERT INTO request_logs VALUES (?,?,?,?)',
                            (time.time(),str(method)[:12],safe_path,int(status)))
            self.db.execute('DELETE FROM request_logs WHERE rowid NOT IN '
                            '(SELECT rowid FROM request_logs ORDER BY ts DESC LIMIT 250)')
            self.db.commit()

    def logs(self, limit=100):
        with self.lock:
            rows=self.db.execute('SELECT ts,method,path,status FROM request_logs ORDER BY ts DESC LIMIT ?',
                                 (limit,)).fetchall()
        return [dict(zip(['time','method','path','status'],r)) for r in rows]

    def mappings(self):
        with self.lock:
            return dict(self.db.execute('SELECT hint,kp FROM mappings'))

    def map(self,hint,kp):
        if not isinstance(hint,str) or not hint.strip() or len(hint)>500: raise ValueError('invalid_hint')
        with self.lock:
            if kp is None: self.db.execute('DELETE FROM mappings WHERE hint=?',(hint.strip(),))
            else:
                if isinstance(kp,bool) or not isinstance(kp,int) or not 0<kp<10**10: raise ValueError('invalid_id')
                self.db.execute('INSERT OR REPLACE INTO mappings VALUES (?,?)',(hint.strip(),kp))
            self.db.commit()
