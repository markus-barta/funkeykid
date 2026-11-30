"""The parent UI's libraries are vendored and pinned (FUNK-69).

index.html loads Tailwind, DaisyUI and Alpine from static/vendor/ui only: no
CDN at runtime, so the page works offline and changes only with a release.
The files are byte-identical to the published packages (sha256 below); each
has a .gz sibling that aiohttp serves to browsers that accept gzip.

To update one: download the exact version from the package
(https://cdn.jsdelivr.net/npm/<name>@<version>/...), put it in a new
<name>-<version> folder with its LICENSE, regenerate the .gz
(gzip level 9, mtime 0), update index.html and the pins here.
"""
import hashlib
import gzip
import html.parser
import os
import re

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
UI = os.path.join(ROOT, "static", "vendor", "ui")

PINS = {
    "tailwindcss-2.2.19/tailwind.min.css": "b6ad97402eddb903e7a5d7a73ee47a679204efbdda4521a391cbad9df509b932",
    "daisyui-4.12.24/full.min.css": "85ab76db67c89f094af6170e05109bdcfc3642f2d7c4bd5a62e931d6aede4792",
    "alpinejs-3.17.5/cdn.min.js": "b4036e9e9ac22fa6f6ae1ba292e015e1f3e9c85d0d79e73e4c8eb9bb139b522e",
}


def _read(rel):
    with open(os.path.join(UI, rel), "rb") as f:
        return f.read()


def test_gz_siblings_hold_the_same_bytes():
    for rel in PINS:
        assert gzip.decompress(_read(rel + ".gz")) == _read(rel), rel


def test_index_loads_only_local_scripts_and_styles():
    with open(os.path.join(ROOT, "static", "index.html"), encoding="utf-8") as f:
        html = f.read()
    refs = re.findall(r'<(?:script|link)\b[^>]*?\b(?:src|href)="([^"]+)"', html)
    external = [r for r in refs if re.match(r"(?:https?:)?//", r)]
    assert external == []
    for rel in PINS:
        assert f"/static/vendor/ui/{rel}" in html, rel


def test_vendored_files_match_their_pins():
    for rel, digest in PINS.items():
        assert hashlib.sha256(_read(rel)).hexdigest() == digest, rel


def test_no_unpinned_files_in_the_vendor_folder():
    found = set()
    for d, _, files in os.walk(UI):
        for f in files:
            found.add(os.path.relpath(os.path.join(d, f), UI).replace(os.sep, "/"))
    expected = set(PINS) | {r + ".gz" for r in PINS} | {r.split("/")[0] + "/LICENSE" for r in PINS}
    assert found == expected


def test_every_icon_the_page_uses_exists():
    """x-html of an unknown one draws an empty button, without an error (FUNK-117)."""
    with open(os.path.join(ROOT, "static", "index.html"), encoding="utf-8") as f:
        page = f.read()
    start = page.index("\n  ic: {")
    have = set(re.findall(r"^    (\w+): ", page[start:page.index("\n  },", start)], re.M))
    used = set(re.findall(r"\bui\.ic\.(\w+)", page))
    assert len(used) > 20 and used <= have


def test_no_hidden_element_has_a_style_text():
    """Alpine writes a style text (or false) over the whole attribute, also over the display:none of x-show; an object
    sets its properties only (FUNK-124)."""
    with open(os.path.join(ROOT, "static", "index.html"), encoding="utf-8") as f:
        html = f.read()
    tags = re.findall(r'<[a-zA-Z](?:[^<>"]|"[^"]*")*>', html)
    both = [(t, m[1]) for t in tags if re.search(r'\sx-show=', t) for m in [re.search(r'\s(?:x-bind)?:style="([^"]*)"', t)] if m]
    assert len(both) >= 3           # the battery texts: the search finds them
    assert [t for t, style in both if not style.strip().startswith("{")] == []


def test_a_row_is_keyed_by_its_place_only_where_places_do_not_move():
    """With the place as key, a new first row hands every row's state (an opened <details>, what x-show hid) to another
    entry (FUNK-125). These lists are drawn as a whole or never grow in front."""
    with open(os.path.join(ROOT, "static", "index.html"), encoding="utf-8") as f:
        html = f.read()
    by_place = set()
    for tag in re.findall(r'<template(?:[^<>"]|"[^"]*")*>', html):
        loop, key = (re.search(r'\s' + attr + r'="([^"]*)"', tag) for attr in ("x-for", "(?:x-bind)?:key"))
        if not loop:
            continue
        names, items = (x.strip() for x in loop[1].split(" in ", 1))
        names = [n.strip() for n in names.strip("()").split(",")]
        place = names[1] if len(names) > 1 else names[0] if items.isdigit() else None      # "i in 4": a number
        if key is None or key[1].strip() in (place, "$index"):
            by_place.add(items)
    objects = {"sets", "(diag.bluetooth||{})", "quiz.options.modes", "kb.languages", "kb.families"}      # the key is an id
    lists = {"(diag.logs||[])", "dashRows", "p.shape", "fileUses(f).slice(0, 4)", "fileUses(f).slice(0, 2)", "4", "16",
             "wave(e.tracks[k].file)", "wave(row.f)"}
    assert by_place == objects | lists, by_place ^ (objects | lists)


class _Outline(html.parser.HTMLParser):
    """The headings of each page (x-show="tab === …"), each dialog and what stands beside them, in order."""
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr", "path", "circle", "line", "polygon", "polyline", "rect"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.parts = [], {}

    def _part(self):
        return next((name for _, name in reversed(self.stack) if name), "rest")

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        page = re.match(r"tab === '(\w+)'", a.get("x-show") or "")
        name = page[1] if page else (a.get("aria-labelledby") if a.get("role") in ("dialog", "alertdialog") else None)
        if re.fullmatch("h[1-6]", tag):
            self.parts.setdefault(self._part(), []).append(int(tag[1]))
        if tag not in self.VOID:
            self.stack.append((tag, name))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return


def test_headings_start_below_the_title_and_skip_no_level():
    with open(os.path.join(ROOT, "static", "index.html"), encoding="utf-8") as f:
        page = f.read()
    o = _Outline()
    o.feed(page[page.index("<body"):page.index("<script>", page.index("<body"))])
    assert {"letters", "quiz", "overview", "sets", "test", "settings", "releases", "files", "ailog", "edTitle", "dlgTitle", "libTitle"} <= set(o.parts)
    assert o.parts["rest"][0] == 1 and o.parts["rest"].count(1) == 1        # the page's title, once
    for part, levels in o.parts.items():
        levels = levels[1:] if part == "rest" else levels
        assert levels[0] == 2, part
        # h3 at most: what is hidden (the word list on a phone, a digit's backgrounds) never leaves a gap below an h2
        assert set(levels) <= {2, 3}, (part, levels)


def test_a_tile_is_named_by_what_is_written_on_it():
    with open(os.path.join(ROOT, "static", "index.html"), encoding="utf-8") as f:
        page = f.read()
    tiles = re.findall(r'<button type="button" class="ui-tile"(?:[^<>"]|"[^"]*")*>', page)
    assert len(tiles) == 2 and not any("aria-label" in t for t in tiles)
