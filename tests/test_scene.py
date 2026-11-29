"""The Pixoo scene of this repository (FUNK-102). Its pixels are checked in the pinned pixdcon2 image
(scripts/scene_goldens.py, own CI job); here is what needs no container."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import scene_goldens as sg  # noqa: E402


def scene():
    with open(os.path.join(ROOT, "scene", "funkeykid.js"), encoding="utf-8") as f:
        return f.read()


def test_the_scene_imports_only_node_and_the_documented_scene_api():
    """pixdcon's README "Scene API": the two lib modules, two directories above the scene."""
    found = re.findall(r'(?:from|import)\s*\(?\s*"([^"]+)"', scene())
    assert sorted(found) == ["../../lib/pixoo-font.js", "../../lib/pixoo-image.js", "path", "url"]


def test_the_pictures_are_next_to_the_scene():
    src = scene()
    assert 'const ASSETS_DIR = resolve(__dirname, "images");' in src
    assert "/assets/" not in src


def test_the_name_stays_so_the_saved_settings_of_the_display_carry_over():
    assert re.search(r'^\s*name: "funkeykid",', scene(), re.M)


def test_the_topics_are_the_ones_funkeykid_publishes():
    import display
    prefix = re.search(r'home/hsb1/funkeykid', open(display.__file__, encoding="utf-8").read())
    assert prefix
    topics = re.findall(r'_TOPIC = "([^"]+)"', scene())
    assert topics == ["home/hsb1/funkeykid/display", "home/hsb1/funkeykid/keyboard-info"]


def test_every_letter_key_has_a_big_glyph():
    import keymap
    src = scene()
    block = src[src.index("const BIG_FONT = {"):src.index("const COLORS")]
    glyphs = set(re.findall(r"""^  ['"]?([A-ZÄÖÜß])['"]?: \[""", block, re.M))
    missing = {k for k in keymap.LETTERS} - glyphs
    assert not missing, missing


def test_the_golden_set_is_complete():
    items, golden = sg.scenarios()
    names = {s["name"] for s in items}
    assert len(names) == len(items) >= 40
    frames = {f[:-4] for f in os.listdir(sg.FRAMES)}
    assert frames == {n for n in golden if golden[n] == n}             # a frame per fixture, none without one
    assert all(ref is None or ref in golden for ref in golden.values())
    assert sum(ref is None for ref in golden.values()) == 1             # references are the exception
    for s in items:
        assert s["scene"] == "funkeykid" and s["deviceType"] == "pixoo" and s["timeZone"]
    for name in frames:
        assert len(sg.stored(name)) == 64 * 64 * 3


def test_every_picture_a_scenario_names_is_there():
    items, _ = sg.scenarios()
    used = {m["payload"]["image"] for s in items for m in s["mqtt"] if isinstance(m["payload"], dict) and m["payload"].get("image")}
    assert used and used <= set(os.listdir(sg.IMAGES))


def test_the_image_is_pinned_by_digest():
    assert re.fullmatch(r"ghcr\.io/markus-barta/pixdcon2:sha-[0-9a-f]{7}@sha256:[0-9a-f]{64}", sg.pinned_image())


def test_a_tag_instead_of_a_digest_is_refused(tmp_path, monkeypatch):
    (tmp_path / "PIXDCON2_IMAGE").write_text("ghcr.io/markus-barta/pixdcon2:latest\n")
    monkeypatch.setattr(sg, "SCENE", str(tmp_path))
    with pytest.raises(SystemExit):
        sg.pinned_image()


def test_one_changed_pixel_is_a_difference():
    frame = sg.stored("funkeykid--letter-a-with-picture")
    assert sg.difference(frame, frame) == (0, "")
    changed = bytearray(frame)
    changed[(10 * 64 + 3) * 3] ^= 0xFF
    assert sg.difference(frame, bytes(changed)) == (1, "x3 y10")
    assert sg.difference(frame, b"")[0] == 64 * 64


def test_the_comparison_fails_on_a_wrong_frame_and_passes_on_equal_ones(tmp_path, monkeypatch, capsys):
    items, golden = sg.scenarios()
    def frame(name):
        ref = golden[name]
        return b"\x01" * (64 * 64 * 3) if ref is None else frame(ref) if ref != name and golden[ref] != ref else sg.stored(ref)

    good = {s["name"]: frame(s["name"]) for s in items}
    tests = [[]]
    monkeypatch.setattr(sg, "run_tests", lambda image: tests[0])
    monkeypatch.setattr(sg, "render", lambda image, todo, work: dict(good))
    monkeypatch.setattr(sys, "argv", ["scene_goldens.py", "--out", str(tmp_path)])
    assert sg.main() == 0
    tests[0] = ["exit code 1"]                                          # a failing scene test fails the job
    assert sg.main() == 1
    tests[0] = []
    for name, body in (("case--word-cafe", bytes(64 * 64 * 3)), ("case--word-cafe-with-accent", b"\x02" * (64 * 64 * 3))):
        monkeypatch.setattr(sg, "render", lambda image, todo, work, n=name, b=body: {**good, n: b})
        assert sg.main() == 1, name                                     # a black reference, or not equal to it
    wrong = dict(good)
    wrong["case--decomposed-umlauts"] = sg.stored("funkeykid--letter-a-with-picture")
    monkeypatch.setattr(sg, "render", lambda image, todo, work: wrong)
    assert sg.main() == 1
    assert "must equal funkeykid--letter-ae-with-word" in capsys.readouterr().out
    assert (tmp_path / "case--decomposed-umlauts.actual.png").exists()
    assert (tmp_path / "case--decomposed-umlauts.diff.png").exists()
    one = sg.stored("funkeykid--letter-ae-with-word")
    other = bytes([one[0] ^ 0xFF]) + one[1:]
    picture = sg.diff_picture(one, other)
    assert picture[:3] == b"\xff\x00\xff" and picture.count(b"\xff\x00\xff") == 1 and len(picture) == len(one)


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


IMAGE = "ghcr.io/markus-barta/funkeykid@sha256:" + "0" * 64
GOOD = 'export default {\n  name: "funkeykid", // %s\n}'


def _bin(tmp_path, body):
    """A fake docker whose image holds body; the rest of the tools as on Linux."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    (tmp_path / "in-image.js").write_text(body)
    tools = {"docker": f'echo "$@" >> {tmp_path}/calls\ncase "$1" in cp) sleep "${{FAKE_SLOW:-0}}"; cat {tmp_path}/in-image.js > "$4" ;; esac'}
    if not shutil.which("sha256sum"):
        tools["sha256sum"] = 'exec shasum -a 256 "$@"'
    if not shutil.which("flock"):                # macOS: the lock itself is Linux's
        tools["flock"] = "exit 0"
    for name, text in tools.items():
        (bindir / name).write_text("#!/bin/sh\n" + text + "\n")
        (bindir / name).chmod(0o755)
    return {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}


def _deploy(tmp_path, body, image=IMAGE, want=None, target=None, stdin=None):
    env = _bin(tmp_path, body)
    with open(os.path.join(ROOT, "scripts", "deploy_scene.sh")) as f:
        script = f.read() if stdin is None else stdin
    target = target or os.path.join(os.path.realpath(tmp_path), "dir")
    return subprocess.run(["bash", "-s", "--", image, _sha(body) if want is None else want, str(target)],
                          input=script, capture_output=True, text=True, env=env)


def test_deploy_copies_the_scene_keeps_the_old_one_and_is_idempotent(tmp_path):
    old, new = GOOD % 1, GOOD % 2
    r = _deploy(tmp_path, old)
    assert r.returncode == 0 and r.stdout == f"deployed: {_sha(old)}\n", r.stderr
    assert (tmp_path / "dir" / "images").is_dir()
    assert _deploy(tmp_path, old).stdout.startswith("unchanged:")
    assert _deploy(tmp_path, new).stdout.startswith("deployed:")
    assert (tmp_path / "dir" / "funkeykid.js").read_text() == new
    assert _deploy(tmp_path, old).stdout.startswith("deployed:")          # back again, within the same second
    assert _deploy(tmp_path, GOOD % 3).stdout.startswith("deployed:")
    backups = sorted(b.read_text() for b in (tmp_path / "dir" / "backup").iterdir())
    assert set(backups) == {old, new}                                     # none overwritten
    assert sorted(p.name for p in (tmp_path / "dir").iterdir()) == [".lock", "backup", "funkeykid.js", "images"]
    calls = [c.split() for c in (tmp_path / "calls").read_text().splitlines()]
    assert all(c[0] in ("create", "cp", "rm") for c in calls)             # nothing of the image is run
    assert sum(c[0] == "create" for c in calls) == sum(c[0] == "rm" for c in calls) == 5


@pytest.mark.parametrize("image", [
    "ghcr.io/markus-barta/funkeykid:latest", "ghcr.io/someone/funkeykid@sha256:" + "0" * 64,
    "ghcr.io/markus-barta/funkeykid@sha256:123", IMAGE + "x", ""])
def test_deploy_refuses_every_other_image(tmp_path, image):
    assert _deploy(tmp_path, GOOD % 1, image=image).returncode == 2
    assert not (tmp_path / "calls").exists() and not (tmp_path / "dir").exists()


def test_deploy_refuses_a_scene_with_another_checksum(tmp_path):
    assert _deploy(tmp_path, GOOD % 1).returncode == 0
    r = _deploy(tmp_path, GOOD % 2, want=_sha(GOOD % 1))
    assert r.returncode == 1 and "not " + _sha(GOOD % 1) in r.stderr
    assert _deploy(tmp_path, GOOD % 2, want="latest").returncode == 2
    assert (tmp_path / "dir" / "funkeykid.js").read_text() == GOOD % 1
    assert sorted(p.name for p in (tmp_path / "dir").iterdir()) == [".lock", "backup", "funkeykid.js", "images"]


def test_deploy_refuses_symlinks_directories_and_funkeykids_own_data(tmp_path):
    real = os.path.realpath(tmp_path)
    os.makedirs(os.path.join(real, "elsewhere"))
    os.symlink(os.path.join(real, "elsewhere"), os.path.join(real, "link"))
    assert _deploy(tmp_path, GOOD % 1, target=os.path.join(real, "link")).returncode == 1
    assert os.listdir(os.path.join(real, "elsewhere")) == []
    os.makedirs(os.path.join(real, "dir", "funkeykid.js"))
    assert _deploy(tmp_path, GOOD % 1).returncode == 1
    assert os.listdir(os.path.join(real, "dir", "funkeykid.js")) == []
    os.rmdir(os.path.join(real, "dir", "funkeykid.js"))
    assert _deploy(tmp_path, GOOD % 1).returncode == 0                     # and now with a lock that points at it
    os.unlink(os.path.join(real, "dir", ".lock"))
    os.symlink("funkeykid.js", os.path.join(real, "dir", ".lock"))
    assert _deploy(tmp_path, GOOD % 2).returncode == 1
    assert (tmp_path / "dir" / "funkeykid.js").read_text() == GOOD % 1
    os.unlink(os.path.join(real, "dir", ".lock"))
    os.makedirs(os.path.join(real, "mounts", "funkeykid"))
    for inside in ("", "/scene"):
        assert _deploy(tmp_path, GOOD % 1, target=os.path.join(real, "mounts", "funkeykid") + inside).returncode == 2
    assert os.listdir(os.path.join(real, "mounts", "funkeykid")) == []
    assert _deploy(tmp_path, GOOD % 1, target=os.path.join(real, "mounts", "funkeykid-scene")).returncode == 0


def test_a_cut_off_upload_runs_nothing(tmp_path):
    with open(os.path.join(ROOT, "scripts", "deploy_scene.sh")) as f:
        lines = f.read().splitlines(True)
    end = next(i for i, line in enumerate(lines) if line.startswith('main "$@"'))
    assert end == len(lines) - 1
    for n in (end, end - 3, end - 20):
        _deploy(tmp_path, GOOD % 1, stdin="".join(lines[:n]))
        assert not (tmp_path / "calls").exists() and not (tmp_path / "dir").exists()


@pytest.mark.skipif(not shutil.which("flock"), reason="needs flock (Linux)")
def test_two_deployments_at_once_are_serialized(tmp_path):
    real = os.path.realpath(tmp_path)
    env = {**_bin(tmp_path, GOOD % 1), "FAKE_SLOW": "0.5"}
    cmd = ["bash", os.path.join(ROOT, "scripts", "deploy_scene.sh"), IMAGE, _sha(GOOD % 1), os.path.join(real, "dir")]
    ps = [subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, text=True) for _ in range(2)]
    out = sorted(p.communicate()[0].split(":")[0] for p in ps)
    assert [p.returncode for p in ps] == [0, 0] and out == ["deployed", "unchanged"]


def test_the_scene_ships_in_the_image_without_the_goldens():
    with open(os.path.join(ROOT, "Dockerfile")) as f:
        assert re.search(r"^COPY scene/funkeykid\.js \./scene/$", f.read(), re.M)
    with open(os.path.join(ROOT, ".dockerignore")) as f:
        assert "scene/golden/" in f.read().split()


def _tap(*names, skipped=0, **over):
    n = len(names)
    count = {"tests": n, "pass": n - skipped, "fail": 0, "cancelled": 0, "skipped": skipped, "todo": 0, **over}
    return "TAP version 13\n" + "".join(f"ok {i + 1} - {x}\n" for i, x in enumerate(names)) + "".join(f"# {k} {v}\n" for k, v in count.items())


def test_exit_zero_alone_is_no_proof_that_the_scene_tests_ran():
    names = ["a", "b"]
    assert sg.test_problems(0, _tap("a", "b"), names) == []
    assert sg.test_problems(1, _tap("a", "b"), names)
    assert sg.test_problems(0, _tap("a", "b # SKIP", skipped=1), names)
    assert sg.test_problems(0, _tap("a", "b # TODO", todo=1), names)
    assert sg.test_problems(0, _tap("/tests/funkeykid.test.mjs"), names)          # an empty file passes as a test
    assert sg.test_problems(0, _tap("a"), names)
    assert sg.test_problems(0, _tap("a", "b", cancelled=1), names)
    assert sg.test_problems(0, "", names)
    assert sg.test_problems(0, _tap(), [])                                         # no test at all


def test_every_rendered_frame_has_the_full_size(monkeypatch, tmp_path):
    items, _ = sg.scenarios()

    def fake(cmd, **k):
        out = next(a.split(":")[0] for a in cmd if a.endswith(":/work/out"))
        for s in items:
            with open(os.path.join(out, s["name"] + ".rgb"), "wb") as f:
                f.write(b"\x01" if s["name"] == "case--word-cafe" else bytes(64 * 64 * 3))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(sg.subprocess, "run", fake)
    with pytest.raises(SystemExit, match="case--word-cafe: 1 bytes"):
        sg.render("image", items, str(tmp_path / "w"))


def test_the_scene_test_names_are_found():
    """run_tests compares them with what ran; a test written another way would be missed."""
    d = os.path.join(sg.SCENE, "test")
    for fn in os.listdir(d):
        with open(os.path.join(d, fn)) as f:
            src = f.read()
        assert len(re.findall(r'^test\("([^"]+)"', src, re.M)) == len(re.findall(r"^\s*(?:test|it)(?:\.\w+)?\(", src, re.M)) >= 10
        assert "#" not in "".join(re.findall(r'^test\("([^"]+)"', src, re.M))


def test_the_cases_file_is_plain_json():
    with open(sg.CASES) as f:
        assert json.load(f)
