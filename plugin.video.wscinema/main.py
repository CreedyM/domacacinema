# -*- coding: utf-8 -*-
"""Domáca Cinema – katalóg filmov a seriálov (TMDB) s prehrávaním z Webshare.cz."""
import datetime
import re
import urllib.request
import json
import os
import sys
import time
import uuid
from urllib.error import URLError
from urllib.parse import parse_qsl, urlencode

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

from resources.lib import parser
from resources.lib import tmdb as tmdb_api
from resources.lib.tmdb import TMDBError
from resources.lib.webshare import Webshare, WebshareError
from resources.lib.watch import WatchStore, BadFiles, key_for, fmt_time

ADDON = xbmcaddon.Addon()
NAME = ADDON.getAddonInfo('name')
BASE = sys.argv[0]
HANDLE = int(sys.argv[1]) if len(sys.argv) > 1 else -1
PARAMS = dict(parse_qsl(sys.argv[2][1:])) if len(sys.argv) > 2 else {}
PROFILE = xbmcvfs.translatePath(ADDON.getAddonInfo('profile'))
ADDON_PATH = xbmcvfs.translatePath(ADDON.getAddonInfo('path'))
FANART = os.path.join(ADDON_PATH, 'resources', 'fanart_dc.jpg')
# vzhľad služieb: farba značky (ARGB) a vlastné tmavé pozadie resources/media/brand/<id>.jpg
BRAND = {'8': 'FFE50914', '350': 'FFC9CED3', '337': 'FF3B7BFF', '1899': 'FF3D6BFF', '119': 'FF00A8E1',
         '1773': 'FF9A6BFF', '2536': 'FFFF3FA4', '627': 'FFB36BFF', '1928': 'FFFF4040', '381': 'FFE0E0E0',
         '386': 'FFF5B700', '2303': 'FF3D8BFF', '15': 'FF1CE783', '43': 'FF00B7EB', '526': 'FFFFB800',
         '34': 'FFC9A227', '151': 'FF33B5E8', '283': 'FFF47521', '99': 'FFFF3040', '520': 'FF4A90E2',
         '73': 'FFA066FF', '300': 'FFF2E600', '207': 'FFA77BD1'}


def brand_fanart(pid):
    path = os.path.join(ADDON_PATH, 'resources', 'media', 'brand', '%s.jpg' % pid)
    return path if os.path.exists(path) else None


def btxt(pid, text):
    """Farebné nápisy služieb boli na modrom pozadí Estuary zle čitateľné – nápisy ostávajú biele."""
    return text


if PARAMS.get('pv') and ADDON.getSetting('brand_view') != 'false' and brand_fanart(PARAMS['pv']):
    FANART = brand_fanart(PARAMS['pv'])

SORTS = ['', 'recent', 'rating', 'largest', 'smallest']
LIMITS = [25, 50, 100]
MIN_QUALITY = [0, 720, 1080, 2160]
SERIES_PAGES = [1, 2, 3, 5]
TMDB_LANGS = ['sk-SK', 'cs-CZ']
HISTORY_MAX = 30
CACHE_TTL = 3600
ARTICLES = set(['the', 'a', 'an'])
WATCH = WatchStore(PROFILE)
BAD = BadFiles(PROFILE)


# ===================================================================== pomocné
def plural(n, one, few, many):
    return one if n == 1 else few if 2 <= n <= 4 else many


UI_VERSION = '3'  # zmena vzhľadu služieb → nové adresy, aby Kodi neukazovalo staré menu z pamäte


def url(**kwargs):
    if 'pv' in kwargs or kwargs.get('action') == 'providers':
        kwargs.setdefault('ui', UI_VERSION)
    return BASE + '?' + urlencode(kwargs)


def setting(key):
    return ADDON.getSetting(key)


def setting_bool(key):
    return setting(key) == 'true'


def setting_index(key, options):
    try:
        return options[int(setting(key) or 0)]
    except (ValueError, IndexError):
        return options[0]


def notify(message, error=False):
    xbmcgui.Dialog().notification(
        NAME, message,
        xbmcgui.NOTIFICATION_ERROR if error else xbmcgui.NOTIFICATION_INFO, 4000)


def log(message):
    xbmc.log('[%s] %s' % (NAME, message), xbmc.LOGINFO)


def profile_file(name):
    if not xbmcvfs.exists(PROFILE):
        xbmcvfs.mkdirs(PROFILE)
    return os.path.join(PROFILE, name)


def load_json(name, default):
    try:
        with open(profile_file(name), 'r', encoding='utf-8') as fh:
            return json.load(fh)
    except (IOError, OSError, ValueError):
        return default


def save_json(name, data):
    try:
        with open(profile_file(name), 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False)
    except (IOError, OSError) as exc:
        log('Nepodarilo sa uložiť %s: %s' % (name, exc))


def end_dir(succeeded=True, cache=False):
    xbmcplugin.endOfDirectory(HANDLE, succeeded=succeeded, cacheToDisc=cache)


# ===================================================================== klienti
def stable_device_id():
    """Stály identifikátor zariadenia odvodený z MAC adresy – po preinštalovaní či aktualizácii
    sa Webshare neohlási ako nové zariadenie. None, ak MAC nie je k dispozícii (napr. Android ju skrýva)."""
    mac = ''
    for _ in range(10):
        mac = (xbmc.getInfoLabel('Network.MacAddress') or '').strip().lower()
        if mac and 'busy' not in mac and 'zaneprázd' not in mac:
            break
        xbmc.sleep(100)
    if not re.match(r'^([0-9a-f]{2}:){5}[0-9a-f]{2}$', mac) or mac in ('00:00:00:00:00:00', '02:00:00:00:00:00'):
        return None
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, 'domacacinema.' + mac))


def get_client():
    user = setting('username').strip()
    device_uuid = setting('device_uuid')
    if setting('stable_device') != 'false':
        stable = stable_device_id()
        if stable and stable != device_uuid:
            device_uuid = stable
            ADDON.setSetting('device_uuid', device_uuid)
            log('Stály identifikátor zariadenia: %s' % device_uuid)
    if not device_uuid:
        device_uuid = str(uuid.uuid4())
        ADDON.setSetting('device_uuid', device_uuid)
    token = setting('wst') if setting('wst_user') == user else ''

    def on_token(new_token):
        ADDON.setSetting('wst', new_token)
        ADDON.setSetting('wst_user', user)

    return Webshare(user, setting('password'), token, device_uuid, on_token, logger=log)


def get_tmdb():
    key = setting('tmdb_key').strip()
    if not key:
        return None
    profile_file('')
    return tmdb_api.TMDB(key, setting_index('tmdb_lang', TMDB_LANGS),
                         os.path.join(PROFILE, 'cache'))


def need_tmdb():
    t = get_tmdb()
    if t is None:
        add_action('[COLOR yellow]Najprv zadaj TMDB API kľúč v nastaveniach[/COLOR]',
                   {'action': 'settings'}, 'DefaultAddonService.png')
        end_dir()
    return t


# ===================================================================== položky
def add_dir(label, params, icon='DefaultFolder.png', context=None, art=None, info=None):
    li = xbmcgui.ListItem(label=label)
    a = {'icon': icon, 'thumb': icon, 'fanart': FANART}
    a.update(art or {})
    li.setArt(a)
    if info:
        set_info(li, info)
    if context:
        li.addContextMenuItems(context)
    xbmcplugin.addDirectoryItem(HANDLE, url(**params), li, isFolder=True)


def add_action(label, params, icon='DefaultFolder.png'):
    """Položka, ktorá len vykoná akciu (klávesnica, dialóg) – Kodi ju spustí ako RunPlugin."""
    li = xbmcgui.ListItem(label=label)
    li.setArt({'icon': icon, 'thumb': icon, 'fanart': FANART})
    li.setProperty('IsPlayable', 'false')
    xbmcplugin.addDirectoryItem(HANDLE, url(**params), li, isFolder=False)


def add_playable(label, params, art=None, info=None, context=None):
    li = xbmcgui.ListItem(label=label)
    li.setArt(art or {})
    li.setProperty('IsPlayable', 'true')
    if info:
        set_info(li, info)
    if context:
        li.addContextMenuItems(context)
    xbmcplugin.addDirectoryItem(HANDLE, url(**params), li, isFolder=False)


def set_info(li, info):
    """info: dict s kľúčmi v štýle setInfo. Kodi 20+ má InfoTagVideo, Kodi 19 len setInfo."""
    tag = li.getVideoInfoTag() if hasattr(li, 'getVideoInfoTag') else None
    # Kodi 19 má getVideoInfoTag len na čítanie (bez setTitle…) – vtedy starý setInfo
    if tag is not None and hasattr(tag, 'setTitle'):
        setters = {
            'title': tag.setTitle, 'originaltitle': tag.setOriginalTitle, 'plot': tag.setPlot,
            'year': tag.setYear, 'mediatype': tag.setMediaType, 'premiered': tag.setPremiered,
            'tvshowtitle': tag.setTvShowTitle, 'season': tag.setSeason, 'episode': tag.setEpisode,
            'playcount': tag.setPlaycount,
        }
        for key, value in info.items():
            if value in (None, '', 0) and key not in ('season', 'episode'):
                continue
            if key in setters:
                setters[key](value)
            elif key == 'genre':
                tag.setGenres(value if isinstance(value, list) else [value])
            elif key == 'rating':
                tag.setRating(float(value), int(info.get('votes') or 0))
    else:
        clean = dict((k, v) for k, v in info.items()
                     if v not in (None, '', 0, []) or k in ('season', 'episode'))
        if 'size' in clean:
            clean['size'] = int(clean['size'])
        if 'votes' in clean:
            clean['votes'] = str(clean['votes'])
        if 'rating' in clean:
            clean['rating'] = float(clean['rating'])
        li.setInfo('video', clean)


# ===================================================================== Webshare
def search_merged(client, q, sort='', limit=100, offset=0):
    """Webshare nehľadá s diakritikou – pri 'Pelíšky' hľadáme aj 'Pelisky' a spojíme výsledky."""
    variants = [q]
    plain = parser.strip_accents(q)
    if plain != q:
        variants.insert(0, plain)
    total, merged, seen = 0, [], set()
    for variant in variants:
        t, files = client.search(variant, sort=sort, limit=limit, offset=offset)
        total = max(total, t)
        for f in files:
            if f.get('ident') not in seen:
                seen.add(f.get('ident'))
                merged.append(f)
    return total, merged


def prepare(files):
    """Doplní meta údaje, vyradí trailery, zlúči duplicitné nahratia a uplatní filtre."""
    min_q = setting_index('min_quality', MIN_QUALITY)
    only_czsk = setting_bool('only_czsk')
    groups = {}
    order = []
    for f in files:
        if f.get('password') == '1':
            continue
        meta = parser.analyze(f.get('name', ''))
        if meta['trailer']:
            continue
        if min_q and meta['quality'] < min_q:
            continue
        if only_czsk and not meta['langs']:
            continue
        f = dict(f, meta=meta)
        f['votes'] = int(f.get('positive_votes') or 0) - int(f.get('negative_votes') or 0)
        key = (parser.normalize(f.get('name', '')), f.get('size'))
        if key in groups:
            kept = groups[key]
            kept['copies'] += 1
            if f['votes'] > kept['votes']:
                f['copies'] = kept['copies']
                groups[key] = f
                order[order.index(kept)] = f
        else:
            f['copies'] = 1
            groups[key] = f
            order.append(f)
    return order


def popularity(f):
    """Webshare nezverejňuje počet spustení – náhradou sú hlasy a počet nahratí."""
    return f.get('votes', 0) + 3 * (f.get('copies', 1) - 1)


MAX_MBPS = ['auto', 0, 10, 20, 40, 80]


def bitrate_limit():
    """Limit dátového toku v Mbit/s (0 = bez limitu). Automaticky = 75 % nameranej rýchlosti."""
    choice = setting_index('max_mbps', MAX_MBPS)
    if choice == 'auto':
        try:
            measured = float(setting('speed_mbps') or 0)
        except ValueError:
            measured = 0
        return measured * 0.75 if measured else 0
    return choice


def annotate_bitrate(files, runtime_min):
    if not runtime_min:
        return files
    for f in files:
        try:
            f['mbps'] = int(f.get('size') or 0) * 8.0 / (runtime_min * 60) / 1e6
        except (TypeError, ValueError):
            pass
    return files


def fits(f, limit):
    return not limit or not f.get('mbps') or f['mbps'] <= limit


def sort_versions(files):
    prefer = setting('prefer_czsk') != 'false'
    limit = bitrate_limit()

    def key(f):
        m = f['meta']
        return (not BAD.is_bad(f['ident']), fits(f, limit), bool(m['langs']) if prefer else 0,
                parser.quality_rank(m),
                popularity(f), int(f.get('size') or 0))
    return sorted(files, key=key, reverse=True)


def file_plot(f):
    meta = f['meta']
    return '\n'.join([
        f.get('name', ''), '',
        'Kvalita: %s%s%s%s' % ('CAM (nahraté v kine)' if meta['cam'] else parser.quality_label(meta['quality']),
                               ' HC (napálené titulky)' if meta['hc'] else '',
                             ' HDR' if meta['hdr'] else '', ' HEVC' if meta['hevc'] else ''),
        'Jazyk: %s' % (parser.lang_label(meta) or 'neuvedený'),
        'Veľkosť: %s' % parser.human_size(f.get('size')),
        'Hodnotenie: +%s / -%s' % (f.get('positive_votes') or 0, f.get('negative_votes') or 0),
        'Nahraté: %d×' % f.get('copies', 1),
    ])


def add_file(f, art=None, dl=None, alt=()):
    meta = f['meta']
    dl = dict(dl or {'k': 'raw'})
    dl_params = dict(dl, action='download', ident=f['ident'], fn=f.get('name', ''))
    context = [('Stiahnuť', 'RunPlugin(%s)' % url(**dl_params))]
    img = f.get('img') or ''
    a = {'thumb': img or 'DefaultVideo.png', 'icon': img or 'DefaultVideo.png', 'fanart': FANART}
    a.update(art or {})
    label = parser.build_label(f.get('name', ''), meta, f.get('size'),
                               f.get('votes', 0), f.get('copies', 1))
    if f.get('mbps'):
        over = not fits(f, bitrate_limit())
        rate = '≈ %d Mbit/s' % round(f['mbps'])
        label = label.replace('   [COLOR grey]', ' · %s   [COLOR grey]' % (
            '[COLOR red]%s – môže sekať[/COLOR]' % rate if over else rate), 1)
    if BAD.is_bad(f['ident']):
        label = '[COLOR grey][dočasne nedostupné][/COLOR] ' + label
    play = dict(dl, action='play', ident=f['ident'], alt=','.join(alt), fn=f.get('name', ''))
    play.setdefault('poster', a.get('poster', ''))
    add_playable(label, play, a,
                 {'title': f.get('name', ''), 'plot': file_plot(f), 'size': f.get('size'),
                  'year': meta['year'], 'mediatype': 'video'}, context)


def add_files(files, art=None, dl=None):
    """Pridá verzie; každá nesie 3 ďalšie ako zálohu, keby bola dočasne nedostupná."""
    idents = [f['ident'] for f in files]
    for i, f in enumerate(files):
        add_file(f, art, dl, [x for x in idents[i + 1:i + 4]])


def series_files(q, cache_only=False):
    """Všetky súbory k názvu seriálu (viac strán), uložené v cache na hodinu."""
    cache = load_json('series_cache.json', {})
    entry = cache.get(q)
    if entry and time.time() - entry.get('time', 0) < CACHE_TTL:
        return entry['files']
    if cache_only:
        return []
    client = get_client()
    pages = setting_index('series_pages', SERIES_PAGES)
    limit = 100
    collected = []
    progress = xbmcgui.DialogProgress()
    progress.create(NAME, 'Hľadám na Webshare: %s' % q)
    try:
        for page in range(pages):
            progress.update(int(100 * page / pages), 'Strana %d z %d' % (page + 1, pages))
            total, files = search_merged(client, q, sort='', limit=limit, offset=page * limit)
            collected.extend(files)
            if (page + 1) * limit >= total or progress.iscanceled():
                break
    finally:
        progress.close()
    keep = ('ident', 'name', 'size', 'img', 'password', 'positive_votes', 'negative_votes')
    collected = [dict((k, f.get(k, '')) for k in keep) for f in collected]
    cache = dict((k, v) for k, v in cache.items() if time.time() - v.get('time', 0) < CACHE_TTL)
    cache[q] = {'time': time.time(), 'files': collected}
    save_json('series_cache.json', cache)
    return collected


UNAVAILABLE_HINTS = ('unavailable', 'not found', 'removed', 'nedostup')
LIMIT_HINTS = ('too many', 'limit')


def resolve_link(client, idents):
    """Skúša verzie po poradí; dočasne nedostupné preskočí a zapamätá si ich.
    Limit účtu (priveľa prehrávaní/zariadení) nie je chyba súboru – hneď skončí s jasnou správou."""
    last = None
    for i, ident in enumerate(idents):
        try:
            return ident, client.file_link(ident)
        except WebshareError as exc:
            last = exc
            msg = str(exc).lower()
            if any(h in msg for h in LIMIT_HINTS) or exc.code == 'FILE_LINK_FATAL_5':
                log('Limit účtu Webshare: %s' % exc)
                xbmcgui.Dialog().ok('Webshare – limit účtu',
                                    'Na tvojom účte beží priveľa prehrávaní alebo zariadení naraz.\n'
                                    'Zastav prehrávanie alebo sťahovanie na inom zariadení '
                                    '(TV, box, Stream Cinema) a skús to o 1–2 minúty znova.')
                raise WebshareError('Priveľa prehrávaní na účte naraz', 'LIMIT')
            if not any(h in msg for h in UNAVAILABLE_HINTS):
                raise
            BAD.add(ident)
            log('Súbor %s nedostupný (%s), skúšam ďalšiu verziu' % (ident, exc))
            if i + 1 < len(idents):
                notify('Verzia je nedostupná, skúšam ďalšiu…')
    raise last or WebshareError('Žiadna verzia nie je dostupná', 'NONE')


def ask_resume(key):
    """None = zrušené, inak počet sekúnd, od ktorých pustiť."""
    e = WATCH.get(key)
    state, pct = WATCH.state(e)
    if state != 'progress':
        return 0
    choice = xbmcgui.Dialog().contextmenu(['Pokračovať od %s  (%d %%)' % (fmt_time(e['pos']), pct),
                                          'Prehrať od začiatku'])
    if choice < 0:
        return None
    return float(e['pos']) if choice == 0 else 0


def start_playback(idents, p, title=''):
    client = get_client()
    if not client.has_credentials():
        notify('Na prehrávanie zadaj meno a heslo k Webshare', True)
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        ADDON.openSettings()
        return
    key = key_for(p, idents[0])
    seek = ask_resume(key)
    if seek is None:
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    try:
        ident, link = resolve_link(client, idents)
    except WebshareError as exc:
        if exc.code == 'LIMIT':
            raise
        # všetky zadané verzie padli – ak poznáme titul, skúsime ostatné verzie z Webshare
        if p.get('k') in ('movie', 'tv') and p.get('id') and not p.get('_retry'):
            versions = (movie_versions(p.get('t', ''), p.get('o', ''), int(p.get('y') or 0), p.get('id'))
                        if p.get('k') == 'movie' else
                        episode_versions(p.get('t', ''), p.get('o', ''), int(p['s']), int(p['e']), p.get('id')))
            rest = [f['ident'] for f in versions if f['ident'] not in idents][:5]
            if rest:
                ident, link = resolve_link(client, rest)
            else:
                raise
        else:
            raise
    if key.startswith('f:'):
        key = 'f:%s' % ident
    info = dict((k, p.get(k, '')) for k in ('k', 'id', 't', 'o', 's', 'e', 'en', 'y', 'rt', 'poster', 'auto'))
    info.update({'key': key, 'ident': ident, 'seek': seek, 'title': title or p.get('fn') or p.get('t', '')})
    xbmcgui.Window(10000).setProperty('wscinema.playing', json.dumps(info))
    li = xbmcgui.ListItem(path=link)
    set_info(li, {'title': info['title'], 'mediatype': 'episode' if p.get('k') == 'tv' else 'movie'})
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def resolve(ident):
    p = dict(PARAMS)
    idents = [ident] + [x for x in (p.get('alt') or '').split(',') if x and x != ident]
    start_playback(idents, p)


# ---------------------------------------------------------------- párovanie titulov
def main_title(text):
    """Hlavná časť názvu pred dvojbodkou/pomlčkou – ale len ak je dosť výrazná (2+ slová).
    'Street Fighter: Legenda o Chun-Li' -> 'Street Fighter'; 'Homicide: Hours to Kill' ostane celé,
    inak by samotné 'Homicide' sedelo na každý súbor s týmto slovom."""
    text = text or ''
    main = text.split(':')[0].split(' - ')[0]
    if main != text and len([w for w in parser.normalize(main).split() if w not in ARTICLES]) < 2:
        return text.replace(':', ' ').replace(' - ', ' ')
    return main


def title_words(text):
    words = parser.normalize(main_title(text)).split()
    return [w for w in words if w not in ARTICLES and (len(w) > 1 or w.isdigit())]


def search_variants(*titles):
    out = []
    for t in titles:
        words = title_words(t)
        if not words:
            continue
        q = ' '.join(words)
        if q not in out:
            out.append(q)
    return out


def query_variants(*titles):
    """Dopyty pre Webshare: celý hlavný názov bez diakritiky (aj so 'I', 'a', 'the'),
    lebo Webshare hľadá lepšie podľa celého názvu."""
    out = []
    for t in titles:
        q = ' '.join(parser.normalize(main_title(t)).split())
        if q and q not in out:
            out.append(q)
    return out


def matches_title(name_norm, variants):
    for v in variants:
        if all((' %s ' % w) in name_norm for w in v.split()):
            return True
    return False


def full_words(text):
    words = parser.normalize(text or '').split()
    return [w for w in words if w not in ARTICLES and (len(w) > 1 or w.isdigit())]


def make_candidate(kind, r):
    title, orig, date = tmdb_title(kind, r)
    year = int(date[:4]) if date[:4].isdigit() else 0
    return {'id': str(r.get('id')), 'kind': kind, 'title': title, 'orig': orig, 'year': year,
            'main': [v.split() for v in search_variants(orig, title)],
            'full': [w for w in (full_words(orig), full_words(title)) if w],
            'r': r}


def match_score(f, c):
    meta = f['meta']
    if (c['kind'] == 'movie') == bool(meta['episode']):
        return None
    name = parser.title_part(f.get('name', ''))
    if not any(all((' %s ' % w) in name for w in words) for words in c['main']):
        return None
    year_ok = 0
    if c['kind'] == 'movie' and c['year'] and meta['year']:
        if abs(meta['year'] - c['year']) > 1:
            return None
        year_ok = 1
    matched = max(len([w for w in words if (' %s ' % w) in name]) for words in c['full'])
    return (year_ok, matched)


def assign(files, candidates):
    """Každý súbor priradí k titulu, ktorý mu sedí najlepšie (napr. Chun-Li nie k Street Fighter 2026)."""
    groups = {}
    for f in files:
        best, best_score = None, None
        for c in candidates:
            sc = match_score(f, c)
            if sc is not None and (best_score is None or sc > best_score):
                best, best_score = c['id'], sc
        groups.setdefault(best or 'other', []).append(f)
    return groups


def compete(tid, kind, title, orig, year, files, extra=()):
    """Ponechá len súbory, ktoré nepatria lepšie inému titulu s podobným názvom."""
    me = make_candidate(kind, {'id': tid, 'title': title, 'name': title, 'original_title': orig,
                               'original_name': orig, 'release_date': '%04d' % year if year else ''})
    me['main'] = [v.split() for v in search_variants(orig, title, *extra)]
    me['full'] += [w for w in (full_words(x) for x in extra) if w]
    t = get_tmdb()
    candidates = [me]
    if t and me['main']:
        try:
            data = t.get('search/%s' % kind, {'query': ' '.join(me['main'][0])}, ttl=86400)
            candidates += [make_candidate(kind, r) for r in data.get('results', [])[:20]
                           if str(r.get('id')) != str(tid)]
        except TMDBError:
            pass
    return assign(files, candidates).get(str(tid), [])


def movie_runtime(tid):
    t = get_tmdb()
    if not t or not tid:
        return 0
    try:
        return int(t.get('movie/%s' % tid, ttl=7 * 86400).get('runtime') or 0)
    except (TMDBError, ValueError):
        return 0


def episode_runtime(tid, s, e):
    rt = PARAMS.get('rt')
    if rt and rt.isdigit() and int(rt):
        return int(rt)
    t = get_tmdb()
    if not t or not tid:
        return 0
    try:
        for ep in t.get('tv/%s/season/%s' % (tid, s), ttl=12 * 3600).get('episodes', []):
            if ep.get('episode_number') == e and ep.get('runtime'):
                return int(ep['runtime'])
        runs = t.get('tv/%s' % tid, ttl=86400).get('episode_run_time') or []
        return int(runs[0]) if runs else 0
    except (TMDBError, ValueError):
        return 0


VERSIONS_TTL = 3600


def cached_versions(key, build):
    """Verzie titulu/dielu z cache (1 h) – návrat do zoznamu po prehrávaní je okamžitý aj na Mi Boxe."""
    cache = load_json('versions_cache.json', {})
    now = time.time()
    entry = cache.get(key)
    if entry and now - entry.get('time', 0) < VERSIONS_TTL:
        files = entry['files']
        for f in files:
            ep = f['meta'].get('episode')
            f['meta']['episode'] = tuple(ep) if ep else None
        return sort_versions(files)
    files = build()
    if files:
        cache = dict((k, v) for k, v in cache.items() if now - v.get('time', 0) < VERSIONS_TTL)
        cache[key] = {'time': now, 'files': files}
        save_json('versions_cache.json', cache)
    return files


def movie_versions(title, orig, year, tid=None):
    return cached_versions('m:%s:%s:%s:%s' % (tid or '', title, orig, year),
                           lambda: _movie_versions(title, orig, year, tid))


def _movie_versions(title, orig, year, tid=None):
    extra = alt_titles('movie', tid)
    variants = search_variants(orig, title, *extra)
    client = get_client()
    seen, files = set(), []
    for v in query_variants(orig, title, *extra):
        _, found = search_merged(client, v, limit=100)
        for f in found:
            if f['ident'] not in seen:
                seen.add(f['ident'])
                files.append(f)
    out = []
    for f in prepare(files):
        meta = f['meta']
        if meta['episode']:
            continue
        if not matches_title(parser.title_part(f.get('name', '')), variants):
            continue
        if year and meta['year'] and abs(meta['year'] - year) > 1:
            continue
        out.append(f)
    if tid:
        out = compete(tid, 'movie', title, orig, year, out, extra)
    if extra:
        guess_czech(out, extra[0], orig)
    annotate_bitrate(out, movie_runtime(tid))
    return sort_versions(out)


def alt_titles(kind, tid):
    """Český a anglický názov z TMDB – súbory na Webshare sú často pomenované po česky."""
    t = get_tmdb()
    out = []
    if not t or not tid:
        return out
    for lang in ('cs-CZ', 'en-US'):
        try:
            d = t.get('%s/%s' % (kind, tid), {'language': lang}, ttl=30 * 86400)
        except TMDBError:
            continue
        name = d.get('title') if kind == 'movie' else d.get('name')
        if name:
            out.append(name)
    return out


def guess_czech(files, cs_title, orig):
    """Súbor pomenovaný českým názvom (bez CZ v názve) je takmer vždy s českým dabingom."""
    cs = search_variants(cs_title)
    en = search_variants(orig)
    if not cs or cs == en:
        return
    for f in files:
        name = parser.normalize(f.get('name', ''))
        if not f['meta']['langs'] and matches_title(name, cs) and not matches_title(name, en):
            f['meta']['langs'] = ['CZ']
            f['meta']['dub'] = True


def episode_versions(title, orig, season, episode, tid=None):
    return cached_versions('e:%s:%s:%s:%s:%s' % (tid or '', title, orig, season, episode),
                           lambda: _episode_versions(title, orig, season, episode, tid))


def _episode_versions(title, orig, season, episode, tid=None):
    extra = alt_titles('tv', tid)
    variants = search_variants(orig, title, *extra)
    client = get_client()
    seen, found = set(), []

    def collect(files):
        for f in prepare(files):
            if f['ident'] in seen or f['meta']['episode'] != (season, episode):
                continue
            if not matches_title(parser.title_part(f.get('name', '')), variants):
                continue
            seen.add(f['ident'])
            found.append(f)

    # 1) priamo konkrétny diel – rýchle a presné
    queries = query_variants(orig, title, *extra)
    for v in queries:
        for code in ('s%02de%02d' % (season, episode), '%dx%02d' % (season, episode)):
            _, files = search_merged(client, '%s %s' % (v, code), limit=100)
            collect(files)
    # 2) súbory celého seriálu, ak ich už máme (otvorený zoznam sérií) – bez ďalších dopytov
    for v in queries:
        collect(series_files(v, cache_only=True))
    # 3) záloha: prehľadať všetky súbory seriálu
    if not found:
        for v in queries:
            collect(series_files(v))
    if extra:
        guess_czech(found, extra[0], orig)
    annotate_bitrate(found, episode_runtime(tid, season, episode))
    log('Diel S%02dE%02d %s: %d verzií' % (season, episode, variants, len(found)))
    return sort_versions(found)


# ===================================================================== VIP
VIP_TTL = 6 * 3600
VIP_WARN, VIP_DANGER = 7, 3


def parse_date(text):
    """'2027-01-04 12:00:00' -> date. Bez strptime: v Kodi na Androide padá
    na „'NoneType' object is not callable“ (známa chyba vnoreného Pythonu)."""
    m = re.match(r'\s*(\d{4})-(\d{1,2})-(\d{1,2})', text or '')
    if not m:
        raise ValueError('zlý dátum: %r' % text)
    return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))


def vip_from_data(data, user):
    """Z odpovede user_data: VIP áno/nie, zostávajúce dni a dátum konca."""
    vip = data.get('vip') == '1'
    until = (data.get('vip_until') or '').strip()
    days = None
    try:
        end = parse_date(until)
        days = max(0, (end - datetime.date.today()).days)
    except ValueError:
        try:
            days = int(data.get('vip_days') or 0)
        except ValueError:
            days = 0
    return {'time': time.time(), 'user': user, 'vip': vip, 'days': days if vip else 0,
            'until': until[:10] if vip else ''}


def vip_status(force=False):
    """Stav VIP z cache (6 h), aby sa hlavné menu na Mi Boxe nespomaľovalo. None = nevieme."""
    user = setting('username').strip()
    cache = load_json('vip_cache.json', {})
    st = cache.get('status')
    if not force and st and st.get('user') == user and time.time() - st.get('time', 0) < VIP_TTL:
        return st
    client = get_client()
    if not client.has_credentials():
        return None
    try:
        st = vip_from_data(client.user_data(), user)
    except (WebshareError, URLError, OSError) as exc:
        log('VIP stav sa nepodarilo zistiť: %s' % exc)
        old = cache.get('status')
        return old if old and old.get('user') == user else None
    cache['status'] = st
    save_json('vip_cache.json', cache)
    return st


def fmt_date(iso):
    try:
        d = parse_date(iso)
        return '%d. %d. %d' % (d.day, d.month, d.year)
    except ValueError:
        return iso


def vip_menu_item():
    """Prvý riadok hlavného menu + upozornenie (najviac raz denne), keď VIP končí."""
    if not get_client().has_credentials():
        add_action('[COLOR orange]Prihlás sa na Webshare (nastavenia)[/COLOR]', {'action': 'settings'},
                   'DefaultUser.png')
        return
    st = vip_status()
    if st is None:
        add_action('Webshare VIP: [COLOR grey]stav sa nepodarilo zistiť[/COLOR]', {'action': 'account'},
                   'DefaultUser.png')
        return
    days = st['days']
    if not st['vip']:
        text, color = 'VIP vypršalo – prehrávanie bude pomalé', 'red'
    else:
        text = 'končí dnes' if days == 0 else 'zostáva %d %s' % (days, plural(days, 'deň', 'dni', 'dní'))
        if st.get('until'):
            text += ' (do %s)' % fmt_date(st['until'])
        color = 'red' if days <= VIP_DANGER else 'orange' if days <= VIP_WARN else 'lime'
    add_action('Webshare VIP: [COLOR %s]%s[/COLOR]' % (color, text), {'action': 'account'},
               'DefaultUser.png')
    if st['vip'] and days > VIP_WARN:
        return
    cache = load_json('vip_cache.json', {})
    today = datetime.date.today().isoformat()
    if cache.get('notified') == today:
        return
    cache['notified'] = today
    save_json('vip_cache.json', cache)
    if not st['vip']:
        notify('Webshare VIP vypršalo – prehrávanie bude pomalé', True)
    elif days == 0:
        notify('Webshare VIP končí dnes', True)
    else:
        notify('Webshare VIP končí o %d %s' % (days, plural(days, 'deň', 'dni', 'dní')), days <= VIP_DANGER)


# ===================================================================== hlavné menu
def root():
    vip_menu_item()
    if WATCH.all():
        add_dir('[B][COLOR yellow]Pokračovať v pozeraní[/COLOR][/B]', {'action': 'continue'},
                'DefaultInProgressShows.png')
    add_dir('[B]Filmy[/B]', {'action': 'movies'}, 'DefaultMovies.png')
    add_dir('Môj zoznam', {'action': 'mylist'}, 'DefaultPlaylist.png')
    if load_json('follow.json', {}):
        add_dir('Sledované seriály (kalendár)', {'action': 'followed'}, 'DefaultTVShows.png')
    add_dir('[B]Seriály[/B]', {'action': 'tvshows'}, 'DefaultTVShows.png')
    add_dir('[B]České a slovenské filmy[/B]  [COLOR grey]klasika, novinky, rozprávky[/COLOR]',
            {'action': 'czsk'}, 'DefaultMovies.png')
    add_dir('[B]Podľa služby[/B]  [COLOR grey]Netflix, Apple TV+, Disney+, HBO Max…[/COLOR]',
            {'action': 'providers', 'ui': UI_VERSION}, 'DefaultStudios.png')
    add_dir('[B]TV kanály[/B]  [COLOR grey]Crime + Investigation, ID, Discovery, Nat Geo…[/COLOR]',
            {'action': 'channels'}, 'DefaultNetwork.png')
    add_dir('Práve pridané na Webshare', {'action': 'recent_menu'}, 'DefaultRecentlyAddedMovies.png')
    add_dir('Hľadať súbory na Webshare', {'action': 'ws_menu'}, 'DefaultAddonsSearch.png')
    add_dir('História hľadania', {'action': 'history'}, 'DefaultFolder.png')
    add_action('Môj účet Webshare', {'action': 'account'}, 'DefaultUser.png')
    sleep_at = xbmcgui.Window(10000).getProperty('domacacinema.sleep')
    add_action('Časovač vypnutia' + ('  [COLOR yellow](zastaví o %s)[/COLOR]' % sleep_at if sleep_at else ''),
               {'action': 'sleep_timer'}, 'DefaultIconInfo.png')
    add_action('Test rýchlosti pripojenia', {'action': 'speed_test'}, 'DefaultNetwork.png')
    add_action('Vzhľad Kodi  [COLOR grey]Arctic Fuse 3 / Estuary[/COLOR]', {'action': 'skin_menu'},
               'DefaultAddonSkin.png')
    add_action('Nastavenia', {'action': 'settings'}, 'DefaultAddonService.png')
    end_dir()


def provider_logos(t, region):
    logos = {}
    for kind in ('movie', 'tv'):
        try:
            data = t.get('watch/providers/%s' % kind, {'watch_region': region}, ttl=7 * 86400)
        except TMDBError:
            continue
        for pr in data.get('results', []):
            if pr.get('logo_path'):
                logos[str(pr.get('provider_id'))] = tmdb_api.image(pr['logo_path'], 'w300')
    return logos


def providers_menu(region='CZ'):
    t = need_tmdb()
    if not t:
        return
    logos = provider_logos(t, 'SK') if region == 'CZ' else {}
    logos.update(provider_logos(t, region))
    for name, pid, _, _ in (PROVIDERS if region == 'CZ' else PROVIDERS_US):
        logo = logos.get(pid, 'DefaultStudios.png')
        add_dir('[B][COLOR %s]%s[/COLOR][/B]' % (BRAND.get(pid, 'FFFFFFFF'), name), {'action': 'provider', 'pv': pid, 'n': name, 'ui': UI_VERSION}, logo,
                art={'poster': logo, 'fanart': (setting('brand_view') != 'false' and brand_fanart(pid)) or FANART})
    if region == 'CZ':
        add_dir('[B]Americké služby[/B]  [COLOR grey]Peacock, Paramount+, Hulu…[/COLOR]',
                {'action': 'providers', 'rg': 'US', 'ui': UI_VERSION}, 'DefaultStudios.png')
    xbmcplugin.setPluginCategory(HANDLE, 'Americké služby' if region == 'US' else 'Podľa služby')
    end_dir()


def provider_menu(pid, name):
    """Úvodná obrazovka služby v štýle Netflixu: Top 10, rozpozerané, novinky, populárne…"""
    tv, mv = 'DefaultTVShows.png', 'DefaultMovies.png'
    add_dir('[B]%s[/B]' % btxt(pid, 'Top 10 dnes'), {'action': 'prov_top10', 'pv': pid, 'n': name},
            'DefaultMusicTop100.png')
    if prov_watching(pid):
        add_dir('[B]%s[/B]' % btxt(pid, 'Pokračovať v pozeraní'), {'action': 'prov_continue', 'pv': pid, 'n': name},
                'DefaultInProgressShows.png')
    for label, kind, src, icon in (('Novinky – seriály', 'tv', 'prov_new', tv), ('Novinky – filmy', 'movie', 'prov_new', mv),
                                   ('Populárne seriály', 'tv', 'prov_pop', tv), ('Populárne filmy', 'movie', 'prov_pop', mv),
                                   ('Najlepšie hodnotené seriály', 'tv', 'prov_top', tv),
                                   ('Najlepšie hodnotené filmy', 'movie', 'prov_top', mv)):
        add_dir(btxt(pid, label), {'action': 'tlist', 'kind': kind, 'src': src, 'pv': pid}, icon)
    add_dir(btxt(pid, 'Rozprávky'), {'action': 'provider_kids', 'pv': pid, 'n': name, 'ui': UI_VERSION}, 'DefaultAddonGame.png')
    add_dir('Všetky seriály  [COLOR grey]hľadať, A – Z[/COLOR]',
            {'action': 'provider_kind', 'pv': pid, 'n': name, 'kind': 'tv', 'ui': UI_VERSION}, tv)
    add_dir('Všetky filmy  [COLOR grey]hľadať, A – Z[/COLOR]',
            {'action': 'provider_kind', 'pv': pid, 'n': name, 'kind': 'movie', 'ui': UI_VERSION}, mv)
    xbmcplugin.setPluginCategory(HANDLE, name)
    end_dir()


ESTUARY_POSTER_VIEW = 51


def brand_view():
    """V službách prepne zoznam na veľké plagáty (Estuary) – vzhľad podobný Netflixu."""
    if not PARAMS.get('pv') or setting('brand_view') == 'false' or xbmc.getSkinDir() != 'skin.estuary':
        return
    target = sys.argv[2] if len(sys.argv) > 2 else ''
    for _ in range(30):
        path = xbmc.getInfoLabel('Container.FolderPath')
        if path.startswith(sys.argv[0].rstrip('/')) and path.endswith(target):
            xbmc.executebuiltin('Container.SetViewMode(%d)' % ESTUARY_POSTER_VIEW)
            return
        xbmc.sleep(100)


def prov_top10(pid):
    """Top 10 dnes – filmy aj seriály spolu, podľa aktuálnej popularity na TMDB."""
    t = need_tmdb()
    if not t:
        return
    items = []
    for kind in ('movie', 'tv'):
        path, p = source_request(kind, 'prov_pop')
        p['page'] = 1
        try:
            data = t.get(path, p, ttl=3 * 3600)
        except TMDBError:
            continue
        results = data.get('results', [])[:10]
        fill_overviews(t, path, p, results)
        items += [(r.get('popularity') or 0, kind, r) for r in results]
    items.sort(key=lambda x: -x[0])
    genres = {'movie': genre_map(t, 'movie'), 'tv': genre_map(t, 'tv')}
    for n, (_, kind, r) in enumerate(items[:10], 1):
        add_tmdb_item(kind, r, genres[kind], prefix='[B]%s[/B]  ' % btxt(pid, '%d.' % n))
    xbmcplugin.setContent(HANDLE, 'movies')
    end_dir()


def prov_watching(pid, limit=20):
    """Rozpozerané tituly (posledných `limit`), ktoré sú v danej službe."""
    t = get_tmdb()
    if not t:
        return set()
    seen, keys = set(), set()
    entries = sorted(WATCH.all().items(), key=lambda kv: kv[1].get('time', 0), reverse=True)
    for key, e in entries:
        k, tid = e.get('k'), e.get('id')
        if k not in ('movie', 'tv') or not tid:
            continue
        if (k, tid) not in seen:
            if len(seen) >= limit:
                break
            seen.add((k, tid))
            if on_provider(t, k, tid, pid):
                keys.add((k, str(tid)))
    return keys


def provider_kids_menu(pid, name):
    add_dir('Rozprávkové filmy', {'action': 'tlist', 'kind': 'movie', 'src': 'prov_kids', 'pv': pid},
            'DefaultMovies.png')
    add_dir('Rozprávkové seriály', {'action': 'tlist', 'kind': 'tv', 'src': 'prov_kids', 'pv': pid},
            'DefaultTVShows.png')
    xbmcplugin.setPluginCategory(HANDLE, '%s – Rozprávky' % name)
    end_dir()


# ---------------------------------------------------------------- české a slovenské filmy
def czsk_menu():
    icon = 'DefaultMovies.png'
    add_dir('Populárne', {'action': 'tlist', 'kind': 'movie', 'src': 'cz_pop'}, icon)
    add_dir('Najlepšie hodnotené', {'action': 'tlist', 'kind': 'movie', 'src': 'cz_top'}, icon)
    add_dir('Novinky', {'action': 'tlist', 'kind': 'movie', 'src': 'cz_new'}, 'DefaultRecentlyAddedMovies.png')
    add_dir('Klasika (do roku 1990)', {'action': 'tlist', 'kind': 'movie', 'src': 'cz_classic'}, icon)
    add_dir('Podľa desaťročí', {'action': 'czsk_decades'}, 'DefaultYear.png')
    add_dir('[B]České a slovenské rozprávky[/B]', {'action': 'tlist', 'kind': 'movie', 'src': 'cz_kids'},
            'DefaultAddonGame.png')
    xbmcplugin.setPluginCategory(HANDLE, 'České a slovenské filmy')
    end_dir(cache=True)


def czsk_decades():
    start = datetime.date.today().year // 10 * 10
    for d in range(start, 1929, -10):
        add_dir('%d. roky' % (d % 100) if d < 2000 else '%d – %d' % (d, d + 9),
                {'action': 'tlist', 'kind': 'movie', 'src': 'cz_dec', 'yf': d}, 'DefaultYear.png')
    xbmcplugin.setPluginCategory(HANDLE, 'České a slovenské filmy – desaťročia')
    end_dir(cache=True)


def provider_kind_menu(pid, name, kind):
    icon = 'DefaultTVShows.png' if kind == 'tv' else 'DefaultMovies.png'
    add_action('[B]Hľadať v %s[/B]' % name,
               {'action': 'search', 'mode': 'prov', 'pv': pid, 'kind': kind, 'n': name},
               'DefaultAddonsSearch.png')
    add_dir('[B]Všetky (A – Z)[/B]', {'action': 'prov_all', 'kind': kind, 'pv': pid}, icon)
    add_dir('Najpopulárnejšie', {'action': 'tlist', 'kind': kind, 'src': 'prov_pop', 'pv': pid}, icon)
    add_dir('Najnovšie', {'action': 'tlist', 'kind': kind, 'src': 'prov_new', 'pv': pid}, icon)
    add_dir('Najlepšie hodnotené', {'action': 'tlist', 'kind': kind, 'src': 'prov_top', 'pv': pid}, icon)
    xbmcplugin.setPluginCategory(HANDLE, '%s – %s' % (name, 'Seriály' if kind == 'tv' else 'Filmy'))
    end_dir()


PROV_ALL_MAX_PAGES = 40


def provider_catalog(t, kind, pid):
    """Celý katalóg služby (max PROV_ALL_MAX_PAGES strán podľa popularity), cache 1 deň."""
    path = 'discover/%s' % kind
    region, mt = prov_region(pid)
    base = {'with_watch_providers': pid, 'watch_region': region,
            'with_watch_monetization_types': mt, 'sort_by': 'popularity.desc'}
    first = t.get(path, dict(base, page=1), ttl=86400)
    total_pages = int(first.get('total_pages') or 1)
    pages = min(total_pages, PROV_ALL_MAX_PAGES)
    results = list(first.get('results', []))
    if pages > 1:
        progress = xbmcgui.DialogProgress()
        progress.create(NAME, 'Načítavam katalóg služby…')
        try:
            for n in range(2, pages + 1):
                if progress.iscanceled():
                    break
                progress.update(int(100 * n / pages), 'Strana %d z %d' % (n, pages))
                results += t.get(path, dict(base, page=n), ttl=86400).get('results', [])
        finally:
            progress.close()
    seen, unique = set(), []
    for r in results:
        if r.get('id') not in seen:
            seen.add(r.get('id'))
            unique.append(r)
    return unique, total_pages > PROV_ALL_MAX_PAGES


def provider_all(kind, pid):
    """Celý katalóg služby zoradený podľa slovenského názvu (TMDB vie radiť len podľa anglického)."""
    t = need_tmdb()
    if not t:
        return
    unique, capped = provider_catalog(t, kind, pid)
    unique.sort(key=lambda r: parser.strip_accents(tmdb_title(kind, r)[0]).lower())
    genres = genre_map(t, kind)
    for r in unique:
        add_tmdb_item(kind, r, genres)
    if capped:
        notify('Zobrazujem %d najpopulárnejších titulov' % len(unique))
    xbmcplugin.setContent(HANDLE, 'movies' if kind == 'movie' else 'tvshows')
    end_dir()


def on_provider(t, kind, tid, pid):
    try:
        d = t.get('%s/%s/watch/providers' % (kind, tid), ttl=86400)
    except TMDBError:
        return False
    region, mt = prov_region(pid)
    entry = d.get('results', {}).get(region) or {}
    offers = []
    for key in mt.split('|'):
        offers += entry.get(key) or []
    return any(str(x.get('provider_id')) == str(pid) for x in offers)


def prov_search(q, kind, pid, name):
    """Hľadanie v jednej službe: najprv v jej katalógu, potom TMDB hľadanie overené cez dostupnosť."""
    t = need_tmdb()
    if not t:
        return
    words = parser.strip_accents(q).lower().split()
    catalog, _ = provider_catalog(t, kind, pid)
    found, ids = [], set()
    for r in catalog:
        title, orig, _ = tmdb_title(kind, r)
        hay = parser.strip_accents('%s %s' % (title, orig)).lower()
        if all(w in hay for w in words):
            found.append(r)
            ids.add(r.get('id'))
    try:
        extra = t.get('search/%s' % kind, {'query': q}, ttl=86400).get('results', [])[:10]
    except TMDBError:
        extra = []
    for r in extra:
        if r.get('id') not in ids and on_provider(t, kind, r.get('id'), pid):
            found.append(r)
            ids.add(r.get('id'))
    genres = genre_map(t, kind)
    for r in found:
        add_tmdb_item(kind, r, genres)
    if not found:
        notify('V %s som „%s“ nenašiel' % (name, q))
    xbmcplugin.setContent(HANDLE, 'movies' if kind == 'movie' else 'tvshows')
    xbmcplugin.setPluginCategory(HANDLE, '%s: %s' % (name, q))
    end_dir()


# TMDB ID televízií (overené cez /network/<id>)
CHANNELS = [
    ('Crime + Investigation', '2392'), ('Investigation Discovery (ID)', '244'),
    ('Discovery', '64'), ('National Geographic', '43'), ('History', '65'), ('Animal Planet', '91'),
    ('A&E', '129'),
]
CZ_SHOWS_DEFAULT = ['Prvních 48 hodin', 'Lovec vražd', 'Nedokonalá vražda', 'Vraždy lékařů',
                    'Vražda: Poslední hodiny', 'Vražda v motelu', 'Řekni mi, jak jsem zemřel']
CHANNEL_NAMES = dict((nid, name) for name, nid in CHANNELS)
CHAN_CHECK_MAX = 60


def channels_menu():
    t = need_tmdb()
    if not t:
        return
    for name, nid in CHANNELS:
        logo = 'DefaultStudios.png'
        try:
            path = t.get('network/%s' % nid, ttl=30 * 86400).get('logo_path')
            if path:
                logo = tmdb_api.image(path, 'w300')
        except TMDBError:
            pass
        add_dir(name, {'action': 'channel', 'nw': nid, 'n': name}, logo, art={'poster': logo})
    add_dir('[B]České relácie (dabing)[/B]  [COLOR grey]hľadanie podľa českého názvu[/COLOR]',
            {'action': 'cz_shows'}, 'DefaultTVShows.png')
    xbmcplugin.setPluginCategory(HANDLE, 'TV kanály')
    end_dir(cache=True)


def channel_menu(nid, name):
    icon = 'DefaultTVShows.png'
    add_action('[B]Hľadať v %s[/B]' % name, {'action': 'search', 'mode': 'chan', 'nw': nid, 'n': name},
               'DefaultAddonsSearch.png')
    add_dir('[COLOR lime]Overiť dostupnosť na Webshare[/COLOR]', {'action': 'chan_check', 'nw': nid},
            'DefaultAddonsUpdates.png')
    add_dir('[B]Všetky (A – Z)[/B]', {'action': 'chan_all', 'nw': nid}, icon)
    add_dir('Najpopulárnejšie', {'action': 'tlist', 'kind': 'tv', 'src': 'net_pop', 'nw': nid}, icon)
    add_dir('Najnovšie', {'action': 'tlist', 'kind': 'tv', 'src': 'net_new', 'nw': nid}, icon)
    add_dir('Najlepšie hodnotené', {'action': 'tlist', 'kind': 'tv', 'src': 'net_top', 'nw': nid}, icon)
    xbmcplugin.setPluginCategory(HANDLE, name)
    end_dir(cache=True)


def network_catalog(t, nid, max_pages=40):
    path = 'discover/tv'
    base = {'with_networks': nid, 'sort_by': 'popularity.desc'}
    first = t.get(path, dict(base, page=1), ttl=86400)
    total_pages = int(first.get('total_pages') or 1)
    pages = min(total_pages, max_pages)
    results = list(first.get('results', []))
    if pages > 1:
        progress = xbmcgui.DialogProgress()
        progress.create(NAME, 'Načítavam seriály kanála…')
        try:
            for n in range(2, pages + 1):
                if progress.iscanceled():
                    break
                progress.update(int(100 * n / pages), 'Strana %d z %d' % (n, pages))
                results += t.get(path, dict(base, page=n), ttl=86400).get('results', [])
        finally:
            progress.close()
    seen, unique = set(), []
    for r in results:
        if r.get('id') not in seen:
            seen.add(r.get('id'))
            unique.append(r)
    return unique, total_pages > max_pages


def chan_all(nid):
    t = need_tmdb()
    if not t:
        return
    shows, capped = network_catalog(t, nid)
    shows.sort(key=lambda r: parser.strip_accents(tmdb_title('tv', r)[0]).lower())
    genres = genre_map(t, 'tv')
    for r in shows:
        add_tmdb_item('tv', r, genres)
    if capped:
        notify('Zobrazujem %d najpopulárnejších seriálov' % len(shows))
    xbmcplugin.setContent(HANDLE, 'tvshows')
    end_dir()


def chan_search(q, nid, name):
    t = need_tmdb()
    if not t:
        return
    words = parser.strip_accents(q).lower().split()
    shows, _ = network_catalog(t, nid)
    found, ids = [], set()
    for r in shows:
        title, orig, _ = tmdb_title('tv', r)
        if all(w in parser.strip_accents('%s %s' % (title, orig)).lower() for w in words):
            found.append(r)
            ids.add(r.get('id'))
    try:
        extra = t.get('search/tv', {'query': q}, ttl=86400).get('results', [])[:10]
    except TMDBError:
        extra = []
    for r in extra:
        if r.get('id') in ids:
            continue
        try:
            nets = t.get('tv/%s' % r['id'], ttl=7 * 86400).get('networks', [])
        except TMDBError:
            continue
        if any(str(x.get('id')) == str(nid) for x in nets):
            found.append(r)
            ids.add(r.get('id'))
    genres = genre_map(t, 'tv')
    for r in found:
        add_tmdb_item('tv', r, genres)
    if not found:
        notify('Na %s som „%s“ nenašiel' % (name, q))
    xbmcplugin.setContent(HANDLE, 'tvshows')
    xbmcplugin.setPluginCategory(HANDLE, '%s: %s' % (name, q))
    end_dir()


def show_availability(client, r):
    """Koľko rôznych dielov seriálu je na Webshare: (počet dielov, jazyky)."""
    title, orig, _ = tmdb_title('tv', r)
    variants = search_variants(orig, title)
    eps, langs = set(), set()
    for v in query_variants(orig, title):
        _, files = search_merged(client, v, limit=100)
        for f in prepare(files):
            ep = f['meta']['episode']
            if ep and matches_title(parser.title_part(f.get('name', '')), variants):
                eps.add(ep)
                langs.update(f['meta']['langs'])
    return len(eps), sorted(langs)


def chan_check(nid):
    """Prejde seriály kanála a ukáže, ktoré sú na Webshare (výsledok platí 1 deň)."""
    t = need_tmdb()
    if not t:
        return
    shows, _ = network_catalog(t, nid)
    shows = shows[:CHAN_CHECK_MAX]
    cache = load_json('avail_cache.json', {})
    now = time.time()
    cache = dict((k, v) for k, v in cache.items() if now - v.get('time', 0) < 86400)
    client = get_client()
    progress = xbmcgui.DialogProgress()
    progress.create(NAME, 'Overujem dostupnosť na Webshare…')
    results = []
    try:
        for i, r in enumerate(shows):
            if progress.iscanceled():
                break
            title = tmdb_title('tv', r)[0]
            progress.update(int(100 * i / max(1, len(shows))), '%d / %d: %s' % (i + 1, len(shows), title))
            key = '%s:%s' % (nid, r['id'])
            if key not in cache:
                count, langs = show_availability(client, r)
                cache[key] = {'time': now, 'eps': count, 'langs': langs}
            results.append((r, cache[key]))
    finally:
        progress.close()
        save_json('avail_cache.json', cache)
    results.sort(key=lambda x: (-x[1]['eps'], parser.strip_accents(tmdb_title('tv', x[0])[0]).lower()))
    genres = genre_map(t, 'tv')
    found = 0
    for r, a in results:
        if a['eps']:
            found += 1
            mark = '[COLOR lime]na Webshare %d %s%s[/COLOR]' % (a['eps'], plural(a['eps'], 'diel', 'diely', 'dielov'),
                                                    ' · ' + ' '.join(a['langs']) if a['langs'] else '')
        else:
            mark = '[COLOR grey]nie je na Webshare[/COLOR]'
        r = dict(r)
        add_tmdb_item('tv', r, genres, suffix='   ' + mark)
    notify('Na Webshare: %d z %d seriálov' % (found, len(results)))
    xbmcplugin.setContent(HANDLE, 'tvshows')
    xbmcplugin.setPluginCategory(HANDLE, '%s – dostupnosť' % CHANNEL_NAMES.get(nid, ''))
    end_dir()


def cz_list():
    items = load_json('cz_shows.json', None)
    if items is None:
        items = list(CZ_SHOWS_DEFAULT)
        save_json('cz_shows.json', items)
    return items


def cz_count(name):
    """Rýchly odhad, koľko dielov relácie je na Webshare (1 strana, cache 1 deň)."""
    cache = load_json('avail_cache.json', {})
    key = 'cz:%s' % name
    hit = cache.get(key)
    if hit and time.time() - hit.get('time', 0) < 86400:
        return hit['eps']
    variants = search_variants(name)
    _, files = search_merged(get_client(), query_variants(name)[0], limit=100)
    eps = set(f['meta']['episode'] or f['ident'] for f in prepare(files)
              if matches_title(parser.title_part(f.get('name', '')), variants))
    cache[key] = {'time': time.time(), 'eps': len(eps), 'langs': []}
    save_json('avail_cache.json', cache)
    return len(eps)


def cz_shows():
    add_action('[COLOR yellow]+ Pridať reláciu (český názov)[/COLOR]', {'action': 'cz_add'},
               'DefaultAddSource.png')
    names = cz_list()
    progress = xbmcgui.DialogProgress()
    progress.create(NAME, 'Zisťujem, čo je na Webshare…')
    try:
        for i, name in enumerate(names):
            progress.update(int(100 * i / max(1, len(names))), name)
            try:
                count = cz_count(name)
            except (WebshareError, URLError, OSError):
                count = -1
            if count > 0:
                mark = '[COLOR lime]na Webshare %d %s[/COLOR]' % (count, plural(count, 'súbor/diel', 'súbory/diely', 'súborov/dielov'))
            elif count == 0:
                mark = '[COLOR grey]na Webshare nič[/COLOR]'
            else:
                mark = ''
            li_ctx = [('Odstrániť zo zoznamu', 'RunPlugin(%s)' % url(action='cz_del', n=name))]
            add_dir('%s   %s' % (name, mark), {'action': 'series', 'q': name}, 'DefaultTVShows.png',
                    context=li_ctx)
    finally:
        progress.close()
    xbmcplugin.setPluginCategory(HANDLE, 'České relácie')
    end_dir()


def cz_add():
    name = xbmcgui.Dialog().input('Český názov relácie', type=xbmcgui.INPUT_ALPHANUM).strip()
    if not name:
        return
    items = cz_list()
    if name not in items:
        items.append(name)
        save_json('cz_shows.json', items)
    xbmc.executebuiltin('Container.Refresh')


def cz_del(name):
    items = [x for x in cz_list() if x != name]
    save_json('cz_shows.json', items)
    xbmc.executebuiltin('Container.Refresh')


# ===================================================================== Môj zoznam, sledované
def tmdb_details(kind, tid):
    t = get_tmdb()
    if not t:
        return None
    try:
        return t.get('%s/%s' % (kind, tid), ttl=86400)
    except TMDBError:
        return None


def slim(kind, d):
    keep = ('id', 'title', 'name', 'original_title', 'original_name', 'release_date', 'first_air_date',
            'poster_path', 'backdrop_path', 'vote_average', 'vote_count', 'overview')
    r = dict((k, d.get(k)) for k in keep if d.get(k) is not None)
    r['genre_ids'] = [g['id'] for g in d.get('genres', [])] or d.get('genre_ids', [])
    return r


def mylist_add(kind, tid):
    d = tmdb_details(kind, tid)
    if not d:
        notify('Titul sa nepodarilo načítať', True)
        return
    data = load_json('mylist.json', {})
    data.setdefault(kind, {})[str(tid)] = dict(slim(kind, d), added=time.time())
    save_json('mylist.json', data)
    notify('Pridané do Môjho zoznamu: %s' % tmdb_title(kind, d)[0])
    xbmc.executebuiltin('Container.Refresh')


def mylist_del(kind, tid):
    data = load_json('mylist.json', {})
    data.get(kind, {}).pop(str(tid), None)
    save_json('mylist.json', data)
    xbmc.executebuiltin('Container.Refresh')


def mylist():
    t = get_tmdb()
    genres = {}
    data = load_json('mylist.json', {})
    items = [(k, r) for k in ('movie', 'tv') for r in data.get(k, {}).values()]
    items.sort(key=lambda x: -x[1].get('added', 0))
    for kind, r in items:
        if kind not in genres:
            genres[kind] = genre_map(t, kind) if t else {}
        add_tmdb_item(kind, r, genres[kind], suffix='  [COLOR grey](%s)[/COLOR]' % ('film' if kind == 'movie' else 'seriál'))
    if not items:
        notify('Môj zoznam je prázdny – pridáš cez kontextové menu pri filme či seriáli')
    xbmcplugin.setContent(HANDLE, 'movies')
    end_dir()


def follow(tid):
    d = tmdb_details('tv', tid)
    if not d:
        notify('Seriál sa nepodarilo načítať', True)
        return
    data = load_json('follow.json', {})
    last = d.get('last_episode_to_air') or {}
    data[str(tid)] = {'t': d.get('name') or d.get('original_name') or '', 'o': d.get('original_name') or '',
                      'poster': d.get('poster_path') or '', 'added': time.time(),
                      'notified': [last.get('season_number'), last.get('episode_number')]}
    save_json('follow.json', data)
    notify('Sledujem: %s – dám vedieť, keď bude nový diel na Webshare' % data[str(tid)]['t'])
    xbmc.executebuiltin('Container.Refresh')


def unfollow(tid):
    data = load_json('follow.json', {})
    data.pop(str(tid), None)
    save_json('follow.json', data)
    xbmc.executebuiltin('Container.Refresh')


def fmt_day(iso):
    try:
        d = parse_date(iso)
        return '%d. %d.' % (d.day, d.month) + ('' if d.year == datetime.date.today().year else ' %d' % d.year)
    except ValueError:
        return iso or ''


def followed():
    """Sledované seriály ako kalendár: najprv tie, ktorým čoskoro vyjde diel."""
    data = load_json('follow.json', {})
    rows = []
    for tid, f in data.items():
        d = tmdb_details('tv', tid) or {}
        nxt = d.get('next_episode_to_air') or {}
        last = d.get('last_episode_to_air') or {}
        rows.append((nxt.get('air_date') or '9999', tid, f, d, nxt, last))
    rows.sort(key=lambda x: (x[0], x[2].get('t', '')))
    for when, tid, f, d, nxt, last in rows:
        title = d.get('name') or f.get('t', '')
        if nxt:
            info_txt = '[COLOR yellow]ďalší diel S%02dE%02d · %s[/COLOR]' % (
                nxt.get('season_number', 0), nxt.get('episode_number', 0), fmt_day(nxt.get('air_date')))
        elif d.get('status') in ('Ended', 'Canceled'):
            info_txt = '[COLOR grey]ukončený seriál[/COLOR]'
        else:
            info_txt = '[COLOR grey]termín ďalšieho dielu zatiaľ nie je[/COLOR]'
        if last:
            info_txt += '  [COLOR grey]· posledný S%02dE%02d (%s)[/COLOR]' % (
                last.get('season_number', 0), last.get('episode_number', 0), fmt_day(last.get('air_date')))
        poster = tmdb_api.image(d.get('poster_path') or f.get('poster'))
        add_dir('%s   %s' % (title, info_txt), {'action': 'show', 'id': tid, 't': title, 'o': d.get('original_name') or f.get('o', '')},
                art={'poster': poster, 'thumb': poster or 'DefaultTVShows.png',
                     'fanart': tmdb_api.image(d.get('backdrop_path'), 'w1280') or FANART},
                info={'title': title, 'plot': d.get('overview') or '', 'mediatype': 'tvshow'},
                context=[('Prestať sledovať seriál', 'RunPlugin(%s)' % url(action='unfollow', id=tid))])
    if not rows:
        notify('Zatiaľ nič nesleduješ – pri seriáli daj v kontextovom menu „Sledovať seriál“')
    xbmcplugin.setContent(HANDLE, 'tvshows')
    end_dir()


# ===================================================================== podobné, odporúčané, herci, ságy
def show_results(results, default_kind=None, title=''):
    t = get_tmdb()
    genres = {}
    shown = 0
    for r in results:
        kind = r.get('media_type') or default_kind
        if kind not in ('movie', 'tv') or not r.get('id'):
            continue
        if kind not in genres:
            genres[kind] = genre_map(t, kind) if t else {}
        add_tmdb_item(kind, r, genres[kind])
        shown += 1
    if not shown:
        notify('Nič sa nenašlo')
    if title:
        xbmcplugin.setPluginCategory(HANDLE, title)
    xbmcplugin.setContent(HANDLE, 'movies' if default_kind != 'tv' else 'tvshows')
    end_dir()


def similar(kind, tid):
    t = need_tmdb()
    if not t:
        return
    res = t.get('%s/%s/recommendations' % (kind, tid), ttl=86400).get('results', [])
    if len(res) < 5:
        res += [r for r in t.get('%s/%s/similar' % (kind, tid), ttl=86400).get('results', [])
                if r.get('id') not in set(x.get('id') for x in res)]
    d = tmdb_details(kind, tid) or {}
    show_results(res, kind, 'Podobné: %s' % tmdb_title(kind, d)[0] if d else 'Podobné')


def recommended(kind):
    """Odporúčané podľa pozretých titulov a Môjho zoznamu (bez už videných)."""
    t = need_tmdb()
    if not t:
        return
    seeds = []
    entries = sorted(WATCH.all().items(), key=lambda kv: -kv[1].get('time', 0))
    for key, e in entries:
        if kind == 'movie' and key.startswith('m:'):
            seeds.append(key[2:])
        elif kind == 'tv' and key.startswith('e:') and e.get('id') not in seeds:
            seeds.append(str(e.get('id')))
    seeds += [tid for tid in load_json('mylist.json', {}).get(kind, {}) if tid not in seeds]
    seeds = seeds[:8]
    if not seeds:
        notify('Najprv si niečo pozri alebo pridaj do Môjho zoznamu', True)
        end_dir()
        return
    seen_ids = set(str(s) for s in seeds)
    score, items = {}, {}
    for sid in seeds:
        try:
            for i, r in enumerate(t.get('%s/%s/recommendations' % (kind, sid), ttl=86400).get('results', [])[:20]):
                rid = str(r.get('id'))
                if rid in seen_ids or (kind == 'movie' and WATCH.state('m:' + rid)[0] == 'watched'):
                    continue
                score[rid] = score.get(rid, 0) + (20 - i) + (r.get('vote_average') or 0)
                items[rid] = r
        except TMDBError:
            continue
    best = sorted(items.values(), key=lambda r: -score[str(r['id'])])[:40]
    show_results(best, kind, 'Odporúčané pre teba')


def credits(kind, tid):
    t = need_tmdb()
    if not t:
        return
    path = '%s/%s/%s' % (kind, tid, 'credits' if kind == 'movie' else 'aggregate_credits')
    c = t.get(path, ttl=7 * 86400)
    people = []
    for p in c.get('crew', []):
        if p.get('job') in ('Director', 'Creator') or 'Director' in [j.get('job') for j in p.get('jobs', [])]:
            people.append((p, 'réžia'))
    if kind == 'tv':
        for p in (tmdb_details('tv', tid) or {}).get('created_by', []):
            people.append((p, 'tvorca'))
    for p in c.get('cast', [])[:25]:
        role = p.get('character') or ', '.join(r.get('character', '') for r in p.get('roles', [])[:1])
        people.append((p, role))
    seen = set()
    for p, role in people:
        if p.get('id') in seen:
            continue
        seen.add(p.get('id'))
        photo = tmdb_api.image(p.get('profile_path'), 'w185')
        add_dir('%s  [COLOR grey]%s[/COLOR]' % (p.get('name', ''), role or ''),
                {'action': 'person', 'pid': p['id'], 'n': p.get('name', '')},
                photo or 'DefaultActor.png', art={'thumb': photo or 'DefaultActor.png', 'poster': photo})
    xbmcplugin.setContent(HANDLE, 'actors')
    end_dir()


def person(pid, name):
    t = need_tmdb()
    if not t:
        return
    c = t.get('person/%s/combined_credits' % pid, ttl=7 * 86400)
    items, seen = [], set()
    for r in c.get('cast', []) + c.get('crew', []):
        key = (r.get('media_type'), r.get('id'))
        if key in seen or r.get('media_type') not in ('movie', 'tv'):
            continue
        if r.get('media_type') == 'tv' and (r.get('episode_count') or 0) < 2 and r.get('character') in ('Self', 'Himself', 'Herself'):
            continue
        seen.add(key)
        items.append(r)
    items.sort(key=lambda r: -(r.get('vote_count') or 0))
    show_results(items[:80], None, name)


def search_person():
    q = xbmcgui.Dialog().input('Hľadať herca / režiséra', type=xbmcgui.INPUT_ALPHANUM).strip()
    if not q:
        return
    t = get_tmdb()
    if not t:
        return
    res = t.get('search/person', {'query': q}, ttl=86400).get('results', [])
    if not res:
        notify('Nenašiel som „%s“' % q)
        return
    if len(res) == 1:
        p = res[0]
    else:
        labels = ['%s  (%s)' % (p.get('name', ''), ', '.join(k.get('title') or k.get('name') or '' for k in p.get('known_for', [])[:2]))
                  for p in res[:15]]
        i = xbmcgui.Dialog().select('Vyber osobu', labels)
        if i < 0:
            return
        p = res[i]
    xbmc.executebuiltin('Container.Update(%s)' % url(action='person', pid=p['id'], n=p.get('name', '')))


def saga(cid):
    t = need_tmdb()
    if not t:
        return
    c = t.get('collection/%s' % cid, ttl=7 * 86400)
    parts = sorted(c.get('parts', []), key=lambda r: r.get('release_date') or '9999')
    show_results([dict(r, media_type='movie') for r in parts], 'movie', c.get('name', 'Sága'))


def saga_of(tid):
    d = tmdb_details('movie', tid) or {}
    col = d.get('belongs_to_collection')
    if not col:
        notify('Tento film nepatrí do žiadnej ságy')
        end_dir(False)
        return
    saga(col['id'])


def search_saga():
    q = xbmcgui.Dialog().input('Hľadať ságu (napr. Harry Potter)', type=xbmcgui.INPUT_ALPHANUM).strip()
    if not q:
        return
    t = get_tmdb()
    res = t.get('search/collection', {'query': q}, ttl=86400).get('results', []) if t else []
    if not res:
        notify('Ságu „%s“ som nenašiel' % q)
        return
    i = 0 if len(res) == 1 else xbmcgui.Dialog().select('Vyber ságu', [r.get('name', '') for r in res[:15]])
    if i < 0:
        return
    xbmc.executebuiltin('Container.Update(%s)' % url(action='saga', cid=res[i]['id']))


# ===================================================================== prekvap ma, filter, trailer
def surprise():
    t = get_tmdb()
    if not t:
        notify('Najprv zadaj TMDB kľúč v nastaveniach', True)
        return
    gm = sorted(genre_map(t, 'movie').items(), key=lambda x: parser.strip_accents(x[1]))
    i = xbmcgui.Dialog().select('Prekvap ma – žáner', ['Akýkoľvek'] + [n for _, n in gm])
    if i < 0:
        return
    genre = '' if i == 0 else str(gm[i - 1][0])
    import random
    base = {'sort_by': 'popularity.desc', 'vote_average.gte': 7, 'vote_count.gte': 800, 'with_genres': genre}
    progress = xbmcgui.DialogProgress()
    progress.create('Prekvap ma', 'Hľadám dobrý film, ktorý je na Webshare…')
    tried = set()
    try:
        first = t.get('discover/movie', dict(base, page=1), ttl=86400)
        pages = max(1, min(int(first.get('total_pages') or 1), 25))
        for attempt in range(12):
            if progress.iscanceled():
                return
            res = t.get('discover/movie', dict(base, page=random.randint(1, pages)), ttl=86400).get('results', [])
            res = [r for r in res if r['id'] not in tried and WATCH.state('m:%s' % r['id'])[0] != 'watched']
            if not res:
                continue
            r = random.choice(res)
            tried.add(r['id'])
            title, orig, date = tmdb_title('movie', r)
            year = int(date[:4]) if date[:4].isdigit() else 0
            progress.update(int(100 * attempt / 12), 'Overujem: %s (%s)' % (title, year or '?'))
            if not movie_versions(title, orig, year, r['id']):
                continue
            progress.close()
            choice = xbmcgui.Dialog().yesno(
                'Prekvap ma', '[B]%s[/B] (%s)  ★ %.1f\n%s' % (title, year or '?', r.get('vote_average') or 0,
                                                            (r.get('overview') or '')[:300]),
                nolabel='Iný film', yeslabel='Pustiť')
            if choice:
                xbmc.executebuiltin('PlayMedia(%s)' % url(action='movie_play', id=r['id'], t=title, o=orig, y=year))
                return
            progress.create('Prekvap ma', 'Hľadám ďalší…')
        notify('Nenašiel som vhodný film, skús iný žáner')
    finally:
        progress.close()


FILTER_YEARS = [('Ľubovoľný rok', ''), ('od 2024', '2024'), ('od 2020', '2020'), ('od 2015', '2015'),
                ('od 2010', '2010'), ('od 2000', '2000'), ('od 1990', '1990')]
FILTER_RATING = [('Ľubovoľné hodnotenie', ''), ('6+', '6'), ('7+', '7'), ('8+', '8')]


def filter_wizard(kind):
    t = get_tmdb()
    if not t:
        notify('Najprv zadaj TMDB kľúč v nastaveniach', True)
        return
    dlg = xbmcgui.Dialog()
    provs = [('Ľubovoľná služba', '')] + [(n, pid) for n, pid, _, _ in PROVIDERS + PROVIDERS_US]
    i = dlg.select('Filter – služba', [n for n, _ in provs])
    if i < 0:
        return
    pv = provs[i][1]
    gm = [('Ľubovoľný žáner', '')] + sorted([(n, str(g)) for g, n in genre_map(t, kind).items()],
                                           key=lambda x: parser.strip_accents(x[0]))
    i = dlg.select('Filter – žáner', [n for n, _ in gm])
    if i < 0:
        return
    g = gm[i][1]
    i = dlg.select('Filter – rok', [n for n, _ in FILTER_YEARS])
    if i < 0:
        return
    yf = FILTER_YEARS[i][1]
    i = dlg.select('Filter – hodnotenie', [n for n, _ in FILTER_RATING])
    if i < 0:
        return
    rmin = FILTER_RATING[i][1]
    date_key = 'primary_release_date' if kind == 'movie' else 'first_air_date'
    sorts = [('Najpopulárnejšie', 'popularity.desc'), ('Najnovšie', date_key + '.desc'),
             ('Najlepšie hodnotené', 'vote_average.desc')]
    i = dlg.select('Filter – zoradiť', [n for n, _ in sorts])
    if i < 0:
        return
    params = {'action': 'tlist', 'kind': kind, 'src': 'filter', 'sb': sorts[i][1]}
    for k, v in (('pv', pv), ('g', g), ('yf', yf), ('r', rmin)):
        if v:
            params[k] = v
    xbmc.executebuiltin('Container.Update(%s)' % url(**params))


def trailer(kind, tid):
    t = get_tmdb()
    if not t:
        return
    vids = []
    for lang in (t.lang, 'cs-CZ', 'en-US'):
        try:
            vids += t.get('%s/%s/videos' % (kind, tid), {'language': lang}, ttl=7 * 86400).get('results', [])
        except TMDBError:
            pass
    yt = [v for v in vids if v.get('site') == 'YouTube']
    yt.sort(key=lambda v: (v.get('type') != 'Trailer', not v.get('official')))
    if not yt:
        notify('Trailer som nenašiel')
        return
    if not xbmc.getCondVisibility('System.HasAddon(plugin.video.youtube)'):
        if xbmcgui.Dialog().yesno(NAME, 'Na trailery treba doplnok YouTube.\nNainštalovať ho teraz?'):
            xbmc.executebuiltin('InstallAddon(plugin.video.youtube)')
        return
    xbmc.executebuiltin('PlayMedia(plugin://plugin.video.youtube/play/?video_id=%s)' % yt[0]['key'])


def movies_menu():
    add_action('[B]Hľadať film podľa názvu[/B]', {'action': 'search', 'mode': 'tmdb_movie'},
               'DefaultAddonsSearch.png')
    add_dir('Trendy tento týždeň', {'action': 'tlist', 'kind': 'movie', 'src': 'trending'}, 'DefaultMovies.png')
    add_dir('Rebríček – najpopulárnejšie', {'action': 'tlist', 'kind': 'movie', 'src': 'popular'}, 'DefaultMovies.png')
    add_dir('Najlepšie hodnotené všetkých čias', {'action': 'tlist', 'kind': 'movie', 'src': 'top'}, 'DefaultMovies.png')
    add_dir('Nové filmy', {'action': 'tlist', 'kind': 'movie', 'src': 'new'}, 'DefaultRecentlyAddedMovies.png')
    add_dir('V kinách', {'action': 'tlist', 'kind': 'movie', 'src': 'cinema'}, 'DefaultMovies.png')
    add_dir('Podľa žánru', {'action': 'genres', 'kind': 'movie'}, 'DefaultGenre.png')
    add_dir('Podľa roku', {'action': 'years'}, 'DefaultYear.png')
    add_dir('Zoznam A – Z', {'action': 'az_menu', 'kind': 'movie'}, 'DefaultMovieTitle.png')
    add_dir('[COLOR lime]Odporúčané pre teba[/COLOR]', {'action': 'recommended', 'kind': 'movie'}, 'DefaultMovies.png')
    add_action('[COLOR lime]Prekvap ma[/COLOR]', {'action': 'surprise'}, 'DefaultAddonsSearch.png')
    add_action('Filter (služba, žáner, rok, hodnotenie)', {'action': 'filter', 'kind': 'movie'}, 'DefaultAddonsSearch.png')
    add_action('Hľadať herca / režiséra', {'action': 'search_person'}, 'DefaultActor.png')
    add_action('Hľadať ságu', {'action': 'search_saga'}, 'DefaultSets.png')
    end_dir(cache=True)


def tvshows_menu():
    add_action('[B]Hľadať seriál podľa názvu[/B]', {'action': 'search', 'mode': 'tmdb_tv'},
               'DefaultAddonsSearch.png')
    add_dir('Trendy tento týždeň', {'action': 'tlist', 'kind': 'tv', 'src': 'trending'}, 'DefaultTVShows.png')
    add_dir('Rebríček – najpopulárnejšie', {'action': 'tlist', 'kind': 'tv', 'src': 'popular'}, 'DefaultTVShows.png')
    add_dir('Najlepšie hodnotené', {'action': 'tlist', 'kind': 'tv', 'src': 'top'}, 'DefaultTVShows.png')
    add_dir('Práve vysielané', {'action': 'tlist', 'kind': 'tv', 'src': 'airing'}, 'DefaultTVShows.png')
    add_dir('Podľa žánru', {'action': 'genres', 'kind': 'tv'}, 'DefaultGenre.png')
    add_dir('Zoznam A – Z', {'action': 'az_menu', 'kind': 'tv'}, 'DefaultTVShowTitle.png')
    add_dir('[COLOR lime]Odporúčané pre teba[/COLOR]', {'action': 'recommended', 'kind': 'tv'}, 'DefaultTVShows.png')
    add_dir('Sledované seriály (kalendár)', {'action': 'followed'}, 'DefaultTVShows.png')
    add_action('Filter (služba, žáner, rok, hodnotenie)', {'action': 'filter', 'kind': 'tv'}, 'DefaultAddonsSearch.png')
    add_action('Hľadať herca / tvorcu', {'action': 'search_person'}, 'DefaultActor.png')
    end_dir(cache=True)


def ws_menu():
    add_action('Hľadať (filmy aj seriály, zoskupené podľa titulu)', {'action': 'search', 'mode': 'movie'}, 'DefaultAddonsSearch.png')
    add_action('Hľadať súbory (seriál – podľa dielov)', {'action': 'search', 'mode': 'series'},
               'DefaultAddonsSearch.png')
    end_dir(cache=True)


# ===================================================================== TMDB zoznamy
LIST_SOURCES = {
    'movie': {
        'trending': ('trending/movie/week', {}),
        'popular': ('movie/popular', {'region': 'CZ'}),
        'top': ('movie/top_rated', {}),
        'new': ('discover/movie', {}),
        'cinema': ('movie/now_playing', {'region': 'CZ'}),
        'genre': ('discover/movie', {'sort_by': 'popularity.desc', 'vote_count.gte': 50}),
        'year': ('discover/movie', {'sort_by': 'popularity.desc', 'vote_count.gte': 20}),
        'search': ('search/movie', {}),
        'filter': ('discover/movie', {}),
        'prov_pop': ('discover/movie', {}),
        'prov_new': ('discover/movie', {}),
        'prov_top': ('discover/movie', {}),
        'prov_kids': ('discover/movie', {}),
        'cz_pop': ('discover/movie', {}),
        'cz_top': ('discover/movie', {}),
        'cz_new': ('discover/movie', {}),
        'cz_classic': ('discover/movie', {}),
        'cz_dec': ('discover/movie', {}),
        'cz_kids': ('discover/movie', {}),
    },
    'tv': {
        'trending': ('trending/tv/week', {}),
        'popular': ('tv/popular', {}),
        'top': ('tv/top_rated', {}),
        'airing': ('tv/on_the_air', {}),
        'genre': ('discover/tv', {'sort_by': 'popularity.desc', 'vote_count.gte': 30}),
        'search': ('search/tv', {}),
        'filter': ('discover/tv', {}),
        'prov_pop': ('discover/tv', {}),
        'prov_new': ('discover/tv', {}),
        'prov_top': ('discover/tv', {}),
        'prov_kids': ('discover/tv', {}),
        'net_pop': ('discover/tv', {}),
        'net_new': ('discover/tv', {}),
        'net_top': ('discover/tv', {}),
    },
}
EXTRA_KEYS = ('g', 'y', 'q', 'pv', 'nw', 'yf', 'r', 'sb')
WATCH_REGION = 'CZ'
# TMDB ID služieb (overené cez /watch/providers): (názov, id, región, typ ponuky)
PROVIDERS = [
    ('Netflix', '8', 'CZ', 'flatrate'), ('Apple TV+', '350', 'CZ', 'flatrate'),
    ('Disney+', '337', 'CZ', 'flatrate'), ('HBO Max', '1899', 'CZ', 'flatrate'),
    ('Prime Video', '119', 'CZ', 'flatrate'), ('SkyShowtime', '1773', 'CZ', 'flatrate'),
    ('Oneplay', '2536', 'CZ', 'flatrate'), ('Canal+', '381', 'CZ', 'flatrate'), ('Voyo (SK)', '627', 'SK', 'flatrate'), ('Prima+', '1928', 'CZ', 'flatrate'),
]
PROVIDERS_US = [
    ('Peacock', '386', 'US', 'flatrate'), ('Paramount+', '2303', 'US', 'flatrate'),
    ('Hulu', '15', 'US', 'flatrate'), ('Starz', '43', 'US', 'flatrate'),
    ('AMC+', '526', 'US', 'flatrate'), ('MGM+', '34', 'US', 'flatrate'),
    ('BritBox', '151', 'US', 'flatrate'), ('Crunchyroll', '283', 'US', 'flatrate'),
    ('Shudder', '99', 'US', 'flatrate'), ('Discovery+', '520', 'US', 'flatrate'),
    ('Tubi (zdarma)', '73', 'US', 'free|ads'), ('Pluto TV (zdarma)', '300', 'US', 'free|ads'),
    ('The Roku Channel (zdarma)', '207', 'US', 'free|ads'),
]
PROV_INFO = dict((pid, (name, region, mt)) for name, pid, region, mt in PROVIDERS + PROVIDERS_US)


def prov_region(pid):
    return PROV_INFO.get(str(pid), ('', WATCH_REGION, 'flatrate'))[1:]


def source_request(kind, src):
    path, base = LIST_SOURCES[kind][src]
    p = dict(base)
    if src == 'new':
        today = datetime.date.today()
        p.update({'sort_by': 'popularity.desc', 'with_release_type': '4|5', 'vote_count.gte': 10,
                  'release_date.gte': (today - datetime.timedelta(days=180)).isoformat(),
                  'release_date.lte': today.isoformat()})
    if src == 'genre':
        p['with_genres'] = PARAMS.get('g', '')
    if src == 'year':
        p['primary_release_year'] = PARAMS.get('y', '')
    if src == 'search':
        p['query'] = PARAMS.get('q', '')
    if src == 'filter':
        p.update({'sort_by': PARAMS.get('sb', 'popularity.desc'), 'with_genres': PARAMS.get('g', ''),
                  'vote_average.gte': PARAMS.get('r', ''),
                  'vote_count.gte': 300 if PARAMS.get('sb') == 'vote_average.desc' else 30})
        if PARAMS.get('yf'):
            p['primary_release_date.gte' if kind == 'movie' else 'first_air_date.gte'] = '%s-01-01' % PARAMS['yf']
        if PARAMS.get('sb', '').startswith(('primary_release_date', 'first_air_date')):
            p[('primary_release_date' if kind == 'movie' else 'first_air_date') + '.lte'] = datetime.date.today().isoformat()
        if PARAMS.get('pv'):
            region, mt = prov_region(PARAMS['pv'])
            p.update({'with_watch_providers': PARAMS['pv'], 'watch_region': region,
                      'with_watch_monetization_types': mt})
    if src.startswith('net_'):
        today = datetime.date.today().isoformat()
        p['with_networks'] = PARAMS.get('nw', '')
        if src == 'net_pop':
            p['sort_by'] = 'popularity.desc'
        elif src == 'net_new':
            p.update({'sort_by': 'first_air_date.desc', 'first_air_date.lte': today})
        else:
            p.update({'sort_by': 'vote_average.desc', 'vote_count.gte': 20})
    if src.startswith('prov_'):
        today = datetime.date.today().isoformat()
        date_key = 'primary_release_date' if kind == 'movie' else 'first_air_date'
        region, mt = prov_region(PARAMS.get('pv', ''))
        p.update({'with_watch_providers': PARAMS.get('pv', ''), 'watch_region': region,
                  'with_watch_monetization_types': mt})
        if src == 'prov_pop':
            p['sort_by'] = 'popularity.desc'
        elif src == 'prov_kids':
            p.update(KIDS_FILTER[kind])
        elif src == 'prov_new':
            p.update({'sort_by': date_key + '.desc', date_key + '.lte': today, 'vote_count.gte': 5})
        else:
            p.update({'sort_by': 'vote_average.desc',
                      'vote_count.gte': 200 if kind == 'movie' else 100})
    if src.startswith('cz_'):
        today = datetime.date.today()
        p.update({'with_original_language': 'cs|sk', 'sort_by': 'popularity.desc', 'vote_count.gte': 5})
        if src == 'cz_top':
            p.update({'sort_by': 'vote_average.desc', 'vote_count.gte': 100})
        elif src == 'cz_new':
            p.update({'primary_release_date.gte': (today - datetime.timedelta(days=730)).isoformat(),
                      'primary_release_date.lte': today.isoformat(), 'vote_count.gte': 1})
        elif src == 'cz_classic':
            p.update({'primary_release_date.lte': '1990-12-31', 'sort_by': 'vote_count.desc'})
        elif src == 'cz_dec':
            d = int(PARAMS.get('yf') or 1980)
            p.update({'primary_release_date.gte': '%d-01-01' % d, 'primary_release_date.lte': '%d-12-31' % (d + 9),
                      'sort_by': 'vote_count.desc'})
        elif src == 'cz_kids':
            p.update({'with_genres': '10751|14', 'without_genres': '27,53,80'})
    return path, p


# rozprávky: rodinné filmy; detské a rodinné seriály (bez horrorov a krimi)
KIDS_FILTER = {
    'movie': {'sort_by': 'popularity.desc', 'with_genres': '10751', 'without_genres': '27,53,80',
              'vote_count.gte': 10},
    'tv': {'sort_by': 'popularity.desc', 'with_genres': '10762|10751', 'without_genres': '80,9648',
           'vote_count.gte': 3},
}


def genre_map(t, kind):
    data = t.get('genre/%s/list' % kind, ttl=7 * 86400)
    return dict((g['id'], g['name']) for g in data.get('genres', []))


def fill_overviews(t, path, params, results):
    """Keď chýba slovenský popis, doplníme český (jedna požiadavka navyše)."""
    if t.lang == 'cs-CZ' or all(r.get('overview') for r in results):
        return
    try:
        cz = t.get(path, dict(params, language='cs-CZ'))
    except TMDBError:
        return
    by_id = dict((r.get('id'), r) for r in cz.get('results', []))
    for r in results:
        if not r.get('overview') and r.get('id') in by_id:
            r['overview'] = by_id[r['id']].get('overview', '')


def tmdb_title(kind, r):
    if kind == 'movie':
        return (r.get('title') or r.get('original_title') or '', r.get('original_title') or '',
                r.get('release_date') or '')
    return (r.get('name') or r.get('original_name') or '', r.get('original_name') or '',
            r.get('first_air_date') or '')


def watch_mark(label, key, info=None, context=None):
    state, pct = WATCH.state(key)
    if state == 'watched':
        label = '[COLOR lime][videné][/COLOR] ' + label
        if info is not None:
            info['playcount'] = 1
    elif state == 'progress':
        label += '  [COLOR yellow]▶ %d %%[/COLOR]' % pct
    if context is not None:
        if state == 'watched':
            context.append(('Označiť ako nevidené', 'RunPlugin(%s)' % url(action='mark', key=key, w=0)))
        else:
            context.append(('Označiť ako videné', 'RunPlugin(%s)' % url(action='mark', key=key, w=1)))
    return label


def add_tmdb_item(kind, r, genres, suffix='', prefix=''):
    title, orig, date = tmdb_title(kind, r)
    year = int(date[:4]) if date[:4].isdigit() else 0
    rating = r.get('vote_average') or 0
    label = prefix + title + (' (%d)' % year if year else '')
    if rating:
        label += '  [COLOR gold]★ %.1f[/COLOR]' % rating
    label += suffix
    art = {'poster': tmdb_api.image(r.get('poster_path')),
           'thumb': tmdb_api.image(r.get('poster_path'), 'w342') or 'DefaultVideo.png',
           'fanart': tmdb_api.image(r.get('backdrop_path'), 'w1280') or FANART}
    plot = r.get('overview') or ''
    if orig and orig != title:
        plot = '[I]%s[/I]\n%s' % (orig, plot)
    info = {'title': title, 'originaltitle': orig, 'plot': plot, 'year': year,
            'rating': rating, 'votes': r.get('vote_count') or 0, 'premiered': date,
            'genre': [genres[g] for g in r.get('genre_ids', []) if g in genres],
            'mediatype': 'movie' if kind == 'movie' else 'tvshow'}
    extra_ctx = catalog_context(kind, r['id'], title)
    if kind == 'movie':
        params = {'id': r['id'], 't': title, 'o': orig, 'y': year}
        context = [('Stiahnuť najlepšiu verziu',
                    'RunPlugin(%s)' % url(action='download_best', k='movie', **params))]
        label = watch_mark(label, 'm:%s' % r['id'], info, context)
        context += extra_ctx
        if setting_bool('autoplay'):
            context.append(('Zobraziť všetky verzie',
                            'Container.Update(%s)' % url(action='movie', **params)))
            add_playable(label, dict(params, action='movie_play'), art, info, context)
        else:
            add_dir(label, dict(params, action='movie'), art=art, info=info, context=context)
    else:
        if str(r['id']) in load_json('follow.json', {}):
            label += '  [COLOR lightskyblue](sledujem)[/COLOR]'
        add_dir(label, {'action': 'show', 'id': r['id'], 't': title, 'o': orig},
                art=art, info=info, context=extra_ctx)


def catalog_context(kind, tid, title):
    """Spoločné kontextové menu pre film/seriál z katalógu."""
    tid = str(tid)
    ctx = []
    if tid in load_json('mylist.json', {}).get(kind, {}):
        ctx.append(('Odstrániť z Môjho zoznamu', 'RunPlugin(%s)' % url(action='mylist_del', kind=kind, id=tid)))
    else:
        ctx.append(('Pridať do Môjho zoznamu', 'RunPlugin(%s)' % url(action='mylist_add', kind=kind, id=tid)))
    if kind == 'tv':
        if tid in load_json('follow.json', {}):
            ctx.append(('Prestať sledovať seriál', 'RunPlugin(%s)' % url(action='unfollow', id=tid)))
        else:
            ctx.append(('Sledovať seriál (nové diely)', 'RunPlugin(%s)' % url(action='follow', id=tid)))
    ctx.append(('Podobné tituly', 'Container.Update(%s)' % url(action='similar', kind=kind, id=tid)))
    ctx.append(('Herci a tvorcovia', 'Container.Update(%s)' % url(action='credits', kind=kind, id=tid)))
    if kind == 'movie':
        ctx.append(('Celá sága', 'Container.Update(%s)' % url(action='saga_of', id=tid)))
    ctx.append(('Pozrieť trailer', 'RunPlugin(%s)' % url(action='trailer', kind=kind, id=tid)))
    return ctx


def tlist(kind, src, page):
    t = need_tmdb()
    if not t:
        return
    path, p = source_request(kind, src)
    p['page'] = page
    data = t.get(path, p, ttl=3 * 3600)
    results = [r for r in data.get('results', []) if r.get('media_type', kind) == kind]
    fill_overviews(t, path, p, results)
    genres = genre_map(t, kind)
    for r in results:
        add_tmdb_item(kind, r, genres)
    pages = min(int(data.get('total_pages') or 1), 500)
    if page < pages:
        nxt = {'action': 'tlist', 'kind': kind, 'src': src, 'page': page + 1}
        nxt.update(dict((k, PARAMS[k]) for k in EXTRA_KEYS if k in PARAMS))
        add_dir('[COLOR yellow]Ďalšia strana (%d / %d) »[/COLOR]' % (page + 1, pages), nxt)
    if not results:
        notify('Nič sa nenašlo')
    xbmcplugin.setContent(HANDLE, 'movies' if kind == 'movie' else 'tvshows')
    end_dir()


def genres_menu(kind):
    t = need_tmdb()
    if not t:
        return
    for gid, name in sorted(genre_map(t, kind).items(), key=lambda x: parser.strip_accents(x[1])):
        add_dir(name, {'action': 'tlist', 'kind': kind, 'src': 'genre', 'g': gid}, 'DefaultGenre.png')
    end_dir(cache=True)


def years_menu():
    for y in range(datetime.date.today().year, 1949, -1):
        add_dir(str(y), {'action': 'tlist', 'kind': 'movie', 'src': 'year', 'y': y}, 'DefaultYear.png')
    end_dir(cache=True)


# ---------------------------------------------------------------- A – Z
AZ_LETTERS = ['0-9'] + [chr(c) for c in range(ord('A'), ord('Z') + 1)]


def az_key(kind, r):
    text = r.get('original_title') if kind == 'movie' else r.get('original_name')
    text = parser.strip_accents(text or '').strip().upper()
    if not text:
        return '~'
    c = text[0]
    if c.isdigit():
        return '0'
    return c if 'A' <= c <= 'Z' else '~'


def az_request(kind):
    if kind == 'movie':
        return 'discover/movie', {'sort_by': 'original_title.asc', 'vote_count.gte': 300}
    return 'discover/tv', {'sort_by': 'original_name.asc', 'vote_count.gte': 150}


def az_menu(kind):
    for letter in AZ_LETTERS:
        add_dir(letter, {'action': 'az', 'kind': kind, 'l': letter}, 'DefaultFolder.png')
    end_dir(cache=True)


def az_start_page(t, kind, letter):
    """Binárne vyhľadá prvú stranu, kde začínajú názvy na dané písmeno (výsledok sa pamätá 7 dní)."""
    if letter == '0-9':
        return 1
    cache = load_json('az_pages.json', {})
    ck = '%s|%s|%s' % (kind, t.lang, letter)
    hit = cache.get(ck)
    if hit and time.time() - hit[1] < 7 * 86400:
        return hit[0]
    path, base = az_request(kind)

    def page_data(n):
        return t.get(path, dict(base, page=n), ttl=7 * 86400)

    first = page_data(1)
    lo, hi = 1, min(int(first.get('total_pages') or 1), 500)
    progress = xbmcgui.DialogProgress()
    progress.create(NAME, 'Hľadám písmeno %s…' % letter)
    try:
        step = 0
        while lo < hi:
            mid = (lo + hi) // 2
            step += 1
            progress.update(min(95, step * 11))
            res = page_data(mid).get('results', [])
            last = az_key(kind, res[-1]) if res else '~'
            if last >= letter:
                hi = mid
            else:
                lo = mid + 1
    finally:
        progress.close()
    cache[ck] = [lo, time.time()]
    save_json('az_pages.json', cache)
    return lo


def az_list(kind, letter, page):
    t = need_tmdb()
    if not t:
        return
    if not page:
        page = az_start_page(t, kind, letter)
    path, base = az_request(kind)
    data = t.get(path, dict(base, page=page), ttl=7 * 86400)
    want = '0' if letter == '0-9' else letter
    results = data.get('results', [])
    shown = [r for r in results if az_key(kind, r) == want]
    fill_overviews(t, path, dict(base, page=page), shown)
    genres = genre_map(t, kind)
    for r in shown:
        add_tmdb_item(kind, r, genres)
    pages = min(int(data.get('total_pages') or 1), 500)
    if results and az_key(kind, results[-1]) == want and page < pages:
        add_dir('[COLOR yellow]Ďalej na %s »[/COLOR]' % letter,
                {'action': 'az', 'kind': kind, 'l': letter, 'page': page + 1})
    if not shown:
        notify('Na písmeno %s nič nie je' % letter)
    xbmcplugin.setContent(HANDLE, 'movies' if kind == 'movie' else 'tvshows')
    end_dir()


# ===================================================================== film
def movie(tid, title, orig, year):
    versions = movie_versions(title, orig, year, tid)
    if not versions:
        notify('Na Webshare som „%s“ nenašiel' % title)
    art = movie_art(tid)
    add_files(versions, art, {'k': 'movie', 'id': tid, 't': title, 'o': orig, 'y': year})
    xbmcplugin.setContent(HANDLE, 'videos')
    xbmcplugin.setPluginCategory(HANDLE, title)
    end_dir()


def movie_art(tid):
    t = get_tmdb()
    if not t:
        return {}
    try:
        d = t.get('movie/%s' % tid, ttl=7 * 86400)
    except TMDBError:
        return {}
    return {'poster': tmdb_api.image(d.get('poster_path')),
            'fanart': tmdb_api.image(d.get('backdrop_path'), 'w1280') or FANART}


def movie_play(title, orig, year, tid=None):
    versions = movie_versions(title, orig, year, tid)
    if not versions:
        notify('Na Webshare som „%s“ nenašiel' % title, True)
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    log('Automaticky vybraté: %s' % versions[0].get('name'))
    start_playback([f['ident'] for f in versions[:6]],
                   dict(PARAMS, k='movie', id=tid or PARAMS.get('id', ''), t=title, o=orig, y=year), title)


# ===================================================================== seriál
def show_files(tid, title, orig):
    """Všetky diely seriálu, ktoré sú na Webshare: {(s, e): [verzie]} (cache 1 h)."""
    extra = alt_titles('tv', tid)
    variants = search_variants(orig, title, *extra)
    eps, seen, everything = {}, set(), []
    for q in query_variants(orig, title, *extra):
        for f in prepare(series_files(q)):
            ep = f['meta']['episode']
            if not ep or f['ident'] in seen:
                continue
            if not matches_title(parser.title_part(f.get('name', '')), variants):
                continue
            seen.add(f['ident'])
            everything.append(f)
            eps.setdefault(ep, []).append(f)
    if extra:
        guess_czech(everything, extra[0], orig)
    return eps


def ws_badge(files):
    """'WS 1080p CZ' pre zoznam dielov."""
    best, langs = group_summary(files)
    return '[COLOR lime]WS %s%s[/COLOR]' % (best, (' ' + ' '.join(langs)) if langs else '')


def show_available(tid, title, orig):
    """Zoznam len tých dielov, ktoré na Webshare naozaj sú."""
    eps = show_files(tid, title, orig)
    t = get_tmdb()
    names = {}
    if t:
        for sn in sorted(set(s for s, _ in eps)):
            try:
                for ep in t.get('tv/%s/season/%s' % (tid, sn), ttl=12 * 3600).get('episodes', []):
                    names[(sn, ep.get('episode_number'))] = ep
            except TMDBError:
                pass
    autoplay = setting_bool('autoplay')
    for (sn, en) in sorted(eps):
        ep = names.get((sn, en), {})
        label = 'S%02dE%02d  %s   %s  [COLOR grey](%d %s)[/COLOR]' % (
            sn, en, ep.get('name') or '', ws_badge(eps[(sn, en)]), len(eps[(sn, en)]),
            plural(len(eps[(sn, en)]), 'verzia', 'verzie', 'verzií'))
        info = {'title': ep.get('name') or label, 'plot': ep.get('overview') or '', 'tvshowtitle': title,
                'season': sn, 'episode': en, 'mediatype': 'episode'}
        still = tmdb_api.image(ep.get('still_path'), 'w300')
        art = {'thumb': still or 'DefaultTVShows.png', 'fanart': FANART}
        params = {'id': tid, 's': sn, 'e': en, 't': title, 'o': orig, 'en': ep.get('name') or '',
                  'rt': ep.get('runtime') or 0}
        context = [('Stiahnuť najlepšiu verziu', 'RunPlugin(%s)' % url(action='download_best', k='tv', **params))]
        label = watch_mark(label, 'e:%s:%s:%s' % (tid, sn, en), info, context)
        if autoplay:
            add_playable(label, dict(params, action='episode_play'), art, info, context)
        else:
            add_dir(label, dict(params, action='episode'), art=art, info=info, context=context)
    if not eps:
        notify('Na Webshare som k „%s“ nenašiel žiadne diely' % title)
    xbmcplugin.setContent(HANDLE, 'episodes')
    xbmcplugin.setPluginCategory(HANDLE, '%s – na Webshare' % title)
    end_dir()


def show(tid, title, orig):
    t = need_tmdb()
    if not t:
        return
    d = t.get('tv/%s' % tid, ttl=86400)
    seasons = [s for s in d.get('seasons', []) if s.get('season_number', 0) > 0] or d.get('seasons', [])
    if len(seasons) == 1:
        season(tid, seasons[0]['season_number'], title, orig)
        return
    fan = tmdb_api.image(d.get('backdrop_path'), 'w1280') or FANART
    eps = show_files(tid, title, orig)
    total = len(eps)
    if total:
        add_dir('[B][COLOR lime]Na Webshare: %d %s – zobraziť všetky[/COLOR][/B]'
                % (total, plural(total, 'diel', 'diely', 'dielov')),
                {'action': 'show_ws', 'id': tid, 't': title, 'o': orig},
                tmdb_api.image(d.get('poster_path')) or 'DefaultTVShows.png',
                art={'fanart': fan})
    else:
        add_action('[COLOR grey]Na Webshare som k tomuto seriálu nenašiel žiadne diely[/COLOR]',
                   {'action': 'noop'}, 'DefaultIconInfo.png')
    for s in seasons:
        n = s.get('season_number', 0)
        count = s.get('episode_count') or 0
        year = (s.get('air_date') or '')[:4]
        on_ws = len([1 for (sn, _) in eps if sn == n])
        ws_txt = (' · [COLOR lime]na Webshare %d[/COLOR]' % on_ws) if on_ws else ' · [COLOR grey]na Webshare 0[/COLOR]'
        label = '%s  [COLOR grey](%d %s%s)[/COLOR]%s' % (
            s.get('name') or '%d. séria' % n, count, plural(count, 'diel', 'diely', 'dielov'),
            ', ' + year if year else '', ws_txt)
        poster = tmdb_api.image(s.get('poster_path') or d.get('poster_path'))
        add_dir(label, {'action': 'season', 'id': tid, 's': n, 't': title, 'o': orig},
                art={'poster': poster, 'thumb': poster or 'DefaultTVShows.png', 'fanart': fan},
                info={'title': label, 'plot': s.get('overview') or d.get('overview') or '',
                      'tvshowtitle': title, 'season': n, 'mediatype': 'season'})
    xbmcplugin.setContent(HANDLE, 'seasons')
    xbmcplugin.setPluginCategory(HANDLE, title)
    end_dir()


def season(tid, n, title, orig):
    t = need_tmdb()
    if not t:
        return
    d = t.get('tv/%s/season/%s' % (tid, n), ttl=12 * 3600)
    show_d = t.get('tv/%s' % tid, ttl=86400)
    fan = tmdb_api.image(show_d.get('backdrop_path'), 'w1280') or FANART
    autoplay = setting_bool('autoplay')
    today = datetime.date.today().isoformat()
    eps = show_files(tid, title, orig)
    for e in d.get('episodes', []):
        en = e.get('episode_number', 0)
        aired = e.get('air_date') or ''
        label = 'S%02dE%02d  %s' % (n, en, e.get('name') or '')
        if aired and aired > today:
            label = '[COLOR grey]%s  (vyjde %s)[/COLOR]' % (label, aired)
        elif (n, en) in eps:
            label += '   ' + ws_badge(eps[(n, en)])
        else:
            label = '[COLOR grey]%s  · nie je na Webshare[/COLOR]' % label
        still = tmdb_api.image(e.get('still_path'), 'w300')
        art = {'thumb': still or tmdb_api.image(d.get('poster_path'), 'w342') or 'DefaultTVShows.png',
               'poster': tmdb_api.image(d.get('poster_path') or show_d.get('poster_path')),
               'fanart': fan}
        info = {'title': e.get('name') or label, 'plot': e.get('overview') or '', 'premiered': aired,
                'tvshowtitle': title, 'season': n, 'episode': en, 'mediatype': 'episode',
                'rating': e.get('vote_average') or 0, 'votes': e.get('vote_count') or 0}
        params = {'id': tid, 's': n, 'e': en, 't': title, 'o': orig, 'en': e.get('name') or '',
                  'rt': e.get('runtime') or 0}
        context = [('Stiahnuť najlepšiu verziu',
                    'RunPlugin(%s)' % url(action='download_best', k='tv', **params))]
        label = watch_mark(label, 'e:%s:%s:%s' % (tid, n, en), info, context)
        if autoplay:
            context.append(('Zobraziť všetky verzie',
                            'Container.Update(%s)' % url(action='episode', **params)))
            add_playable(label, dict(params, action='episode_play'), art, info, context)
        else:
            add_dir(label, dict(params, action='episode'), art=art, info=info, context=context)
    xbmcplugin.setContent(HANDLE, 'episodes')
    xbmcplugin.setPluginCategory(HANDLE, '%s – %d. séria' % (title, n))
    end_dir()


def episode(title, orig, s, e, tid=None):
    versions = episode_versions(title, orig, s, e, tid)
    if not versions:
        notify('Diel S%02dE%02d som na Webshare nenašiel' % (s, e))
    art = None
    t = get_tmdb()
    if t and tid:
        try:
            d = t.get('tv/%s' % tid, ttl=86400)
            art = {'poster': tmdb_api.image(d.get('poster_path')),
                   'fanart': tmdb_api.image(d.get('backdrop_path'), 'w1280') or FANART}
        except TMDBError:
            pass
    add_files(versions, art, {'k': 'tv', 'id': tid or '', 't': title, 'o': orig, 's': s, 'e': e,
                               'en': PARAMS.get('en', ''), 'rt': PARAMS.get('rt', 0)})
    xbmcplugin.setContent(HANDLE, 'videos')
    xbmcplugin.setPluginCategory(HANDLE, '%s S%02dE%02d' % (title, s, e))
    end_dir()


def episode_play(title, orig, s, e, tid=None):
    versions = episode_versions(title, orig, s, e, tid)
    if not versions:
        notify('Diel S%02dE%02d som na Webshare nenašiel' % (s, e), True)
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    start_playback([f['ident'] for f in versions[:6]],
                   dict(PARAMS, k='tv', id=tid or PARAMS.get('id', ''), t=title, o=orig, s=s, e=e),
                   '%s S%02dE%02d' % (title, s, e))


# ===================================================================== Webshare – priame hľadanie
def search(mode):
    headings = {'movie': 'Hľadať súbory na Webshare', 'series': 'Hľadať seriál na Webshare',
                'tmdb_movie': 'Hľadať film', 'tmdb_tv': 'Hľadať seriál'}
    extra = {}
    if mode == 'chan':
        extra = {'nw': PARAMS.get('nw', ''), 'n': PARAMS.get('n', '')}
        headings['chan'] = 'Hľadať v %s' % extra['n']
    if mode == 'prov':
        extra = {'pv': PARAMS.get('pv', ''), 'kind': PARAMS.get('kind', 'tv'), 'n': PARAMS.get('n', '')}
        headings['prov'] = 'Hľadať v %s – %s' % (extra['n'], 'seriály' if extra['kind'] == 'tv' else 'filmy')
    q = xbmcgui.Dialog().input(headings.get(mode, 'Hľadať'), type=xbmcgui.INPUT_ALPHANUM).strip()
    if not q:
        return
    add_history(q, mode, extra)
    xbmc.executebuiltin('Container.Update(%s)' % history_target(q, mode, extra))


def search_groups(q):
    t = get_tmdb()
    files = prepare(series_files(q))
    if not t:
        return None, files, {}
    data = t.get('search/multi', {'query': q}, ttl=86400)
    candidates = [make_candidate(r['media_type'], r) for r in data.get('results', [])
                  if r.get('media_type') in ('movie', 'tv')][:20]
    return candidates, files, assign(files, candidates)


def group_summary(files):
    best = max(parser.quality_rank(f['meta']) for f in files)
    best_label = 'CAM' if best == 0 else parser.quality_label(
        max(f['meta']['quality'] for f in files if parser.quality_rank(f['meta']) == best))
    langs = sorted(set(l for f in files for l in f['meta']['langs']))
    return best_label, langs


def results(q, page=0):
    candidates, files, groups = search_groups(q)
    if candidates is None:
        add_files(sort_versions(files))
        end_dir()
        return
    genres = {}
    for c in candidates:
        found = groups.get(c['id'])
        if not found:
            continue
        r = c['r']
        best, langs = group_summary(found)
        if c['kind'] == 'movie':
            count = len(found)
            extra = '%d %s' % (count, plural(count, 'verzia', 'verzie', 'verzií'))
        else:
            eps = len(set(f['meta']['episode'] for f in found))
            extra = 'seriál · %d %s' % (eps, plural(eps, 'diel', 'diely', 'dielov'))
        label = '%s%s   [COLOR gold]%s[/COLOR]%s · %s' % (
            c['title'], ' (%d)' % c['year'] if c['year'] else '', best,
            ' · [COLOR lightskyblue]%s[/COLOR]' % ' '.join(langs) if langs else '', extra)
        art = {'poster': tmdb_api.image(r.get('poster_path')),
               'thumb': tmdb_api.image(r.get('poster_path'), 'w342') or 'DefaultVideo.png',
               'fanart': tmdb_api.image(r.get('backdrop_path'), 'w1280') or FANART}
        plot = r.get('overview') or ''
        if c['orig'] and c['orig'] != c['title']:
            plot = '[I]%s[/I]\n%s' % (c['orig'], plot)
        info = {'title': c['title'], 'originaltitle': c['orig'], 'plot': plot, 'year': c['year'],
                'rating': r.get('vote_average') or 0, 'votes': r.get('vote_count') or 0,
                'mediatype': 'movie' if c['kind'] == 'movie' else 'tvshow'}
        if c['kind'] == 'movie':
            add_dir(label, {'action': 'group', 'q': q, 'id': c['id']}, art=art, info=info)
        else:
            add_dir(label, {'action': 'show', 'id': c['id'], 't': c['title'], 'o': c['orig']},
                    art=art, info=info)
    other = groups.get('other', [])
    if other:
        add_dir('[COLOR grey]Ostatné súbory (%d)[/COLOR]' % len(other),
                {'action': 'group', 'q': q, 'id': 'other'}, 'DefaultFolder.png')
    if not files:
        notify('Na Webshare sa nič nenašlo')
    xbmcplugin.setContent(HANDLE, 'movies')
    xbmcplugin.setPluginCategory(HANDLE, q)
    end_dir()


def group(q, gid):
    candidates, files, groups = search_groups(q)
    chosen = groups.get(gid, []) if candidates is not None else files
    art = {}
    for c in candidates or []:
        if c['id'] == gid:
            art = {'poster': tmdb_api.image(c['r'].get('poster_path')),
                   'fanart': tmdb_api.image(c['r'].get('backdrop_path'), 'w1280') or FANART}
            xbmcplugin.setPluginCategory(HANDLE, c['title'])
    add_files(sort_versions(chosen), art)
    xbmcplugin.setContent(HANDLE, 'videos')
    end_dir()


RECENT_TTL = 1800
RECENT_MAX_TITLES = 40


def recent_queries():
    y = datetime.date.today().year
    return [str(y), str(y - 1), 'cz', 'sk', '1080p']


def recent_files():
    """Najnovšie nahratia. Webshare nedá dátum ani prázdne hľadanie, preto viac všeobecných
    dopytov zoradených od najnovších, spojených striedavo (zachová sa približné poradie)."""
    cache = load_json('recent_cache.json', {})
    if cache and time.time() - cache.get('time', 0) < RECENT_TTL:
        return cache['files']
    client = get_client()
    lists = []
    queries = recent_queries()
    progress = xbmcgui.DialogProgress()
    progress.create(NAME, 'Načítavam najnovšie nahratia…')
    try:
        for i, q in enumerate(queries):
            progress.update(int(100 * i / len(queries)))
            _, files = client.search(q, sort='recent', limit=100)
            lists.append(files)
    finally:
        progress.close()
    merged, seen = [], set()
    for i in range(max([len(l) for l in lists] or [0])):
        for l in lists:
            if i < len(l) and l[i].get('ident') not in seen:
                seen.add(l[i].get('ident'))
                merged.append(l[i])
    keep = ('ident', 'name', 'size', 'img', 'password', 'positive_votes', 'negative_votes')
    merged = [dict((k, f.get(k, '')) for k in keep) for f in merged]
    save_json('recent_cache.json', {'time': time.time(), 'files': merged})
    return merged


def recent_groups(kind):
    groups = {}
    for f in prepare(recent_files()):
        is_ep = bool(f['meta']['episode'])
        if is_ep != (kind == 'tv'):
            continue
        title, year = parser.clean_title(f.get('name', ''))
        if len(title) < 2:
            continue
        key = (title, 0 if kind == 'tv' else (year or 0))
        groups.setdefault(key, []).append(f)
    return groups


def recent_menu():
    add_dir('Filmy', {'action': 'recent', 'kind': 'movie'}, 'DefaultMovies.png')
    add_dir('Seriály – nové diely', {'action': 'recent', 'kind': 'tv'}, 'DefaultTVShows.png')
    add_dir('Všetky súbory (zoznam)', {'action': 'recent_all'}, 'DefaultFolder.png')
    add_action('[COLOR grey]Obnoviť[/COLOR]', {'action': 'recent_refresh'}, 'DefaultAddonsUpdates.png')
    end_dir()


def recent(kind):
    groups = recent_groups(kind)
    t = get_tmdb()
    progress = xbmcgui.DialogProgress()
    progress.create(NAME, 'Priraďujem plagáty…')
    shown = 0
    try:
        items = list(groups.items())[:RECENT_MAX_TITLES]
        for i, ((title, year), files) in enumerate(items):
            progress.update(int(100 * i / max(1, len(items))))
            best, langs = group_summary(files)
            if kind == 'tv':
                eps = sorted(set(f['meta']['episode'] for f in files))
                extra = ', '.join('S%02dE%02d' % e for e in eps[:3]) + ('…' if len(eps) > 3 else '')
            else:
                extra = '%d %s' % (len(files), plural(len(files), 'verzia', 'verzie', 'verzií'))
            tail = '   [COLOR gold]%s[/COLOR]%s · %s' % (
                best, ' · [COLOR lightskyblue]%s[/COLOR]' % ' '.join(langs) if langs else '', extra)
            c = None
            if t:
                try:
                    params = {'query': title}
                    if year:
                        params['year' if kind == 'movie' else 'first_air_date_year'] = year
                    res = t.get('search/%s' % kind, params, ttl=7 * 86400).get('results', [])
                    if res:
                        cand = make_candidate(kind, res[0])
                        if any(match_score(f, cand) is not None for f in files):
                            c = cand
                except TMDBError:
                    pass
            if c:
                r = c['r']
                label = c['title'] + (' (%d)' % c['year'] if c['year'] else '') + tail
                art = {'poster': tmdb_api.image(r.get('poster_path')),
                       'thumb': tmdb_api.image(r.get('poster_path'), 'w342') or 'DefaultVideo.png',
                       'fanart': tmdb_api.image(r.get('backdrop_path'), 'w1280') or FANART}
                info = {'title': c['title'], 'originaltitle': c['orig'], 'plot': r.get('overview') or '',
                        'year': c['year'], 'rating': r.get('vote_average') or 0,
                        'votes': r.get('vote_count') or 0,
                        'mediatype': 'movie' if kind == 'movie' else 'tvshow'}
                if kind == 'movie':
                    add_dir(label, {'action': 'movie', 'id': c['id'], 't': c['title'], 'o': c['orig'],
                                    'y': c['year']}, art=art, info=info)
                else:
                    add_dir(label, {'action': 'show', 'id': c['id'], 't': c['title'], 'o': c['orig']},
                            art=art, info=info)
            else:
                label = title.title() + (' (%d)' % year if year else '') + tail
                add_dir(label, {'action': 'recent_group', 'kind': kind, 't': title, 'y': year or 0},
                        'DefaultVideo.png')
            shown += 1
    finally:
        progress.close()
    if not shown:
        notify('Nič nové sa nenašlo')
    xbmcplugin.setContent(HANDLE, 'movies' if kind == 'movie' else 'tvshows')
    end_dir()


def recent_group(kind, title, year):
    files = recent_groups(kind).get((title, 0 if kind == 'tv' else year), [])
    add_files(sort_versions(files))
    xbmcplugin.setContent(HANDLE, 'videos')
    end_dir()


def recent_all():
    add_files(prepare(recent_files()))
    xbmcplugin.setContent(HANDLE, 'videos')
    end_dir()


def recent_refresh():
    save_json('recent_cache.json', {})
    xbmc.executebuiltin('Container.Refresh')


def ws_series_files(q):
    variants = search_variants(q)
    seen, out = set(), []
    for query in query_variants(q):
        for f in prepare(series_files(query)):
            if f['ident'] in seen or not matches_title(parser.title_part(f.get('name', '')), variants):
                continue
            seen.add(f['ident'])
            out.append(f)
    return out


def ws_series(q):
    eps = {}
    for f in ws_series_files(q):
        ep = f['meta']['episode']
        if ep:
            eps.setdefault(ep, []).append(f)
    return eps


def series(q):
    eps = ws_series(q)
    seasons = sorted(set(s for s, _ in eps))
    if not seasons:
        # bez čísel dielov – ukážeme aspoň všetky súbory relácie podľa názvu
        files = sorted(ws_series_files(q), key=lambda f: parser.normalize(f.get('name', '')))
        if not files:
            notify('Na Webshare som „%s“ nenašiel' % q)
        add_files(files)
        xbmcplugin.setContent(HANDLE, 'videos')
        xbmcplugin.setPluginCategory(HANDLE, q)
        end_dir()
        return
    if len(seasons) == 1:
        ws_season(q, seasons[0], eps)
        return
    for s in seasons:
        count = len([1 for (ss, _) in eps if ss == s])
        add_dir('%d. séria  [COLOR grey](%d %s)[/COLOR]' % (s, count, plural(count, 'diel', 'diely', 'dielov')),
                {'action': 'ws_season', 'q': q, 's': s}, 'DefaultTVShows.png')
    xbmcplugin.setPluginCategory(HANDLE, q)
    end_dir()


def ws_season(q, n, eps=None):
    eps = eps if eps is not None else ws_series(q)
    for (s, e) in sorted(k for k in eps if k[0] == n):
        versions = eps[(s, e)]
        best = max(v['meta']['quality'] for v in versions)
        langs = sorted(set(l for v in versions for l in v['meta']['langs']))
        label = 'S%02dE%02d  [COLOR gold]%s[/COLOR]%s  [COLOR grey](%d %s)[/COLOR]' % (
            s, e, parser.quality_label(best),
            ('  [COLOR lightskyblue]%s[/COLOR]' % ' '.join(langs)) if langs else '',
            len(versions), plural(len(versions), 'verzia', 'verzie', 'verzií'))
        add_dir(label, {'action': 'ws_episode', 'q': q, 's': s, 'e': e}, 'DefaultTVShows.png')
    xbmcplugin.setContent(HANDLE, 'episodes')
    xbmcplugin.setPluginCategory(HANDLE, '%s – %d. séria' % (q, n))
    end_dir()


def ws_episode(q, s, e):
    add_files(sort_versions(ws_series(q).get((s, e), [])))
    xbmcplugin.setContent(HANDLE, 'videos')
    end_dir()


# ===================================================================== história
HISTORY_LABELS = {'movie': 'Súbory', 'series': 'Súbory–seriál', 'tmdb_movie': 'Film', 'tmdb_tv': 'Seriál'}


def history_target(q, mode, extra=None):
    if mode == 'chan':
        e = extra or {}
        return url(action='chan_search', q=q, nw=e.get('nw', ''), n=e.get('n', ''))
    if mode == 'prov':
        e = extra or {}
        return url(action='prov_search', q=q, kind=e.get('kind', 'tv'), pv=e.get('pv', ''), n=e.get('n', ''))
    if mode == 'series':
        return url(action='series', q=q)
    if mode == 'tmdb_movie':
        return url(action='tlist', kind='movie', src='search', q=q)
    if mode == 'tmdb_tv':
        return url(action='tlist', kind='tv', src='search', q=q)
    return url(action='results', q=q)


def add_history(q, mode, extra=None):
    entry = dict(extra or {}, q=q, mode=mode)
    items = [h for h in load_json('history.json', []) if h != entry]
    items.insert(0, entry)
    save_json('history.json', items[:HISTORY_MAX])


def show_history():
    items = load_json('history.json', [])
    if items:
        add_action('[COLOR red]Vymazať celú históriu[/COLOR]', {'action': 'history_clear'},
                   'DefaultIconError.png')
    for idx, h in enumerate(items):
        kind_label = HISTORY_LABELS.get(h['mode'], '?')
        if h['mode'] == 'chan':
            kind_label = '%s' % h.get('n', '')
        if h['mode'] == 'prov':
            kind_label = '%s – %s' % (h.get('n', ''), 'seriál' if h.get('kind') == 'tv' else 'film')
        li = xbmcgui.ListItem(label='[COLOR grey][%s][/COLOR] %s' % (kind_label, h['q']))
        li.setArt({'icon': 'DefaultAddonsSearch.png', 'thumb': 'DefaultAddonsSearch.png', 'fanart': FANART})
        li.addContextMenuItems([('Odstrániť z histórie',
                                 'RunPlugin(%s)' % url(action='history_del', idx=idx))])
        xbmcplugin.addDirectoryItem(HANDLE, history_target(h['q'], h['mode'], h), li, isFolder=True)
    end_dir()


def history_del(idx):
    items = load_json('history.json', [])
    if 0 <= idx < len(items):
        items.pop(idx)
        save_json('history.json', items)
    xbmc.executebuiltin('Container.Refresh')


def history_clear():
    if xbmcgui.Dialog().yesno(NAME, 'Naozaj vymazať celú históriu hľadania?'):
        save_json('history.json', [])
        xbmc.executebuiltin('Container.Refresh')


# ===================================================================== pokračovať v pozeraní
def next_ep(tid, s, e):
    t = get_tmdb()
    if not t:
        return None
    today = datetime.date.today().isoformat()
    try:
        for ep in t.get('tv/%s/season/%s' % (tid, s), ttl=12 * 3600).get('episodes', []):
            if ep.get('episode_number') == e + 1:
                return (s, e + 1, ep) if (ep.get('air_date') or '9999') <= today else None
        show = t.get('tv/%s' % tid, ttl=86400)
        if any(x.get('season_number') == s + 1 for x in show.get('seasons', [])):
            for ep in t.get('tv/%s/season/%s' % (tid, s + 1), ttl=12 * 3600).get('episodes', []):
                if ep.get('episode_number') == 1 and (ep.get('air_date') or '9999') <= today:
                    return s + 1, 1, ep
    except TMDBError:
        pass
    return None


def continue_menu(pid=None):
    data = WATCH.all()
    entries = sorted(data.items(), key=lambda kv: kv[1].get('time', 0), reverse=True)
    if pid:
        allowed = prov_watching(pid)
        entries = [(k, e) for k, e in entries if (e.get('k'), str(e.get('id'))) in allowed]
    shows_done = set()
    shown = 0
    for key, e in entries:
        if shown >= 40:
            break
        state, pct = WATCH.state(e)
        ctx = [('Odstrániť z rozpozeraných', 'RunPlugin(%s)' % url(action='watch_remove', key=key))]
        art = {'poster': e.get('poster') or '', 'thumb': e.get('poster') or 'DefaultVideo.png',
               'fanart': e.get('fanart') or FANART}
        if e.get('k') == 'tv' and e.get('id'):
            if e['id'] in shows_done:
                continue
            shows_done.add(e['id'])
        base = dict((k, e.get(k) or '') for k in ('k', 'id', 't', 'o', 's', 'e', 'en', 'y', 'rt', 'poster'))
        if state == 'progress':
            name = e.get('t') or e.get('title') or '?'
            if e.get('k') == 'tv':
                name += '  S%02dE%02d' % (int(e['s']), int(e['e']))
            left = int(((e.get('total') or 0) - (e.get('pos') or 0)) / 60)
            label = '[COLOR yellow]▶[/COLOR] %s  [COLOR grey]%d %% · zostáva %d min[/COLOR]' % (name, pct, left)
            add_playable(label, dict(base, action='play', ident=e.get('ident', ''), fn=e.get('title', '')),
                         art, {'title': name, 'mediatype': 'video'}, ctx)
            shown += 1
        elif state == 'watched' and e.get('k') == 'tv' and e.get('id'):
            nxt = next_ep(e['id'], int(e['s']), int(e['e']))
            if not nxt:
                continue
            ns, ne, ep = nxt
            label = '[COLOR lightskyblue]»[/COLOR] %s  –  ďalej S%02dE%02d %s' % (e.get('t', ''), ns, ne, ep.get('name') or '')
            params = {'action': 'episode_play', 'id': e['id'], 's': ns, 'e': ne, 't': e.get('t', ''),
                      'o': e.get('o', ''), 'en': ep.get('name') or '', 'rt': ep.get('runtime') or 0}
            still = tmdb_api.image(ep.get('still_path'), 'w300')
            add_playable(label, params, dict(art, thumb=still or art['thumb']),
                         {'title': ep.get('name') or '', 'plot': ep.get('overview') or '',
                          'tvshowtitle': e.get('t', ''), 'season': ns, 'episode': ne, 'mediatype': 'episode'}, ctx)
            shown += 1
    if not shown:
        notify('Zatiaľ nemáš nič rozpozerané')
    xbmcplugin.setContent(HANDLE, 'videos')
    end_dir()


def mark(key, watched):
    if watched:
        WATCH.update(key, watched=True, pos=0)
    else:
        WATCH.remove(key)
    xbmc.executebuiltin('Container.Refresh')


def watch_remove(key):
    WATCH.remove(key)
    xbmc.executebuiltin('Container.Refresh')


# ===================================================================== časovač vypnutia
SLEEP_ALARM = 'domacacinema_sleep'


def sleep_timer():
    options = [30, 60, 90, 120]
    labels = ['Vypnúť o %d minút' % m for m in options] + ['Zrušiť časovač']
    choice = xbmcgui.Dialog().select('Časovač vypnutia', labels)
    if choice < 0:
        return
    xbmc.executebuiltin('CancelAlarm(%s,true)' % SLEEP_ALARM)
    win = xbmcgui.Window(10000)
    if choice == len(options):
        win.clearProperty('domacacinema.sleep')
        notify('Časovač zrušený')
    else:
        minutes = options[choice]
        xbmc.executebuiltin('AlarmClock(%s,PlayerControl(Stop),%d,silent)' % (SLEEP_ALARM, minutes))
        end = datetime.datetime.now() + datetime.timedelta(minutes=minutes)
        win.setProperty('domacacinema.sleep', end.strftime('%H:%M'))
        notify('Prehrávanie sa zastaví o %d minút (%s)' % (minutes, end.strftime('%H:%M')))
    xbmc.executebuiltin('Container.Refresh')


# ===================================================================== prehrávanie: klávesy, cache, rýchlosť
KEYMAP_FILE = 'special://userdata/keymaps/wscinema.xml'
KEYMAP = '''<?xml version="1.0" encoding="UTF-8"?>
<!-- Domáca Cinema: tlačidlo Späť počas videa video zastaví (vypneš v nastaveniach addonu) -->
<keymap>
  <FullscreenVideo>
    <keyboard>
      <backspace>Stop</backspace>
      <escape>Stop</escape>
      <browser_back>Stop</browser_back>
    </keyboard>
    <remote>
      <back>Stop</back>
    </remote>
  </FullscreenVideo>
</keymap>
'''


def ensure_keymap():
    want = setting('back_stops') != 'false'
    path = xbmcvfs.translatePath(KEYMAP_FILE)
    exists = xbmcvfs.exists(path)
    try:
        if want and not exists:
            folder = os.path.dirname(path)
            if not xbmcvfs.exists(folder + os.sep):
                xbmcvfs.mkdirs(folder)
            with open(path, 'w', encoding='utf-8') as fh:
                fh.write(KEYMAP)
            xbmc.executebuiltin('Action(reloadkeymaps)')
            log('Nainštalované klávesy: Späť zastaví video')
        elif not want and exists:
            xbmcvfs.delete(path)
            xbmc.executebuiltin('Action(reloadkeymaps)')
    except (IOError, OSError) as exc:
        log('Klávesy sa nepodarilo nastaviť: %s' % exc)


SKINS = [('Arctic Fuse 3', 'skin.arctic.fuse.3'), ('Estuary (pôvodný vzhľad Kodi)', 'skin.estuary')]


def jsonrpc(method, **params):
    try:
        return json.loads(xbmc.executeJSONRPC(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method,
                                                           'params': params})))
    except ValueError:
        return {}


def skin_menu():
    current = xbmc.getSkinDir()
    names = []
    for n, sid in SKINS:
        if sid == current:
            n += '  [COLOR lime](zapnutý)[/COLOR]'
        elif not xbmc.getCondVisibility('System.HasAddon(%s)' % sid):
            n += '  [COLOR grey](stiahne sa a zapne)[/COLOR]'
        names.append(n)
    i = xbmcgui.Dialog().select('Vzhľad Kodi', names)
    if i < 0 or SKINS[i][1] == current:
        return
    skin_switch(SKINS[i][1])


def skin_switch(target):
    """Prepne skin. Ak chýba, najprv ho stiahne z repozitára (aj so závislosťami).
    Otázky Kodi (Inštalovať? / Prepnúť? / Ponechať zmenu?) potvrdí sama – na pomalej TV
    ovládač počas načítania skinu nereaguje a Kodi by sa po odpočte vrátilo späť."""
    import threading
    if target != 'skin.estuary' and kodi_major() < 21:
        xbmcgui.Dialog().ok(NAME, 'Arctic Fuse 3 potrebuje Kodi 21 alebo novšie.\n'
                                  'Toto zariadenie má Kodi %d – najprv aktualizuj Kodi.' % kodi_major())
        return
    stop = threading.Event()
    clicks = []

    def confirm_all():
        while not stop.is_set():
            if xbmc.getCondVisibility('Window.IsActive(yesnodialog)'):
                xbmc.sleep(400)
                xbmc.executebuiltin('SendClick(yesnodialog,11)')
                clicks.append(time.time())
                log('Skin %s: otázka potvrdená automaticky' % target)
                xbmc.sleep(1500)
            xbmc.sleep(250)

    watcher = threading.Thread(target=confirm_all)
    watcher.start()
    try:
        if not xbmc.getCondVisibility('System.HasAddon(%s)' % target):
            if not skin_install(target):
                return
        jsonrpc('Addons.SetAddonEnabled', addonid=target, enabled=True)
        if xbmc.getSkinDir() != target:
            log('Prepínam skin na %s' % target)
            jsonrpc('Settings.SetSettingValue', setting='lookandfeel.skin', value=target)
        # počkáme, kým skin naozaj ostane zapnutý (otázka „Ponechať?“ príde až po načítaní)
        end = time.time() + 90
        since = None
        while time.time() < end:
            if xbmc.getSkinDir() == target:
                since = since or time.time()
                if time.time() - since > 20:
                    break
            else:
                since = None
            xbmc.sleep(500)
    finally:
        stop.set()
        watcher.join(5)


def skin_install(target):
    """Stiahne skin z repozitára Domáca Cinema. Vráti True, keď je nainštalovaný."""
    progress = xbmcgui.DialogProgressBG()
    progress.create(NAME, 'Obnovujem repozitár…')
    try:
        xbmc.executebuiltin('UpdateAddonRepos')
        xbmc.sleep(8000)
        log('Inštalujem %s' % target)
        xbmc.executebuiltin('InstallAddon(%s)' % target)
        limit = 8 * 60
        start = time.time()
        while time.time() - start < limit:
            if xbmc.getCondVisibility('System.HasAddon(%s)' % target):
                progress.update(100, NAME, 'Arctic Fuse 3 nainštalovaný, zapínam…')
                xbmc.sleep(1500)
                return True
            spent = int(time.time() - start)
            progress.update(min(95, int(100 * spent / 300.0)), NAME,
                            'Sťahujem Arctic Fuse 3 a jeho doplnky… %d s' % spent)
            xbmc.sleep(1000)
    finally:
        progress.close()
    xbmcgui.Dialog().ok(NAME, 'Arctic Fuse 3 sa nepodarilo nainštalovať.\n'
                              'Najčastejšie chýba voľné miesto v zariadení – vymaž vyrovnávaciu pamäť Kodi '
                              '(Nastavenia zariadenia → Aplikácie → Kodi → Úložisko) a skús znova.\n'
                              'Skontroluj aj, či máš repozitár Domáca Cinema vo verzii 1.2.0.')
    return False


def kodi_major():
    try:
        return int(xbmc.getInfoLabel('System.BuildVersion').split('.')[0])
    except ValueError:
        return 19


def cache_optimize():
    android = xbmc.getCondVisibility('System.Platform.Android')
    mem_mb = 150 if android else 512
    path = xbmcvfs.translatePath('special://userdata/advancedsettings.xml')
    import xml.etree.ElementTree as ET
    root = None
    if xbmcvfs.exists(path):
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError:
            root = None
    if root is None:
        root = ET.Element('advancedsettings', {'version': '1.0'})
    cache = root.find('cache')
    if cache is None:
        cache = ET.SubElement(root, 'cache')
    for tag, value in (('buffermode', '1'), ('memorysize', str(mem_mb * 1024 * 1024)), ('readfactor', '20')):
        el = cache.find(tag)
        if el is None:
            el = ET.SubElement(cache, tag)
        el.text = value
    ET.ElementTree(root).write(path, encoding='utf-8', xml_declaration=True)
    if kodi_major() >= 21:
        for sid, value in (('filecache.buffermode', 1), ('filecache.memorysize', mem_mb),
                           ('filecache.readfactor', 2000)):
            xbmc.executeJSONRPC(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'Settings.SetSettingValue',
                                            'params': {'setting': sid, 'value': value}}))
    log('Cache nastavená: %d MB, readfactor 20' % mem_mb)
    xbmcgui.Dialog().ok(NAME, 'Vyrovnávacia pamäť nastavená: %d MB, rýchle načítanie dopredu.\n'
                              'Aby sa zmena prejavila, [B]reštartuj Kodi[/B].' % mem_mb)


def speed_test():
    """Zmeria reálnu rýchlosť sťahovania z Webshare (jedno spojenie, ako pri prehrávaní)."""
    client = get_client()
    if not client.has_credentials():
        notify('Najprv zadaj meno a heslo k Webshare', True)
        return
    _, files = client.search('1080p', sort='largest', limit=20)
    big = [f for f in files if int(f.get('size') or 0) > 2 * 1024 ** 3 and f.get('password') != '1']
    if not big:
        notify('Nenašiel som testovací súbor', True)
        return
    link = client.file_link(big[0]['ident'])
    progress = xbmcgui.DialogProgress()
    progress.create('Test rýchlosti', 'Meriam rýchlosť z Webshare…')
    done, started = 0, time.time()
    try:
        req = urllib.request.Request(link, headers={'User-Agent': 'Mozilla/5.0 (Kodi; Domaca Cinema)'})
        with urllib.request.urlopen(req, timeout=20) as resp:
            while time.time() - started < 12 and done < 400 * 1024 * 1024:
                chunk = resp.read(256 * 1024)
                if not chunk or progress.iscanceled():
                    break
                done += len(chunk)
                el = max(0.1, time.time() - started)
                progress.update(int(100 * el / 12), 'Meriam… %.0f Mbit/s' % (done * 8 / el / 1e6))
    finally:
        progress.close()
    mbps = done * 8 / max(0.1, time.time() - started) / 1e6
    ADDON.setSetting('speed_mbps', '%.0f' % mbps)
    usable = mbps * 0.75
    if usable >= 80:
        verdict = 'Zvládneš aj 4K a najväčšie súbory.'
    elif usable >= 30:
        verdict = 'Zvládneš 1080p aj väčšinu 4K verzií.'
    elif usable >= 12:
        verdict = 'Zvládneš 1080p, pri 4K vyberiem menšie verzie.'
    else:
        verdict = 'Pomalšie pripojenie – budem uprednostňovať menšie verzie (720p / menšie 1080p).'
    xbmcgui.Dialog().ok('Test rýchlosti',
                        'Rýchlosť z Webshare: [B]%.0f Mbit/s[/B]\n%s\n'
                        'Limit pre výber verzií: ≈ %.0f Mbit/s (verzie nad limitom budú červené a dole).'
                        % (mbps, verdict, usable))


# ===================================================================== sťahovanie
def safe_name(text):
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '', text or '').strip().rstrip('.')
    return re.sub(r'\s+', ' ', text)[:120] or 'bez nazvu'


def download_root():
    path = setting('download_dir').strip()
    if path:
        return xbmcvfs.translatePath(path)
    if xbmc.getCondVisibility('System.Platform.Android'):
        return '/storage/emulated/0/Movies/Kodi'
    return os.path.join(os.path.expanduser('~'), 'Videos', 'Kodi')


def download_target(p, filename):
    ext = os.path.splitext(filename)[1].lower() or '.mkv'
    root = download_root()
    k = p.get('k', 'raw')
    if k == 'tv':
        show_dir = safe_name(p.get('t'))
        s, e = int(p.get('s', 0)), int(p.get('e', 0))
        name = '%s S%02dE%02d' % (show_dir, s, e)
        if p.get('en'):
            name += ' - ' + safe_name(p['en'])
        return os.path.join(root, 'Seriály', show_dir, 'Séria %02d' % s, safe_name(name) + ext)
    if k == 'movie':
        name = safe_name(p.get('t')) + (' (%s)' % p['y'] if p.get('y') and p['y'] != '0' else '')
        return os.path.join(root, 'Filmy', name, name + ext)
    return os.path.join(root, 'Ostatné', safe_name(filename))


def write_file(path, link, title):
    folder = os.path.dirname(path)
    if not xbmcvfs.exists(folder + os.sep):
        xbmcvfs.mkdirs(folder)
    tmp = path + '.part'
    req = urllib.request.Request(link, headers={'User-Agent': 'Mozilla/5.0 (Kodi; Domaca Cinema)'})
    monitor = xbmc.Monitor()
    bar = xbmcgui.DialogProgressBG()
    bar.create('Sťahujem', title)
    done, started, last = 0, time.time(), 0
    ok = False
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            total = int(resp.headers.get('Content-Length') or 0)
            out = xbmcvfs.File(tmp, 'wb')
            try:
                while True:
                    if monitor.abortRequested():
                        raise IOError('Kodi sa vypína')
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(bytearray(chunk))
                    done += len(chunk)
                    now = time.time()
                    if now - last > 1:
                        last = now
                        speed = done / max(1, now - started) / 1048576.0
                        pct = int(100 * done / total) if total else 0
                        bar.update(pct, 'Sťahujem %d %%' % pct,
                                   '%s · %s / %s · %.1f MB/s' % (title, parser.human_size(done),
                                                                 parser.human_size(total), speed))
            finally:
                out.close()
        if xbmcvfs.exists(path):
            xbmcvfs.delete(path)
        ok = xbmcvfs.rename(tmp, path) or xbmcvfs.copy(tmp, path)
        if ok and xbmcvfs.exists(tmp):
            xbmcvfs.delete(tmp)
    finally:
        bar.close()
        if not ok and xbmcvfs.exists(tmp):
            xbmcvfs.delete(tmp)
    return ok


def download(p):
    ident = p['ident']
    filename = p.get('fn') or ident
    target = download_target(p, filename)
    if xbmcvfs.exists(target):
        if not xbmcgui.Dialog().yesno(NAME, 'Súbor už existuje:\n%s\n\nStiahnuť znova?' % target):
            return
    client = get_client()
    if not client.has_credentials():
        notify('Na sťahovanie zadaj meno a heslo k Webshare', True)
        return
    link = client.file_link(ident, download=True)
    title = os.path.basename(target)
    notify('Sťahovanie začalo: %s' % title)
    log('Sťahujem %s -> %s' % (filename, target))
    if write_file(target, link, title):
        notify('Stiahnuté: %s' % title)
        log('Hotovo: %s' % target)
    else:
        notify('Sťahovanie zlyhalo: %s' % title, True)


def download_best(p):
    if p.get('k') == 'tv':
        versions = episode_versions(p.get('t', ''), p.get('o', ''), int(p['s']), int(p['e']), p.get('id'))
    else:
        versions = movie_versions(p.get('t', ''), p.get('o', ''), int(p.get('y') or 0), p.get('id'))
    if not versions:
        notify('Na Webshare som to nenašiel', True)
        return
    best = versions[0]
    download(dict(p, ident=best['ident'], fn=best.get('name', '')))


# ===================================================================== účet, nastavenia
def account():
    client = get_client()
    if not client.has_credentials():
        notify('Najprv zadaj meno a heslo v nastaveniach', True)
        ADDON.openSettings()
        return
    data = client.user_data()
    vip = data.get('vip') == '1'
    cache = load_json('vip_cache.json', {})
    cache['status'] = vip_from_data(data, setting('username').strip())
    save_json('vip_cache.json', cache)
    lines = [
        'Používateľ: [B]%s[/B]' % (data.get('username') or client.username),
        'VIP: %s' % ('[COLOR lime]áno[/COLOR]' if vip else '[COLOR red]nie[/COLOR] (prehrávanie bude pomalé)'),
    ]
    if data.get('vip_days'):
        lines.append('Zostáva dní VIP: %s' % data['vip_days'])
    if data.get('vip_until'):
        lines.append('VIP do: %s' % data['vip_until'])
    xbmcgui.Dialog().ok('Môj účet Webshare', '\n'.join(lines))


def clear_cache():
    removed = 0
    t = get_tmdb()
    if t:
        removed = t.clear_cache()
    for name in ('series_cache.json', 'az_pages.json', 'recent_cache.json', 'versions_cache.json', 'vip_cache.json',
                 'avail_cache.json'):
        try:
            os.remove(profile_file(name))
        except OSError:
            pass
    notify('Cache vymazaná (%d položiek)' % removed)


# ===================================================================== router
ACTIONS_ONLY = ('mylist_add', 'mylist_del', 'follow', 'unfollow', 'search_person', 'search_saga', 'surprise', 'filter', 'trailer', 'sleep_timer', 'cz_add', 'cz_del', 'noop', 'mark', 'watch_remove', 'speed_test', 'cache_optimize', 'download', 'download_best', 'recent_refresh', 'search', 'account', 'settings', 'history_del', 'history_clear', 'clear_cache')


def router():
    a = PARAMS.get('action', '')
    p = PARAMS
    if not a:
        ensure_keymap()
    try:
        if a == 'movies':
            movies_menu()
        elif a == 'tvshows':
            tvshows_menu()
        elif a == 'providers':
            providers_menu(p.get('rg', 'CZ'))
        elif a == 'provider':
            provider_menu(p.get('pv', ''), p.get('n', ''))
        elif a == 'provider_kids':
            provider_kids_menu(p.get('pv', ''), p.get('n', ''))
        elif a == 'czsk':
            czsk_menu()
        elif a == 'czsk_decades':
            czsk_decades()
        elif a == 'provider_kind':
            provider_kind_menu(p.get('pv', ''), p.get('n', ''), p.get('kind', 'tv'))
        elif a == 'cz_shows':
            cz_shows()
        elif a == 'cz_add':
            cz_add()
        elif a == 'cz_del':
            cz_del(p.get('n', ''))
        elif a == 'channels':
            channels_menu()
        elif a == 'channel':
            channel_menu(p.get('nw', ''), p.get('n', ''))
        elif a == 'chan_all':
            chan_all(p.get('nw', ''))
        elif a == 'chan_search':
            chan_search(p.get('q', ''), p.get('nw', ''), p.get('n', ''))
        elif a == 'chan_check':
            chan_check(p.get('nw', ''))
        elif a == 'prov_search':
            prov_search(p.get('q', ''), p.get('kind', 'tv'), p.get('pv', ''), p.get('n', ''))
        elif a == 'prov_all':
            provider_all(p.get('kind', 'tv'), p.get('pv', ''))
            brand_view()
        elif a == 'ws_menu':
            ws_menu()
        elif a == 'tlist':
            tlist(p['kind'], p['src'], int(p.get('page', 1)))
            brand_view()
        elif a == 'genres':
            genres_menu(p['kind'])
        elif a == 'years':
            years_menu()
        elif a == 'az_menu':
            az_menu(p['kind'])
        elif a == 'az':
            az_list(p['kind'], p['l'], int(p.get('page', 0)))
        elif a == 'movie':
            movie(p['id'], p.get('t', ''), p.get('o', ''), int(p.get('y') or 0))
        elif a == 'movie_play':
            movie_play(p.get('t', ''), p.get('o', ''), int(p.get('y') or 0), p.get('id'))
        elif a == 'show_ws':
            show_available(p['id'], p.get('t', ''), p.get('o', ''))
        elif a == 'noop':
            pass
        elif a == 'show':
            show(p['id'], p.get('t', ''), p.get('o', ''))
        elif a == 'season':
            season(p['id'], int(p['s']), p.get('t', ''), p.get('o', ''))
        elif a == 'episode':
            episode(p.get('t', ''), p.get('o', ''), int(p['s']), int(p['e']), p.get('id'))
        elif a == 'episode_play':
            episode_play(p.get('t', ''), p.get('o', ''), int(p['s']), int(p['e']), p.get('id'))
        elif a == 'search':
            search(p.get('mode', 'movie'))
        elif a == 'results':
            results(p.get('q', ''), int(p.get('page', 0)))
        elif a == 'group':
            group(p.get('q', ''), p.get('id', 'other'))
        elif a == 'recent_menu':
            recent_menu()
        elif a == 'recent':
            recent(p.get('kind', 'movie'))
        elif a == 'recent_group':
            recent_group(p.get('kind', 'movie'), p.get('t', ''), int(p.get('y') or 0))
        elif a == 'recent_all':
            recent_all()
        elif a == 'recent_refresh':
            recent_refresh()
        elif a == 'series':
            series(p.get('q', ''))
        elif a == 'ws_season':
            ws_season(p.get('q', ''), int(p['s']))
        elif a == 'ws_episode':
            ws_episode(p.get('q', ''), int(p['s']), int(p['e']))
        elif a == 'play':
            resolve(p['ident'])
        elif a == 'history':
            show_history()
        elif a == 'history_del':
            history_del(int(p.get('idx', -1)))
        elif a == 'history_clear':
            history_clear()
        elif a == 'account':
            account()
        elif a == 'settings':
            ADDON.openSettings()
        elif a == 'download':
            download(p)
        elif a == 'download_best':
            download_best(p)
        elif a == 'prov_top10':
            prov_top10(p.get('pv', ''))
            brand_view()
        elif a == 'prov_continue':
            continue_menu(p.get('pv', ''))
        elif a == 'skin_menu':
            skin_menu()
        elif a == 'continue':
            continue_menu()
        elif a == 'mark':
            mark(p.get('key', ''), p.get('w') == '1')
        elif a == 'watch_remove':
            watch_remove(p.get('key', ''))
        elif a == 'mylist':
            mylist()
        elif a == 'mylist_add':
            mylist_add(p.get('kind', 'movie'), p.get('id'))
        elif a == 'mylist_del':
            mylist_del(p.get('kind', 'movie'), p.get('id'))
        elif a == 'follow':
            follow(p.get('id'))
        elif a == 'unfollow':
            unfollow(p.get('id'))
        elif a == 'followed':
            followed()
        elif a == 'similar':
            similar(p.get('kind', 'movie'), p.get('id'))
        elif a == 'recommended':
            recommended(p.get('kind', 'movie'))
        elif a == 'credits':
            credits(p.get('kind', 'movie'), p.get('id'))
        elif a == 'person':
            person(p.get('pid'), p.get('n', ''))
        elif a == 'search_person':
            search_person()
        elif a == 'saga':
            saga(p.get('cid'))
        elif a == 'saga_of':
            saga_of(p.get('id'))
        elif a == 'search_saga':
            search_saga()
        elif a == 'surprise':
            surprise()
        elif a == 'filter':
            filter_wizard(p.get('kind', 'movie'))
        elif a == 'trailer':
            trailer(p.get('kind', 'movie'), p.get('id'))
        elif a == 'sleep_timer':
            sleep_timer()
        elif a == 'speed_test':
            speed_test()
        elif a == 'cache_optimize':
            cache_optimize()
        elif a == 'clear_cache':
            clear_cache()
        else:
            root()
    except WebshareError as exc:
        log('Webshare chyba %s: %s' % (exc.code, exc))
        notify('Webshare: %s' % exc, True)
        fail(a)
    except TMDBError as exc:
        log('TMDB chyba: %s' % exc)
        notify(str(exc), True)
        fail(a)
    except (URLError, OSError) as exc:
        log('Chyba pripojenia: %s' % exc)
        notify('Chyba pripojenia', True)
        fail(a)
    except Exception as exc:  # aby addon nespadol celý – chyba ide do logu aj na obrazovku
        import traceback
        log('Neočakávaná chyba v akcii %s: %s\n%s' % (a or 'menu', exc, traceback.format_exc()))
        notify('Chyba: %s: %s' % (type(exc).__name__, str(exc)[:80]), True)
        fail(a)


def fail(action):
    if HANDLE < 0 or action in ACTIONS_ONLY:
        return
    if action in ('play', 'movie_play', 'episode_play'):
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
    else:
        end_dir(False)


if __name__ == '__main__':
    router()
