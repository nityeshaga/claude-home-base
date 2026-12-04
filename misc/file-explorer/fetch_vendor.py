#!/usr/bin/env python3
"""Download the third-party files the explorer used to pull from CDNs into ./vendor.

Run once, by hand, when a library version changes: `python3 fetch_vendor.py`.
server.py bundles what it finds in ./vendor at startup (see the STATIC ASSETS
section there) and serves it from this Mac, so a page load asks nobody else for
anything. The versions are the ones the CDN tags in HTML_TEMPLATE pinned.
"""
import re
import sys
import urllib.request
from pathlib import Path

VENDOR = Path(__file__).resolve().parent / 'vendor'
CDNJS = 'https://cdnjs.cloudflare.com/ajax/libs/'
CM = CDNJS + 'codemirror/5.65.18/'

# name on disk -> where it comes from
FILES = {
    'highlight.min.js': CDNJS + 'highlight.js/11.9.0/highlight.min.js',
    'atom-one-dark.min.css': CDNJS + 'highlight.js/11.9.0/styles/atom-one-dark.min.css',
    'marked.min.js': CDNJS + 'marked/12.0.1/marked.min.js',
    'turbo.min.js': 'https://cdn.jsdelivr.net/npm/@hotwired/turbo@8.0.23/dist/turbo.es2017-umd.min.js',
    'codemirror.min.css': CM + 'codemirror.min.css',
    'codemirror-dialog.min.css': CM + 'addon/dialog/dialog.min.css',
    'codemirror/codemirror.min.js': CM + 'codemirror.min.js',
    'codemirror/markdown.min.js': CM + 'mode/markdown/markdown.min.js',
    'codemirror/python.min.js': CM + 'mode/python/python.min.js',
    'codemirror/javascript.min.js': CM + 'mode/javascript/javascript.min.js',
    'codemirror/xml.min.js': CM + 'mode/xml/xml.min.js',
    'codemirror/css.min.js': CM + 'mode/css/css.min.js',
    'codemirror/htmlmixed.min.js': CM + 'mode/htmlmixed/htmlmixed.min.js',
    'codemirror/yaml.min.js': CM + 'mode/yaml/yaml.min.js',
    'codemirror/yaml-frontmatter.min.js': CM + 'mode/yaml-frontmatter/yaml-frontmatter.min.js',
    'codemirror/shell.min.js': CM + 'mode/shell/shell.min.js',
    'codemirror/continuelist.min.js': CM + 'addon/edit/continuelist.min.js',
    'codemirror/search.min.js': CM + 'addon/search/search.min.js',
    'codemirror/searchcursor.min.js': CM + 'addon/search/searchcursor.min.js',
    'codemirror/jump-to-line.min.js': CM + 'addon/search/jump-to-line.min.js',
    'codemirror/dialog.min.js': CM + 'addon/dialog/dialog.min.js',
}

FONTS_CSS = 'https://fonts.googleapis.com/css2?family=Literata:ital,opsz,wght@0,7..72,400;0,7..72,500;0,7..72,600;0,7..72,700;1,7..72,400;1,7..72,500&family=Caveat:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&family=Fraunces:opsz,wght@9..144,300;9..144,400;9..144,500;9..144,600&display=swap'
# Google serves woff2 with unicode-range subsets only to a browser it recognises.
UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) '
      'Chrome/126.0.0.0 Safari/537.36')


def get(url):
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def main():
    for name, url in FILES.items():
        dest = VENDOR / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = get(url)
        dest.write_bytes(data)
        print(f'{len(data):>8,}  {name}')

    # Fonts: keep Google's @font-face rules, point each url() at a local copy.
    css = get(FONTS_CSS).decode('utf-8')
    fonts = VENDOR / 'fonts'
    fonts.mkdir(parents=True, exist_ok=True)
    seen = {}

    def localise(m):
        url = m.group(1)
        if url not in seen:
            fname = re.sub(r'[^A-Za-z0-9._-]', '_', url.split('/s/', 1)[-1])
            (fonts / fname).write_bytes(get(url))
            seen[url] = fname
        return f'url(fonts/{seen[url]})'

    css = re.sub(r'url\((https://fonts\.gstatic\.com/[^)]+)\)', localise, css)
    if 'fonts.gstatic.com' in css or not seen:
        sys.exit('fonts: expected every url() to be rewritten')
    (VENDOR / 'fonts.css').write_text(css)
    total = sum(f.stat().st_size for f in fonts.iterdir())
    print(f'{total:>8,}  fonts/ ({len(seen)} files) + fonts.css')


if __name__ == '__main__':
    main()
