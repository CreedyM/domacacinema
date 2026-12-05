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

from resources.lib import tmdb as tmdb_api
from resources.lib.watch import WatchStore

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
        except RuntimeError:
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


MONITOR = xbmc.Monitor()

if __name__ == '__main__':
    player = Player()
    log('spustená')
    while not MONITOR.abortRequested():
        if MONITOR.waitForAbort(2):
            break
        player.tick()
    if player.current:
        player.save(player.store.progress(player.pos, player.total))
