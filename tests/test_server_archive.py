"""The way back from the archive (FUNK-134): hear, see, bring back; nothing is overwritten, lost or served from outside."""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

import server  # noqa: E402


@pytest.fixture
def data(monkeypatch, tmp_path):
    d = tmp_path / "data"
    for sub in ("sounds", "images", "ai-generated/sounds", "archive/sounds", "archive/images"):
        (d / sub).mkdir(parents=True)
    (tmp_path / "secret.mp3").write_text("SECRET-CANARY")
    (d / "settings.json").write_text("{}")
    monkeypatch.setattr(server, "DATA_DIR", str(d))
    monkeypatch.setattr(server, "SETTINGS_PATH", str(d / "settings.json"))
    monkeypatch.setattr(server, "SOUNDS_DIR", str(d / "sounds"))
    monkeypatch.setattr(server, "IMAGES_DIR", str(d / "images"))
    monkeypatch.setattr(server, "SOUND_DIRS", (str(d / "sounds"), str(d / "ai-generated/sounds")))
    monkeypatch.setattr(server, "IMAGE_DIRS", (str(d / "images"),))
    monkeypatch.setattr(server, "settings", {"sets": {}})
    monkeypatch.setattr(server, "gen_jobs", {})
    monkeypatch.setattr(server, "_issued_media_names", set())
    monkeypatch.setattr(server.set_backups, "names", lambda: set())
    return d


def run(requests):
    async def go():
        out = []
        async with TestClient(TestServer(server.create_app())) as c:
            for method, path, kw in requests:
                r = await c.request(method, path, allow_redirects=False, **kw)
                out.append((r.status, await r.read(), dict(r.headers)))
        return out
    return asyncio.run(go())


def back(name, kind="sound"):
    ((status, raw, _),) = run([("POST", "/api/archive/restore", {"json": {"type": kind, "filename": name}})])
    return status, json.loads(raw)


def listed():
    ((status, raw, _),) = run([("GET", "/api/archive", {})])
    assert status == 200
    return json.loads(raw)


def put(path, content=b"old"):
    path.write_bytes(content)


@pytest.mark.parametrize("kind,name", [("sound", "b_ball.mp3"), ("image", "b_ball.png"), ("sound", "Bär, groß.wav")])
def test_a_file_comes_back_under_its_name(data, kind, name):
    put(data / f"archive/{kind}s/{name}")
    assert back(name, kind) == (200, {"ok": True, "file": name, "renamed": False})
    assert (data / f"{kind}s/{name}").read_bytes() == b"old" and os.listdir(data / f"archive/{kind}s") == []


def test_there_and_back_again(data):
    put(data / "sounds/b_ball.mp3", b"mp3")
    ((status, _, _),) = run([("POST", "/api/archive", {"json": {"type": "sound", "filename": "b_ball.mp3"}})])
    assert status == 200 and listed()["sounds"] == ["b_ball.mp3"]
    assert back("b_ball.mp3")[0] == 200 and (data / "sounds/b_ball.mp3").read_bytes() == b"mp3" and listed()["sounds"] == []


def test_a_library_file_is_never_overwritten(data):
    put(data / "archive/sounds/b_ball.mp3")
    put(data / "sounds/b_ball.mp3", b"new")
    assert back("b_ball.mp3") == (200, {"ok": True, "file": "b_ball-2.mp3", "renamed": True})
    assert (data / "sounds/b_ball.mp3").read_bytes() == b"new" and (data / "sounds/b_ball-2.mp3").read_bytes() == b"old"


def test_a_dangling_link_counts_as_taken(data, tmp_path):
    put(data / "archive/sounds/b_ball.mp3")
    os.symlink(tmp_path / "not-there.mp3", data / "sounds/b_ball.mp3")
    assert back("b_ball.mp3")[1]["file"] == "b_ball-2.mp3" and not (tmp_path / "not-there.mp3").exists()


@pytest.mark.parametrize("status,name", [("queued", "b_ball-2.mp3"), ("generating", "b_ball-2.mp3"), ("done", "b_ball.mp3"), ("error", "b_ball.mp3")])
def test_the_name_of_a_running_job_is_not_taken(data, monkeypatch, status, name):
    put(data / "archive/sounds/b_ball.mp3")
    monkeypatch.setattr(server, "_issued_media_names", {"b_ball.mp3"})          # given to that job
    monkeypatch.setattr(server, "gen_jobs", {"j": {"id": "j", "filename": "b_ball.mp3", "status": status}})
    assert back("b_ball.mp3")[1]["file"] == name


def away(name, kind="sound"):
    ((status, raw, _),) = run([("POST", "/api/archive", {"json": {"type": kind, "filename": name}})])
    return status, json.loads(raw)


@pytest.mark.parametrize("first", ["b_ball.mp3", "b_ball~1.mp3"])
def test_the_last_file_of_a_name_is_the_one_a_kept_state_means(data, monkeypatch, first):
    """Before, the second file of a name went to the archive as x-2.mp3 and the older one kept the name: brought back,
    it took the place of the newer one in the sets that had it (gate round 1)."""
    for content in (b"older", b"newer"):
        put(data / "sounds/b_ball.mp3", content)
        assert away("b_ball.mp3")[0] == 200
    assert sorted(listed()["sounds"]) == ["b_ball.mp3", "b_ball~1.mp3"]
    assert (data / "archive/sounds/b_ball.mp3").read_bytes() == b"newer"
    monkeypatch.setattr(server.set_backups, "names", lambda: {"b_ball.mp3"})
    names = {}
    for which in (first, "b_ball.mp3" if first == "b_ball~1.mp3" else "b_ball~1.mp3"):      # in either order
        names[which] = back(which)[1]["file"]
    assert names == {"b_ball.mp3": "b_ball.mp3", "b_ball~1.mp3": "b_ball~1.mp3"}
    assert (data / "sounds/b_ball.mp3").read_bytes() == b"newer" and (data / "sounds/b_ball~1.mp3").read_bytes() == b"older"


def test_three_of_a_name(data):
    for content in (b"1", b"2", b"3"):
        put(data / "sounds/b_ball.mp3", content)
        assert away("b_ball.mp3")[0] == 200
    arch = data / "archive/sounds"
    assert {n: (arch / n).read_bytes() for n in os.listdir(arch)} == {"b_ball.mp3": b"3", "b_ball~2.mp3": b"2", "b_ball~1.mp3": b"1"}
    for name in ("b_ball~1.mp3", "b_ball.mp3", "b_ball~2.mp3"):
        assert back(name) == (200, {"ok": True, "file": name, "renamed": False})
    assert os.listdir(arch) == [] and {n: (data / "sounds" / n).read_bytes() for n in os.listdir(data / "sounds")} == {
        "b_ball.mp3": b"3", "b_ball~2.mp3": b"2", "b_ball~1.mp3": b"1"}


def test_an_older_one_never_steps_on_the_name_of_a_library_file(data):
    put(data / "sounds/b_ball~1.mp3", b"came back")                  # an older one that is in the library again
    for content in (b"2", b"3"):
        put(data / "sounds/b_ball.mp3", content)
        assert away("b_ball.mp3")[0] == 200
    assert {n: (data / "archive/sounds" / n).read_bytes() for n in os.listdir(data / "archive/sounds")} == {"b_ball.mp3": b"3", "b_ball~2.mp3": b"2"}
    assert away("b_ball~1.mp3")[0] == 200 and (data / "archive/sounds/b_ball~1.mp3").read_bytes() == b"came back"


def test_what_is_remembered_by_name_is_not_shown_for_another_file(data):
    """A thumbnail (and an AI original) is found by name and kept while it is newer than the picture."""
    put(data / "archive/images/b_ball.png")
    os.utime(data / "archive/images/b_ball.png", (1_700_000_000, 1_700_000_000))
    put(data / "archive/images/c.png")
    os.utime(data / "archive/images/c.png", (1_700_000_000, 1_700_000_000))
    put(data / "images/b_ball.png", b"another")
    assert back("b_ball.png", "image")[1]["file"] == "b_ball-2.png" and back("c.png", "image")[1]["file"] == "c.png"
    assert os.path.getmtime(data / "images/b_ball-2.png") > 1_790_000_000         # newer than any thumbnail of that name
    assert os.path.getmtime(data / "images/c.png") == 1_700_000_000               # its own thumbnail and original still belong to it


def test_what_is_no_file_keeps_its_place_in_the_archive(data, tmp_path):
    (data / "archive/sounds/b_ball.mp3").mkdir()
    put(data / "sounds/b_ball.mp3", b"mp3")
    assert away("b_ball.mp3")[0] == 200 and (data / "archive/sounds/b_ball~1.mp3").read_bytes() == b"mp3"
    os.symlink(tmp_path / "secret.mp3", data / "archive/sounds/c.mp3")
    put(data / "sounds/c.mp3", b"c")
    assert away("c.mp3")[0] == 200 and (data / "archive/sounds/c~1.mp3").read_bytes() == b"c" and os.path.islink(data / "archive/sounds/c.mp3")
    assert (tmp_path / "secret.mp3").read_text() == "SECRET-CANARY"


def test_beside_what_is_no_file_nobody_else_is_moved(data):
    """Gate round 3: only the one that has the plain name steps aside, never one under a name of its own."""
    (data / "archive/sounds/b_ball.mp3").mkdir()
    put(data / "archive/sounds/b_ball~1.mp3", b"one")
    put(data / "sounds/b_ball~2.mp3", b"in the library")
    put(data / "archive/sounds/b_ball~3.mp3", b"three")
    put(data / "sounds/b_ball.mp3", b"mp3")
    assert away("b_ball.mp3")[0] == 200
    arch = data / "archive/sounds"
    assert {n: (arch / n).read_bytes() for n in os.listdir(arch) if n != "b_ball.mp3"} == {"b_ball~1.mp3": b"one", "b_ball~3.mp3": b"three", "b_ball~4.mp3": b"mp3"}


def test_a_failure_while_the_older_one_steps_aside_loses_nothing(data, monkeypatch):
    put(data / "archive/sounds/b_ball.mp3", b"older")
    put(data / "sounds/b_ball.mp3", b"newer")
    real = server._publish_exact

    def fails(src, dst):
        if "~" in dst:
            raise OSError(28, "No space left on device")
        return real(src, dst)
    monkeypatch.setattr(server, "_publish_exact", fails)
    assert away("b_ball.mp3")[0] == 507
    assert (data / "archive/sounds/b_ball.mp3").read_bytes() == b"older" and (data / "sounds/b_ball.mp3").read_bytes() == b"newer"
    assert os.listdir(data / ".staging") == []


def test_not_while_a_set_import_may_still_take_its_files_away(data, monkeypatch):
    """A failed import removes what it wrote by name: a file brought back under that name meanwhile would be lost (gate round 1)."""
    put(data / "archive/sounds/b_ball.mp3")
    monkeypatch.setattr(server, "_committing", {"token": "x.zip"})
    assert back("b_ball.mp3") == (409, {"error": "Gerade wird ein Set importiert. Versuch es gleich nochmal."})
    assert (data / "archive/sounds/b_ball.mp3").read_bytes() == b"old" and os.listdir(data / "sounds") == []
    monkeypatch.setattr(server, "_committing", {})
    assert back("b_ball.mp3")[0] == 200


def test_not_while_the_sounds_are_normalized(data, monkeypatch):
    """The batch writes over each file it read, by its name: a sound brought back under that name meanwhile would be lost (gate round 2)."""
    put(data / "archive/sounds/b_ball.mp3")
    put(data / "archive/images/b_ball.png")
    with server._normalize_all_lock:
        assert back("b_ball.mp3") == (409, {"error": "Die Töne werden gerade angeglichen. Versuch es danach nochmal."})
        assert back("b_ball.png", "image")[0] == 200
    assert (data / "archive/sounds/b_ball.mp3").read_bytes() == b"old" and os.listdir(data / "sounds") == []
    assert back("b_ball.mp3")[0] == 200


def test_a_file_that_a_set_still_names_comes_back_to_it(data):
    put(data / "archive/sounds/b_ball-2.mp3")                                   # the only one of that name
    server.settings["sets"] = {"s": {"letters": {"B": {"entries": [{"tracks": {"FX": {"file": "b_ball-2.mp3"}}}]}}}}
    assert back("b_ball-2.mp3")[1]["file"] == "b_ball-2.mp3"


@pytest.mark.parametrize("name", ["../secret.mp3", "/etc/hosts", "..", ".hidden.mp3", "sub/x.mp3", "a\\b.mp3", "x" * 256, "", "a\x00.mp3"])
def test_only_a_plain_name(data, name):
    status, out = back(name)
    assert status == 400 and out["error"] == "Ungültiger Dateiname" and os.listdir(data / "sounds") == []


def test_only_what_the_library_lists(data):
    for name in ("x.txt", "x.MP3", "x", "x.png"):
        put(data / f"archive/sounds/{name}")
        assert back(name) == (400, {"error": f"So eine Datei kann nicht in die Bibliothek: {name}"})
    assert sorted(os.listdir(data / "archive/sounds")) == sorted(["x.txt", "x.MP3", "x", "x.png"]) and os.listdir(data / "sounds") == []


def test_no_link_and_no_folder(data, tmp_path):
    os.symlink(tmp_path / "secret.mp3", data / "archive/sounds/link.mp3")
    (data / "archive/sounds/dir.mp3").mkdir()
    for name in ("link.mp3", "dir.mp3", "weg.mp3", "\ud800.mp3"):
        status, out = back(name)
        assert status == 404 and out["error"].startswith("Im Archiv gibt es diese Datei nicht mehr"), name
    assert os.listdir(data / "sounds") == [] and (tmp_path / "secret.mp3").exists()
    assert listed()["sounds"] == []


@pytest.mark.parametrize("body", [{}, {"type": "video", "filename": "x.mp3"}, {"type": "sound"}, {"type": "sound", "filename": 5}, {"type": ["sound"], "filename": "x"}])
def test_a_request_nobody_can_read(data, body):
    ((status, raw, _),) = run([("POST", "/api/archive/restore", {"json": body})])
    assert status == 400 and json.loads(raw)["detail"] == "type and filename expected"


def test_a_name_taken_between_look_and_write(data, monkeypatch):
    put(data / "archive/sounds/b_ball.mp3")
    real, tries = server._publish_exact, []

    def late(src, dst):
        tries.append(os.path.basename(dst))
        if len(tries) == 1:
            put(data / "sounds/b_ball.mp3", b"import")                          # a set import was faster
        return real(src, dst)
    monkeypatch.setattr(server, "_publish_exact", late)
    assert back("b_ball.mp3")[1]["file"] == "b_ball-2.mp3" and tries == ["b_ball.mp3", "b_ball-2.mp3"]
    assert (data / "sounds/b_ball.mp3").read_bytes() == b"import"


def test_a_failure_leaves_the_file_in_the_archive(data, monkeypatch):
    put(data / "archive/sounds/b_ball.mp3")

    def full(src, dst):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(server, "_publish_exact", full)
    assert back("b_ball.mp3") == (507, {"error": "Zurückholen fehlgeschlagen; die Datei ist noch im Archiv"})
    assert (data / "archive/sounds/b_ball.mp3").read_bytes() == b"old" and os.listdir(data / "sounds") == []


def test_a_failure_afterwards_leaves_it_in_both_places(data, monkeypatch):
    put(data / "archive/sounds/b_ball.mp3")
    real = os.unlink
    monkeypatch.setattr(server.os, "unlink", lambda p, *a, **kw: (_ for _ in ()).throw(OSError(5, "io")) if "archive" in str(p) else real(p, *a, **kw))
    assert back("b_ball.mp3")[0] == 200
    assert (data / "archive/sounds/b_ball.mp3").read_bytes() == (data / "sounds/b_ball.mp3").read_bytes() == b"old"


def test_the_list_is_newest_first_and_says_when(data, monkeypatch):
    for name in ("a.mp3", "b.mp3", ".hidden.mp3"):
        put(data / f"archive/sounds/{name}")
    put(data / "archive/images/c.png")
    out = listed()
    assert set(out["sounds"]) == {"a.mp3", "b.mp3"} and out["images"] == ["c.png"]
    assert set(out["at"]["sounds"]) == {"a.mp3", "b.mp3"} and all(isinstance(v, int) and v > 1.7e9 for v in out["at"]["sounds"].values())

    class Entry:
        def __init__(self, name, at):
            self.name, self.at = name, at

        def is_file(self, follow_symlinks):
            return not follow_symlinks

        def stat(self, follow_symlinks):
            return type("S", (), {"st_ctime": self.at})

    class Scan(list):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass
    monkeypatch.setattr(server.os, "scandir", lambda p: Scan([Entry("old.mp3", 1796000000.5), Entry("new.mp3", 1796000100), Entry("z.mp3", 1796000100)]))
    assert listed()["sounds"] == ["new.mp3", "z.mp3", "old.mp3"]


def test_no_archive_yet(data, monkeypatch):
    monkeypatch.setattr(server, "DATA_DIR", str(data / "elsewhere"))
    assert listed() == {"sounds": [], "images": [], "at": {"sounds": {}, "images": {}}}


def test_the_files_are_served_and_nothing_else(data, tmp_path):
    put(data / "archive/sounds/b ball.mp3", b"snd")
    put(data / "archive/images/b.png", b"img")
    put(data / "sounds/lib.mp3")
    os.symlink(tmp_path / "secret.mp3", data / "archive/sounds/link.mp3")
    got = run([("GET", "/archive/sounds/b%20ball.mp3", {}), ("GET", "/archive/images/b.png", {})])
    assert [(s, b) for s, b, _ in got] == [(200, b"snd"), (200, b"img")]
    assert all(h["Cache-Control"] == "no-cache" for _, _, h in got)
    for raw in ("/archive/sounds/link.mp3", "/archive/sounds/..%2f..%2fsettings.json", "/archive/sounds/..%2f..%2fsounds%2flib.mp3", "/archive/..%2fsounds/lib.mp3",
                "/archive/sounds/%2Fetc%2Fhosts", "/archive/settings/x", "/archive/sounds/..%2fimages%2fb.png", "/archive/%2e%2e/settings.json", "/archive/sounds/a%00.mp3"):
        ((status, body, _),) = run([("GET", raw, {})])
        assert status == 404 and b"CANARY" not in body and body != b"{}", raw
