#!/usr/bin/env python3
"""Zostaví Kodi repozitár: repo/addons.xml, addons.xml.md5 a repo/zips/<id>/<id>-<verzia>.zip."""
import hashlib, os, re, shutil, sys, zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
ADDONS = ['plugin.video.wscinema', 'repository.domacacinema']
OUT = os.path.join(ROOT, 'repo')


def version_of(addon_dir):
    xml = open(os.path.join(addon_dir, 'addon.xml'), encoding='utf-8').read()
    return re.search(r'<addon[^>]*\sversion="([^"]+)"', xml).group(1), xml


def zip_addon(addon_id, version):
    src = os.path.join(ROOT, addon_id)
    dest_dir = os.path.join(OUT, 'zips', addon_id)
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, '%s-%s.zip' % (addon_id, version))
    with zipfile.ZipFile(dest, 'w', zipfile.ZIP_DEFLATED) as z:
        for base, dirs, files in os.walk(src):
            dirs[:] = [d for d in dirs if d != '__pycache__']
            for f in files:
                if f.endswith('.pyc'):
                    continue
                full = os.path.join(base, f)
                z.write(full, os.path.join(addon_id, os.path.relpath(full, src)))
    for extra in ('icon.png', os.path.join('resources', 'icon_dc.png')):
        p = os.path.join(src, extra)
        if os.path.exists(p):
            shutil.copy(p, os.path.join(dest_dir, 'icon.png'))
            break
    return dest


def main():
    parts = []
    for addon_id in ADDONS:
        version, xml = version_of(os.path.join(ROOT, addon_id))
        print('%s %s -> %s' % (addon_id, version, zip_addon(addon_id, version)))
        parts.append(re.sub(r'^<\?xml[^>]*\?>\s*', '', xml.strip()))
    addons_xml = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<addons>\n%s\n</addons>\n' % '\n'.join(parts)
    with open(os.path.join(OUT, 'addons.xml'), 'w', encoding='utf-8') as fh:
        fh.write(addons_xml)
    with open(os.path.join(OUT, 'addons.xml.md5'), 'w') as fh:
        fh.write(hashlib.md5(addons_xml.encode('utf-8')).hexdigest())
    print('addons.xml + md5 hotové')
    # kópia ZIPu repozitára do koreňa – pre inštaláciu z webu (GitHub Pages, Kodi „Pridať zdroj“)
    rv, _ = version_of(os.path.join(ROOT, 'repository.domacacinema'))
    shutil.copy(os.path.join(OUT, 'zips', 'repository.domacacinema', 'repository.domacacinema-%s.zip' % rv), ROOT)


if __name__ == '__main__':
    main()
