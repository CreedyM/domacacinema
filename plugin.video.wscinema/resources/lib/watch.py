# -*- coding: utf-8 -*-
"""Pamäť pozerania (pozícia, videné) a dočasne nedostupných súborov – zdieľa plugin aj služba."""
import json
import os
import time

MAX_ENTRIES = 600
BAD_TTL = 6 * 3600
WATCHED_RATIO = 0.9


def _load(path):
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            return json.load(fh)
    except (IOError, OSError, ValueError):
        return {}


def _save(path, data):
    folder = os.path.dirname(path)
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, path)


def key_for(p, ident=''):
    """m:<tmdb> pre film, e:<tmdb>:<s>:<e> pre diel, f:<ident> pre súbor bez katalógu."""
    k, tid = p.get('k'), p.get('id')
    if k == 'movie' and tid:
        return 'm:%s' % tid
    if k == 'tv' and tid and p.get('s') not in (None, '') and p.get('e') not in (None, ''):
        return 'e:%s:%s:%s' % (tid, int(p['s']), int(p['e']))
    return 'f:%s' % (ident or p.get('ident', ''))


def fmt_time(sec):
    sec = int(sec or 0)
    return '%d:%02d:%02d' % (sec // 3600, sec % 3600 // 60, sec % 60)


class WatchStore(object):
    def __init__(self, profile):
        self.path = os.path.join(profile, 'watch.json')

    def all(self):
        return _load(self.path)

    def get(self, key):
        return self.all().get(key)

    def update(self, key, **fields):
        data = self.all()
        entry = data.get(key, {})
        entry.update(fields)
        entry['time'] = time.time()
        data[key] = entry
        if len(data) > MAX_ENTRIES:
            for old in sorted(data, key=lambda k: data[k].get('time', 0))[:len(data) - MAX_ENTRIES]:
                data.pop(old, None)
        _save(self.path, data)
        return entry

    def remove(self, key):
        data = self.all()
        if data.pop(key, None) is not None:
            _save(self.path, data)

    def progress(self, pos, total):
        """Uloží pozíciu; vráti True, ak je to už „videné“."""
        return bool(total) and pos / float(total) >= WATCHED_RATIO

    def state(self, key):
        """('watched', 0) / ('progress', percento) / (None, 0)"""
        e = self.get(key) if isinstance(key, str) else key
        if not e:
            return None, 0
        if e.get('watched'):
            return 'watched', 100
        total, pos = e.get('total') or 0, e.get('pos') or 0
        if total and pos > 60:
            return 'progress', int(100 * pos / total)
        return None, 0


class BadFiles(object):
    """Súbory, ktoré Webshare hlásil ako dočasne nedostupné – na pár hodín ich odsunieme dole."""

    def __init__(self, profile):
        self.path = os.path.join(profile, 'bad_files_v2.json')  # v2: staré nesprávne značky (limit účtu) sa zahodia
        self._data = None

    def _fresh(self):
        now = time.time()
        return dict((k, v) for k, v in _load(self.path).items() if now - v < BAD_TTL)

    def add(self, ident):
        data = self._fresh()
        data[ident] = time.time()
        _save(self.path, data)
        self._data = data

    def is_bad(self, ident):
        if self._data is None:
            self._data = self._fresh()
        return ident in self._data
