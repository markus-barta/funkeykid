#!/usr/bin/env python3
"""Render the Pixoo scene in the pinned pixdcon2 image and compare it with the stored frames (FUNK-102).

The scene (scene/funkeykid.js) runs inside pixdcon, so it is tested against the exact runtime that runs it on
hsb1: scene/PIXDCON2_IMAGE names that image by digest (keep it equal to pixdcon2EdgeImage in nixcfg).

  python3 scripts/scene_goldens.py             compare; exit 1 on any difference
  python3 scripts/scene_goldens.py --update    write the rendered frames as the new goldens, then look at them
  python3 scripts/scene_goldens.py --out DIR   where <name>.actual.png and <name>.diff.png go (default: a temp dir)

scene/golden/fixtures/*.json  one scenario each, pixdcon's scenario format; frames/<name>.png is its picture.
scene/golden/cases.json       contract cases without a picture of their own: a scenario and the golden it must equal.
Needs docker and Pillow.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCENE = os.path.join(ROOT, "scene")
FIXTURES = os.path.join(SCENE, "golden", "fixtures")
FRAMES = os.path.join(SCENE, "golden", "frames")
IMAGES = os.path.join(SCENE, "golden", "images")
CASES = os.path.join(SCENE, "golden", "cases.json")
SIZE = (64, 64)


def pinned_image():
    with open(os.path.join(SCENE, "PIXDCON2_IMAGE")) as f:
        ref = f.read().strip()
    if "@sha256:" not in ref or len(ref.split("@sha256:")[1]) != 64:
        raise SystemExit(f"scene/PIXDCON2_IMAGE must name an image by digest, not {ref!r}")
    return ref


def scenarios():
    """(scenarios to render, name of the golden each must equal)."""
    out, golden = [], {}
    for fn in sorted(os.listdir(FIXTURES)):
        with open(os.path.join(FIXTURES, fn)) as f:
            s = json.load(f)
        if fn != s["name"] + ".json":
            raise SystemExit(f"{fn}: the file is named after the scenario, not {s['name']!r}")
        out.append(s)
        golden[s["name"]] = s["name"]
    with open(CASES) as f:
        for case in json.load(f):
            s = case["scenario"]
            if s["name"] in golden or case["same_as"] not in golden:
                raise SystemExit(f"cases.json: {s['name']!r} needs its own name and an existing same_as")
            out.append(s)
            golden[s["name"]] = case["same_as"]
    return out, golden


def stored(name):
    from PIL import Image
    with Image.open(os.path.join(FRAMES, name + ".png")) as im:
        if im.size != SIZE:
            raise SystemExit(f"{name}.png is {im.size}, not {SIZE}")
        return im.convert("RGB").tobytes()


def difference(want, got):
    """(number of differing pixels, first as 'xN yN') of two 64x64 RGB frames; a wrong size counts as all pixels."""
    if len(got) != len(want):
        return SIZE[0] * SIZE[1], f"size {len(got)}"
    n, first = 0, ""
    for i in range(0, len(want), 3):
        if want[i:i + 3] != got[i:i + 3]:
            n += 1
            first = first or f"x{i // 3 % SIZE[0]} y{i // 3 // SIZE[0]}"
    return n, first


def diff_picture(want, got):
    """The wanted frame, dimmed, with every differing pixel magenta."""
    return b"".join(bytes(v >> 2 for v in want[i:i + 3]) if want[i:i + 3] == got[i:i + 3] else b"\xff\x00\xff"
                    for i in range(0, len(want), 3))


def write_png(path, rgb):
    from PIL import Image
    Image.frombytes("RGB", SIZE, rgb).save(path)


def render(image, items, work):
    """Render every scenario in the pinned image; returns {name: rgb}."""
    # a whole /data of our own: the tool links lib and assets in there, as the controller does, and --user must be
    # able to write it (the image's own /data belongs to root)
    data, todo, out = os.path.join(work, "data"), os.path.join(work, "in"), os.path.join(work, "out")
    scene = os.path.join(data, "scenes", "funkeykid")
    for d in (scene, todo, out):
        os.makedirs(d)
    shutil.copy(os.path.join(SCENE, "funkeykid.js"), scene)
    shutil.copytree(IMAGES, os.path.join(scene, "images"))
    for s in items:
        with open(os.path.join(todo, s["name"] + ".json"), "w") as f:
            json.dump(s, f)
    cmd = ["docker", "run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}",
           "-v", f"{data}:/data", "-v", f"{todo}:/work/in:ro", "-v", f"{out}:/work/out",
           image, "node", "/app/tools/render-scene.js",
           "--scene", "/data/scenes/funkeykid/funkeykid.js", "--scenario", "/work/in", "--out", "/work/out"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise SystemExit(f"render-scene failed ({r.returncode}):\n{r.stdout[-2000:]}\n{r.stderr[-4000:]}")
    frames = {}
    for s in items:
        path = os.path.join(out, s["name"] + ".rgb")
        if not os.path.exists(path):
            raise SystemExit(f"render-scene wrote no frame for {s['name']}")
        with open(path, "rb") as f:
            frames[s["name"]] = f.read()
    return frames


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--update", action="store_true")
    ap.add_argument("--out")
    a = ap.parse_args()
    items, golden = scenarios()
    image = pinned_image()
    out = a.out or tempfile.mkdtemp(prefix="scene-diff-")
    os.makedirs(out, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="scene-") as work:
        frames = render(image, items, work)
    if a.update:
        for name, rgb in frames.items():
            if golden[name] == name:
                write_png(os.path.join(FRAMES, name + ".png"), rgb)
        print(f"{sum(1 for n in frames if golden[n] == n)} frames written; look at them before you commit")
    bad = 0
    for name in sorted(frames):
        want = stored(golden[name])
        n, first = difference(want, frames[name])
        if n:
            bad += 1
            got = frames[name]
            if len(got) == len(want):
                write_png(os.path.join(out, name + ".actual.png"), got)
                write_png(os.path.join(out, name + ".diff.png"), diff_picture(want, got))
            extra = "" if golden[name] == name else f" (must equal {golden[name]})"
            print(f"DIFFERS {name}{extra}: {n} pixel(s), first at {first}")
    stale = sorted(set(os.listdir(FRAMES)) - {n + ".png" for n in golden.values()})
    if stale:
        bad += 1
        print("frames without a scenario: " + ", ".join(stale))
    print(f"{len(frames)} scenarios in {image.split('@')[0]}: " + ("all equal" if not bad else f"{bad} problem(s); see {out}"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
