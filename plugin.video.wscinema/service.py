# -*- coding: utf-8 -*-
"""Domáca Cinema – služba na pozadí: pamätá si pozíciu, označí videné a ponúkne ďalší diel."""
import datetime
import json
import os
from urllib.parse import urlencode

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

import time

from resources.lib import parser
from resources.lib import tmdb as tmdb_api
from resources.lib.watch import WatchStore
from resources.lib.webshare import Webshare, WebshareError

ADDON = xbmcaddon.Addon()
NAME = ADDON.getAddonInfo('name')
PROFILE = xbmcvfs.translatePath(ADDON.getAddonInfo('profile'))
PROP = 'wscinema.playing'
PLUGIN = 'plugin://plugin.video.wscinema/'
SAVE_EVERY = 20
LANG_CODES = {
    'cs': ('cze', 'ces', 'cs', 'czech', 'cestina', 'čeština', 'cesky', 'česky'),
    'sk': ('slo', 'slk', 'sk', 'slovak', 'slovencina', 'slovenčina', 'slovensky'),
}
AUDIO_ORDER = [['cs', 'sk'], ['sk', 'cs'], []]       # podľa nastavenia audio_pref
STILL_THERE = [0, 2, 3, 4, 5]                      # po koľkých dieloch za sebou sa opýtať
REFRESH_CONTENT = ('movies', 'tvshows', 'seasons', 'episodes')


def log(msg):
    xbmc.log('[%s služba] %s' % (NAME, msg), xbmc.LOGINFO)


def get_tmdb():
    key = ADDON.getSetting('tmdb_key').strip()
    if not key:
        return None
    lang = ['sk-SK', 'cs-CZ'][int(ADDON.getSetting('tmdb_lang') or 0)]
    return tmdb_api.TMDB(key, lang, os.path.join(PROFILE, 'cache'))


def next_episode(info):
    """Nasledujúci vydaný diel podľa TMDB: (s, e, názov, dĺžka) alebo None."""
    t = get_tmdb()
    if not t or not info.get('id'):
        return None
    tid, s, e = info['id'], int(info['s']), int(info['e'])
    today = datetime.date.today().isoformat()
    try:
        season = t.get('tv/%s/season/%s' % (tid, s), ttl=12 * 3600)
        for ep in season.get('episodes', []):
            if ep.get('episode_number') == e + 1 and (ep.get('air_date') or '9999') <= today:
                return s, e + 1, ep.get('name') or '', ep.get('runtime') or 0
        show = t.get('tv/%s' % tid, ttl=86400)
        if any(x.get('season_number') == s + 1 for x in show.get('seasons', [])):
            season = t.get('tv/%s/season/%s' % (tid, s + 1), ttl=12 * 3600)
            for ep in season.get('episodes', []):
                if ep.get('episode_number') == 1 and (ep.get('air_date') or '9999') <= today:
                    return s + 1, 1, ep.get('name') or '', ep.get('runtime') or 0
    except tmdb_api.TMDBError as exc:
        log('TMDB: %s' % exc)
    return None


def lang_of(stream_name):
    """'cze', 'Czech', 'cze - AC3 5.1' -> 'cs'; nič -> None."""
    words = (stream_name or '').lower().replace('-', ' ').replace('(', ' ').replace(')', ' ').split()
    for lang, codes in LANG_CODES.items():
        if any(w in codes for w in words):
            return lang
    return None


def setting_index(key, options):
    try:
        return options[int(ADDON.getSetting(key) or 0)]
    except (ValueError, IndexError):
        return options[0]


class Player(xbmc.Player):
    def __init__(self):
        xbmc.Player.__init__(self)
        self.store = WatchStore(PROFILE)
        self.chain = 0          # koľko dielov za sebou sa pustilo samo (ďalší diel)
        self.current = None
        self.pos = 0
        self.total = 0
        self.last_save = 0

    # -------------------------------------------------------------- udalosti
    def onAVStarted(self):
        win = xbmcgui.Window(10000)
        raw = win.getProperty(PROP)
        win.clearProperty(PROP)
        self.current = None
        if not raw:
            return
        try:
            self.current = json.loads(raw)
        except ValueError:
            return
        self.pos, self.total = 0, 0
        self.chain = self.chain + 1 if self.current.get('auto') else 0
        self.pick_streams()
        seek = float(self.current.get('seek') or 0)
        if seek > 0:
            xbmc.sleep(500)
            try:
                self.seekTime(seek)
                log('Pokračujem od %d s' % seek)
            except RuntimeError:
                pass

    def pick_streams(self):
        """Zapne CZ/SK zvuk; keď nie je, zapne CZ/SK titulky."""
        order = setting_index('audio_pref', AUDIO_ORDER)
        if not order:
            return
        try:
            xbmc.sleep(300)
            audio = self.getAvailableAudioStreams() or []
            subs = self.getAvailableSubtitleStreams() or []
        except Exception:  # bez informácií o stopách nič nemeníme
            return
        for lang in order:
            for i, name in enumerate(audio):
                if lang_of(name) == lang:
                    if len(audio) > 1:
                        self.setAudioStream(i)
                        log('Zvuk: %s' % name)
                    if ADDON.getSetting('subs_auto') != 'false':
                        self.showSubtitles(False)
                    return
        if ADDON.getSetting('subs_auto') == 'false':
            return
        for lang in order:
            for i, name in enumerate(subs):
                if lang_of(name) == lang:
                    self.setSubtitleStream(i)
                    self.showSubtitles(True)
                    log('Titulky: %s' % name)
                    return

    def onPlayBackStopped(self):
        self.finish(ended=False)

    def onPlayBackEnded(self):
        self.finish(ended=True)

    def onPlayBackError(self):
        self.current = None

    # -------------------------------------------------------------- logika
    def tick(self):
        if not self.current or not self.isPlayingVideo():
            return
        try:
            self.pos = self.getTime()
            self.total = self.getTotalTime() or self.total
        except RuntimeError:
            return
        self.last_save += 1
        if self.last_save >= SAVE_EVERY // 2:
            self.last_save = 0
            self.save(False)

    def save(self, watched):
        c = self.current
        if not c or not self.total:
            return
        fields = dict((k, c.get(k)) for k in ('k', 'id', 't', 'o', 's', 'e', 'en', 'y', 'rt',
                                              'ident', 'title', 'poster', 'fanart'))
        if watched:
            fields.update({'watched': True, 'pos': 0, 'total': self.total})
        else:
            fields.update({'watched': False, 'pos': self.pos, 'total': self.total})
        self.store.update(c['key'], **fields)

    def finish(self, ended):
        c = self.current
        self.current = None
        if not c:
            return
        watched = ended or self.store.progress(self.pos, self.total)
        self.current = c
        self.save(watched)
        self.current = None
        log('%s %s – %s' % ('Videné' if watched else 'Uložená pozícia', c.get('key'),
                            '' if watched else int(self.pos)))
        if watched and c.get('k') == 'tv' and ADDON.getSetting('next_episode') != 'false':
            self.offer_next(c)
        self.refresh_marks()

    def refresh_marks(self):
        """Po zastavení obnoví iba zoznamy so značkami videného (✓, ▶ %).
        Zoznam verzií sa neobnovuje – na Mi Boxe by sa znova spustilo hľadanie na Webshare
        a Kodi by medzitým ukazoval len pozadie bez zoznamu."""
        for _ in range(30):  # počkať, kým sa zavrie video (max 3 s)
            if not xbmc.getCondVisibility('Window.IsActive(fullscreenvideo)'):
                break
            xbmc.sleep(100)
        xbmc.sleep(300)
        path = xbmc.getInfoLabel('Container.FolderPath')
        if not path.startswith(PLUGIN):
            return
        content = xbmc.getInfoLabel('Container.Content')
        if content in REFRESH_CONTENT or 'action=continue' in path:
            xbmc.executebuiltin('Container.Refresh')

    def offer_next(self, c):
        nxt = next_episode(c)
        if not nxt:
            return
        s, e, name, runtime = nxt
        label = 'S%02dE%02d %s' % (s, e, name)
        limit = setting_index('still_there', STILL_THERE)
        if limit and self.chain + 1 >= limit:
            if not xbmcgui.Dialog().yesno('Si tu ešte?',
                                          'Pozeráš už %d %s za sebou.\nPustiť ďalší: %s?' % (
                                              self.chain + 1, 'diely' if self.chain + 1 < 5 else 'dielov', label),
                                          nolabel='Nie, stačilo', yeslabel='Áno, pokračovať'):
                self.chain = 0
                return
            self.chain = -1   # po potvrdení sa počíta odznova
        wait = 10
        dlg = xbmcgui.DialogProgress()
        dlg.create('Ďalší diel', '%s\n%s' % (c.get('t', ''), label))
        cancelled = False
        for i in range(wait * 4):
            if dlg.iscanceled() or MONITOR.abortRequested():
                cancelled = True
                break
            dlg.update(int(100 * i / (wait * 4)), '%s\n%s\nSpúšťam o %d s… (Zrušiť = nie)'
                       % (c.get('t', ''), label, wait - i // 4))
            xbmc.sleep(250)
        dlg.close()
        if cancelled:
            return
        params = {'action': 'episode_play', 'id': c['id'], 's': s, 'e': e, 't': c.get('t', ''),
                  'o': c.get('o', ''), 'en': name, 'rt': runtime, 'auto': 1}
        xbmc.executebuiltin('PlayMedia(%s?%s)' % (PLUGIN, urlencode(params)))


FOLLOW_EVERY = 6 * 3600
FOLLOW_FIRST = 120


def _load(name):
    try:
        with open(os.path.join(PROFILE, name), 'r', encoding='utf-8') as fh:
            return json.load(fh)
    except (IOError, OSError, ValueError):
        return {}


def _save(name, data):
    try:
        with open(os.path.join(PROFILE, name), 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False)
    except (IOError, OSError):
        pass


def ws_client():
    user = ADDON.getSetting('username').strip()
    if not user or not ADDON.getSetting('password'):
        return None
    token = ADDON.getSetting('wst') if ADDON.getSetting('wst_user') == user else ''

    def on_token(t):
        ADDON.setSetting('wst', t)
        ADDON.setSetting('wst_user', user)
    return Webshare(user, ADDON.getSetting('password'), token, ADDON.getSetting('device_uuid'), on_token)


def episode_on_webshare(client, names, s, e):
    words_sets = []
    for n in names:
        main = (n or '').split(':')[0]
        w = [x for x in parser.normalize(main).split() if x not in ('the', 'a', 'an') and (len(x) > 1 or x.isdigit())]
        if w and w not in words_sets:
            words_sets.append(w)
    for words in words_sets:
        for code in ('s%02de%02d' % (s, e), '%dx%02d' % (s, e)):
            try:
                _, files = client.search('%s %s' % (' '.join(words), code), limit=50)
            except (WebshareError, OSError):
                return False
            for f in files:
                m = parser.analyze(f.get('name', ''))
                part = parser.title_part(f.get('name', ''))
                if m['episode'] == (s, e) and all((' %s ' % w) in part for w in words):
                    return True
    return False


def check_followed():
    """Pri sledovaných seriáloch zistí, či je najnovší vydaný diel už na Webshare, a upozorní."""
    follow = _load('follow.json')
    t = get_tmdb()
    client = ws_client()
    if not follow or not t or not client:
        return
    changed = False
    for tid, f in follow.items():
        if MONITOR.abortRequested():
            break
        try:
            d = t.get('tv/%s' % tid, ttl=6 * 3600)
        except tmdb_api.TMDBError:
            continue
        last = d.get('last_episode_to_air') or {}
        s, e = last.get('season_number'), last.get('episode_number')
        if not s or not e or [s, e] == f.get('notified'):
            continue
        names = [d.get('name'), d.get('original_name')]
        if episode_on_webshare(client, names, s, e):
            f['notified'] = [s, e]
            changed = True
            title = d.get('name') or f.get('t', '')
            log('Nový diel na Webshare: %s S%02dE%02d' % (title, s, e))
            xbmcgui.Dialog().notification('Nový diel na Webshare', '%s  S%02dE%02d' % (title, s, e),
                                          tmdb_api.image(d.get('poster_path'), 'w185') or xbmcgui.NOTIFICATION_INFO,
                                          10000)
            xbmc.sleep(11000)
    if changed:
        _save('follow.json', follow)


MONITOR = xbmc.Monitor()

if __name__ == '__main__':
    player = Player()
    log('spustená')
    next_follow = time.time() + FOLLOW_FIRST
    while not MONITOR.abortRequested():
        if MONITOR.waitForAbort(2):
            break
        player.tick()
        if time.time() >= next_follow and not player.isPlayingVideo():
            next_follow = time.time() + FOLLOW_EVERY
            try:
                check_followed()
            except Exception as exc:  # služba nesmie spadnúť
                log('Kontrola sledovaných zlyhala: %s' % exc)
    if player.current:
        player.save(player.store.progress(player.pos, player.total))
