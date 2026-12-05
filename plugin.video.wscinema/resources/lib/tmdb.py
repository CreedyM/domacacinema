# -*- coding: utf-8 -*-
"""Malý klient pre The Movie Database (TMDB) API v3 so súborovou cache."""
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

API = 'https://api.themoviedb.org/3/'
IMG = 'https://image.tmdb.org/t/p/'
TIMEOUT = 15


class TMDBError(Exception):
    pass


def image(path, size='w500'):
    return IMG + size + path if path else ''


class TMDB(object):
    def __init__(self, key, lang='sk-SK', cache_dir=None, logger=None):
        self.key = (key or '').strip()
        self.lang = lang
        self.cache_dir = cache_dir
        self.logger = logger
        if cache_dir and not os.path.isdir(cache_dir):
            try:
                os.makedirs(cache_dir)
            except OSError:
                self.cache_dir = None

    def _cache_path(self, url):
        if not self.cache_dir:
            return None
        return os.path.join(self.cache_dir, hashlib.md5(url.encode('utf-8')).hexdigest() + '.json')

    def get(self, path, params=None, ttl=6 * 3600):
        params = dict(params or {})
        params.setdefault('language', self.lang)
        params = dict((k, v) for k, v in params.items() if v not in (None, ''))
        headers = {'Accept': 'application/json', 'User-Agent': 'Domaca Cinema (Kodi)'}
        # v4 "Read Access Token" je dlhý JWT, v3 kľúč má 32 znakov
        if len(self.key) > 40:
            headers['Authorization'] = 'Bearer ' + self.key
        else:
            params['api_key'] = self.key
        url = API + path + '?' + urllib.parse.urlencode(sorted(params.items()))

        cache_file = self._cache_path(url)
        if cache_file and ttl and os.path.exists(cache_file) and \
                time.time() - os.path.getmtime(cache_file) < ttl:
            try:
                with open(cache_file, 'r', encoding='utf-8') as fh:
                    return json.load(fh)
            except (IOError, OSError, ValueError):
                pass

        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                data = json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise TMDBError('Neplatný TMDB API kľúč – skontroluj ho v nastaveniach')
            if exc.code == 404:
                raise TMDBError('TMDB: položka sa nenašla')
            raise TMDBError('TMDB vrátil chybu %d' % exc.code)

        if cache_file:
            try:
                with open(cache_file, 'w', encoding='utf-8') as fh:
                    json.dump(data, fh, ensure_ascii=False)
            except (IOError, OSError):
                pass
        return data

    def clear_cache(self):
        if not self.cache_dir or not os.path.isdir(self.cache_dir):
            return 0
        count = 0
        for name in os.listdir(self.cache_dir):
            if name.endswith('.json'):
                try:
                    os.remove(os.path.join(self.cache_dir, name))
                    count += 1
                except OSError:
                    pass
        return count
