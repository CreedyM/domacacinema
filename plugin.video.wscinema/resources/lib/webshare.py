# -*- coding: utf-8 -*-
"""Klient pre oficiálne API Webshare.cz (https://webshare.cz/apidoc/)."""
import hashlib
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

API = 'https://webshare.cz/api/'
USER_AGENT = 'Mozilla/5.0 (Kodi; Domaca Cinema) Python-urllib'
TIMEOUT = 20

_ITOA64 = './0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz'


class WebshareError(Exception):
    def __init__(self, message, code=None):
        Exception.__init__(self, message)
        self.code = code


def md5crypt(password, salt, magic=b'$1$'):
    """Čistá implementácia MD5-crypt ($1$) – modul crypt na Androide ani v Pythone 3.13 nie je."""
    if salt.startswith(magic):
        salt = salt[len(magic):]
    salt = salt.split(b'$', 1)[0][:8]

    ctx = password + magic + salt
    final = hashlib.md5(password + salt + password).digest()
    pl = len(password)
    while pl > 0:
        ctx += final[:min(16, pl)]
        pl -= 16
    i = len(password)
    while i:
        ctx += b'\x00' if i & 1 else password[:1]
        i >>= 1
    final = hashlib.md5(ctx).digest()

    for i in range(1000):
        c = password if i & 1 else final
        if i % 3:
            c += salt
        if i % 7:
            c += password
        c += final if i & 1 else password
        final = hashlib.md5(c).digest()

    def to64(v, n):
        out = ''
        for _ in range(n):
            out += _ITOA64[v & 0x3f]
            v >>= 6
        return out

    f = final
    res = ''
    for a, b, c in ((0, 6, 12), (1, 7, 13), (2, 8, 14), (3, 9, 15), (4, 10, 5)):
        res += to64((f[a] << 16) | (f[b] << 8) | f[c], 4)
    res += to64(f[11], 2)
    return magic + salt + b'$' + res.encode('ascii')


class Webshare(object):
    def __init__(self, username='', password='', token='', device_uuid='', on_token=None, logger=None):
        self.logger = logger
        self.username = username or ''
        self.password = password or ''
        self.token = token or ''
        self.device_uuid = device_uuid or ''
        self.on_token = on_token

    # ---------------------------------------------------------------- HTTP
    def _post(self, endpoint, data):
        body = urllib.parse.urlencode(data).encode('utf-8')
        req = urllib.request.Request(API + endpoint + '/', data=body, headers={
            'User-Agent': USER_AGENT,
            'Accept': 'text/xml; charset=UTF-8',
            'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
            'X-Requested-With': 'XMLHttpRequest',
            'Referer': 'https://webshare.cz/',
        })
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read()
        if self.logger:
            safe = dict((k, v) for k, v in data.items() if k not in ('password', 'digest', 'wst'))
            self.logger('API %s %s -> HTTP %s: %s' % (endpoint, safe, resp.status,
                        raw[:1500].decode('utf-8', 'replace')))
        try:
            return ET.fromstring(raw)
        except ET.ParseError:
            raise WebshareError('Neplatná odpoveď servera Webshare', 'BAD_XML')

    def _call(self, endpoint, data, auth=True, retry=True):
        payload = dict(data)
        if auth and self.token:
            payload['wst'] = self.token
        root = self._post(endpoint, payload)
        if root.findtext('status') == 'OK':
            return root
        code = root.findtext('code') or ''
        message = root.findtext('message') or code or 'Neznáma chyba'
        # Token mohol expirovať – raz sa prihlásime nanovo a skúsime znova.
        not_auth = any(h in message.lower() for h in ('unavailable', 'not found', 'removed', 'too many', 'limit'))
        if auth and retry and self.has_credentials() and not not_auth:
            self.login()
            return self._call(endpoint, data, auth=True, retry=False)
        raise WebshareError(message, code)

    # ---------------------------------------------------------------- účet
    def has_credentials(self):
        return bool(self.username and self.password)

    def login(self):
        if not self.has_credentials():
            raise WebshareError('V nastaveniach chýba meno alebo heslo k Webshare', 'NO_CREDENTIALS')
        salt = self._call('salt', {'username_or_email': self.username},
                          auth=False, retry=False).findtext('salt') or ''
        pw_hash = hashlib.sha1(md5crypt(self.password.encode('utf-8'),
                                        salt.encode('utf-8'))).hexdigest()
        digest = hashlib.md5((self.username + ':Webshare:' + self.password)
                             .encode('utf-8')).hexdigest()
        root = self._call('login', {
            'username_or_email': self.username,
            'password': pw_hash,
            'digest': digest,
            'keep_logged_in': 1,
        }, auth=False, retry=False)
        self.token = root.findtext('token') or ''
        if not self.token:
            raise WebshareError('Prihlásenie zlyhalo', 'NO_TOKEN')
        if self.on_token:
            self.on_token(self.token)
        return self.token

    def ensure_login(self):
        if not self.token and self.has_credentials():
            self.login()

    def user_data(self):
        self.ensure_login()
        root = self._call('user_data', {})
        return dict((child.tag, child.text or '') for child in root)

    # ---------------------------------------------------------------- súbory
    def search(self, what, sort='', limit=100, offset=0, category='video'):
        self.ensure_login()
        root = self._call('search', {
            'what': what,
            'category': category,
            'sort': sort,
            'limit': limit,
            'offset': offset,
            'maybe_removed': 'true',
        })
        files = []
        for node in root.findall('file'):
            files.append(dict((child.tag, child.text or '') for child in node))
        try:
            total = int(root.findtext('total') or 0)
        except ValueError:
            total = len(files)
        return total, files

    def file_link(self, ident, download=False):
        self.ensure_login()
        root = self._call('file_link', {
            'ident': ident,
            'download_type': 'file_download' if download else 'video_stream',
            'device_uuid': self.device_uuid,
            'force_https': 1,
        })
        link = root.findtext('link')
        if not link:
            raise WebshareError('Webshare nevrátil odkaz na prehratie', 'NO_LINK')
        return link

    def file_info(self, ident):
        root = self._call('file_info', {'ident': ident})
        return dict((child.tag, child.text or '') for child in root)
