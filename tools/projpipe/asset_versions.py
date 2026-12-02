#!/usr/bin/env python3
"""Stamp the project pages' own scripts and stylesheets with a content version: `proj.js?v=<sha256[:8]>`.

GitHub Pages serves every file with a 10-minute cache and no validator tied to the page, so a visitor can get a new
index.html with an old proj.js (or the reverse) right after a push. The same `?v=sha256[:8]` rule the kit already uses
for its data files (CONTRACTS.md) makes each page ask for exactly the script/stylesheet it was published with.

Versioned: /assets/proj/*.css|js and each page's own static/*.css|js, wherever a project page references them.
  python3 tools/projpipe/asset_versions.py           # rewrite stale or missing stamps (idempotent)
  python3 tools/projpipe/asset_versions.py --check   # exit 1 if any stamp is missing or stale
"""
import argparse
import hashlib
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PAGES = ('adasto', 'baton', 'cantraj', 'drivedna', 'drivemotion', 'openlka', 'tridrive', 'vtt', 'vlalert')
REF = re.compile(r'(?P<attr>\b(?:src|href))="(?P<url>[^"?#]+\.(?:js|css))(?:\?v=[0-9a-f]{8})?"')


def versioned_file(page, url):
    """the local file behind a reference, if it is one we stamp"""
    if url.startswith(('http:', 'https:', '//', 'data:')):
        return None
    if url.startswith('/'):
        rel = url.lstrip('/')
        ok = rel.startswith('assets/proj/') and rel.count('/') == 2
    else:
        rel = os.path.normpath(os.path.join(page, url)).replace(os.sep, '/')
        ok = rel.startswith(f'{page}/static/') and rel.count('/') == 2
    path = os.path.join(ROOT, rel)
    return path if ok and os.path.isfile(path) else None


def sha8(path, cache={}):
    if path not in cache:
        with open(path, 'rb') as f:
            cache[path] = hashlib.sha256(f.read()).hexdigest()[:8]
    return cache[path]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--check', action='store_true')
    a = ap.parse_args()
    stale = 0
    for page in PAGES:
        html = os.path.join(ROOT, page, 'index.html')
        if not os.path.isfile(html):
            continue
        src = open(html, encoding='utf8').read()
        changes = []

        def sub(m):
            f = versioned_file(page, m.group('url'))
            if not f:
                return m.group(0)
            new = f'{m.group("attr")}="{m.group("url")}?v={sha8(f)}"'
            if new != m.group(0):
                changes.append(m.group('url'))
            return new
        out = REF.sub(sub, src)
        if changes:
            stale += len(changes)
            print(f"{page}: {'stale' if a.check else 'stamped'} {', '.join(sorted(set(changes)))}")
            if not a.check:
                with open(html, 'w', encoding='utf8') as fh:
                    fh.write(out)
    if a.check and stale:
        print(f'{stale} reference(s) need a new stamp: run python3 tools/projpipe/asset_versions.py')
        return 1
    if not stale:
        print('all asset stamps current')
    return 0


if __name__ == '__main__':
    sys.exit(main())
