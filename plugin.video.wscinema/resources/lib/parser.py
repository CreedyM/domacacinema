# -*- coding: utf-8 -*-
"""Rozpoznávanie kvality, jazyka a dielov seriálu z názvu súboru."""
import re
import unicodedata

_QUALITY = [
    (2160, re.compile(r' (2160p?|4k|uhd) ')),
    (1080, re.compile(r' (1080[pi]?|fullhd|fhd|bluray|bdrip|brrip) ')),
    (720, re.compile(r' (720p?|hd|hdrip|webrip|web dl|webdl|hdtv) ')),
    (480, re.compile(r' (480p?|576p?|sd|dvdrip|dvd|xvid|divx|tvrip|vhsrip) ')),
]
_CZ = re.compile(r' (cz|cze|ces|cesky|czech|cz dab(ing)?|cz dabing) ')
_SK = re.compile(r' (sk|slo|slk|slovensky|slovak|sk dab(ing)?) ')
_SUBS = re.compile(r' (tit|titulky|titl|subs?|subtitles|cz tit|sk tit) ')
_HDR = re.compile(r' (hdr|hdr10|dv|dolby vision|dovi) ')
_CAM = re.compile(r' (cam|camrip|hdcam|ts|hdts|telesync|tc|telecine|scr|screener|dvdscr) ')
_HC = re.compile(r' (hc|hardcoded|hardsub) ')
_TRAILER = re.compile(r' (trailer|teaser|sneak peek|upoutavka|ukazka|featurette|making of) ')
_DUB = re.compile(r' (dab|dabing|dabbing|dub|dubbed) ')
_HEVC = re.compile(r' (x265|h265|hevc) ')
_YEAR = re.compile(r'\b(19[2-9]\d|20[0-4]\d)\b')
_EPISODE = [
    re.compile(r'\bs(\d{1,2}) ?e(\d{1,3})\b'),
    re.compile(r'\b(\d{1,2})x(\d{2,3})\b'),
    re.compile(r'\b(\d{1,2}) ?seri[ae] (\d{1,3}) ?(dil|diel|cast)\b'),
    re.compile(r'\b(\d{1,2}) ?(?:rada|seria|serie) (?:dil|diel|cast|epizoda) ?(\d{1,3})\b'),
]
# diel bez série ('Lovec vrazd dil 5', 'Lovec vrazd 05. dil') -> 1. séria
_EPISODE_ONLY = [
    re.compile(r'\b(?:dil|diel|cast|epizoda|ep|e) ?(\d{1,3})\b'),
    re.compile(r'\b(\d{1,3}) ?(?:dil|diel|cast)\b'),
]
_EXT = re.compile(r'\.(mkv|avi|mp4|m4v|mov|wmv|ts|m2ts|mpg|mpeg|webm)$', re.I)


def strip_accents(text):
    return ''.join(c for c in unicodedata.normalize('NFKD', text)
                   if not unicodedata.combining(c))


def normalize(name):
    text = strip_accents(_EXT.sub('', name or '')).lower()
    text = text.replace("'", '').replace('\u2019', '')
    text = re.sub(r'[\._\-\[\]\(\)\{\}+,:;!?&/\\"|#*~]', ' ', text)
    return ' ' + re.sub(r'\s+', ' ', text).strip() + ' '


def analyze(name):
    norm = normalize(name)
    quality = 0
    for value, pattern in _QUALITY:
        if pattern.search(norm):
            quality = value
            break
    langs = []
    if _CZ.search(norm):
        langs.append('CZ')
    if _SK.search(norm):
        langs.append('SK')
    episode = None
    for pattern in _EPISODE:
        m = pattern.search(norm)
        if m:
            episode = (int(m.group(1)), int(m.group(2)))
            break
    if episode is None:
        for pattern in _EPISODE_ONLY:
            m = pattern.search(norm)
            if m and 0 < int(m.group(1)) < 500:
                episode = (1, int(m.group(1)))
                break
    year = _YEAR.search(norm)
    return {
        'quality': quality,
        'langs': langs,
        'subs': bool(_SUBS.search(norm)),
        'hdr': bool(_HDR.search(norm)),
        'hevc': bool(_HEVC.search(norm)),
        'cam': bool(_CAM.search(norm)),
        'hc': bool(_HC.search(norm)),
        'trailer': bool(_TRAILER.search(norm)),
        'dub': bool(_DUB.search(norm)),
        'episode': episode,
        'year': int(year.group(1)) if year else None,
    }


def quality_label(q):
    return {2160: '4K', 1080: '1080p', 720: '720p', 480: 'SD'}.get(q, '?')


def quality_rank(meta):
    """Poradie kvality: CAM úplne dole, HC tesne pod rovnakou kvalitou bez HC."""
    if meta.get('cam'):
        return 0
    q = meta['quality'] or 470
    return q - 1 if meta.get('hc') else q


def lang_label(meta):
    parts = list(meta['langs'])
    if parts and meta.get('dub'):
        parts[-1] += ' dabing'
    if meta['subs']:
        parts.append('tit')
    return ' '.join(parts)


def human_size(size):
    try:
        size = float(size)
    except (TypeError, ValueError):
        return ''
    for unit in ('B', 'KB', 'MB', 'GB'):
        if size < 1024 or unit == 'GB':
            return ('%.0f %s' if unit in ('B', 'KB') else '%.1f %s') % (size, unit)
        size /= 1024.0
    return ''


def short_name(name, length=45):
    name = re.sub(r'\.(mkv|avi|mp4|m4v|ts|wmv)$', '', name or '', flags=re.I)
    return name if len(name) <= length else name[:length - 1] + '…'


def build_label(name, meta, size, votes=0, copies=1):
    if meta.get('cam'):
        parts = ['[COLOR red][B]CAM[/B][/COLOR]']
    else:
        q = quality_label(meta['quality'])
        parts = ['[COLOR gold][B]%s[/B][/COLOR]' % q + (' HC' if meta.get('hc') else '')]
    if meta['hdr']:
        parts.append('[COLOR orange]HDR[/COLOR]')
    lang = lang_label(meta)
    if lang:
        parts.append('[COLOR lightskyblue]%s[/COLOR]' % lang)
    hs = human_size(size)
    if hs:
        parts.append(hs)
    if votes:
        parts.append('[COLOR lime]%+d[/COLOR]' % votes)
    if copies > 1:
        parts.append('%d× nahraté' % copies)
    return ' · '.join(parts) + '   [COLOR grey]%s[/COLOR]' % short_name(name)


_STOP = set('''2160p 1080p 1080i 720p 480p 576p 4k uhd fhd fullhd hd sd bluray bdrip brrip webrip web dl webdl
hdtv dvdrip dvd xvid divx x264 x265 h264 h265 hevc avc cz sk cze ces eng en dabing dab tit titulky
hdr hdr10 dv cam camrip ts telesync hdrip remux aac ac3 dts ddp5 dd5 multi amzn nf dsnp hmax atvp
complete proper repack extended uncut remastered rip novinka akcni komedie'''.split())
_EP_TOKEN = re.compile(r'^(s\d{1,2}e\d{1,3}|s\d{1,2}|\d{1,2}x\d{2,3})$')


def clean_title(name):
    """Zo súboru 'Street.Fighter.2026.1080p.WEB.mkv' spraví ('street fighter', 2026)."""
    words, year = [], None
    for tok in normalize(name).split():
        if _YEAR.fullmatch(tok):
            year = int(tok)
            break
        if tok in _STOP or _EP_TOKEN.match(tok):
            break
        words.append(tok)
    return ' '.join(words).strip(), year


def title_part(name):
    """Časť názvu súboru, kde býva názov titulu: pred SxxExx (diel) alebo pred rokom/kvalitou (film).
    'MobLand S01E01 Stick or Twist' -> ' mobland '  (slovo 'stick' z názvu dielu sa nepočíta)"""
    norm = normalize(name)
    for pattern in _EPISODE:
        m = pattern.search(norm)
        if m:
            return norm[:m.start()] + ' '
    words = []
    for tok in norm.split():
        if _YEAR.fullmatch(tok) or tok in _STOP:
            break
        words.append(tok)
    return ' ' + ' '.join(words) + ' ' if words else norm
