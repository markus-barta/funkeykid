"""Archiving everything unused in one step, and its undo (FUNK-137): what stays, and that nothing is lost."""
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

import server  # noqa: E402

OLD = time.time() - 7200


@pytest.fixture
def data(monkeypatch, tmp_path):
    d = tmp_path / "data"
    for sub in ("sounds", "images", "ai-generated/sounds"):
        (d / sub).mkdir(parents=True)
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
    monkeypatch.setattr(server, "_refs_seen", None)
    monkeypatch.setattr(server, "_refs_left", {})
    monkeypatch.setattr(server, "_forgotten_open", set())
    monkeypatch.setattr(server, "_heard", None)
    monkeypatch.setattr(server, "_pressed_at", float("-inf"))
    monkeypatch.setattr(server, "_sequences", {})
    return d


def call(*requests):
    async def go():
        out = []
        async with TestClient(TestServer(server.create_app())) as c:
            for path, body in requests:
                if isinstance(body, (bytes, str)):
                    r = await c.post(path, data=body, headers={"Content-Type": "application/json"})
                else:
                    r = await c.post(path, json=body)
                out.append((r.status, json.loads(await r.read())))
        return out
    return asyncio.run(go())


def many(names, kind="sound", **kw):
    return call(("/api/archive/many", {"type": kind, "filenames": names, **kw}))[0]


def back(files, kind="sound"):
    return call(("/api/archive/restore/many", {"type": kind, "files": files}))[0]


def put(d, name, content=None, age=7200, folder="sounds"):
    p = d / folder / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content if content is not None else name.encode())
    os.utime(p, (time.time() - age, time.time() - age))
    return p


def files(d, folder):
    return sorted(os.listdir(d / folder)) if (d / folder).exists() else []


def test_all_of_them_go_and_come_back(data):
    for n in ("a.mp3", "b.wav", "c.ogg"):
        put(data, n)
    st, r = many(["a.mp3", "b.wav", "c.ogg", "a.mp3"])
    assert (st, r["n"], r["kept"], r["error"]) == (200, 3, {}, "")
    assert files(data, "sounds") == [] and files(data, "archive/sounds") == ["a.mp3", "b.wav", "c.ogg"]
    assert [a["file"] for a in r["archived"]] == ["a.mp3", "b.wav", "c.ogg"]
    st, u = back(r["archived"])
    assert (st, u["n"], u["renamed"], u["failed"], u["error"]) == (200, 3, 0, 0, "")
    assert files(data, "sounds") == ["a.mp3", "b.wav", "c.ogg"] and files(data, "archive/sounds") == []
    assert (data / "sounds/b.wav").read_bytes() == b"b.wav"


def test_dry_moves_nothing_and_counts_the_same(data):
    put(data, "a.mp3"), put(data, "b.mp3", age=10)
    st, r = many(["a.mp3", "b.mp3", "gone.mp3"], dry=True)
    assert (st, r["n"], r["kept"], r["archived"], r["would"]) == (200, 1, {"new": 1, "gone": 1}, [], ["a.mp3"])
    assert files(data, "sounds") == ["a.mp3", "b.mp3"] and files(data, "archive/sounds") == []
    assert many(["a.mp3", "b.mp3", "gone.mp3"])[1]["kept"] == {"new": 1, "gone": 1}


def test_only_a_real_true_is_dry(data):
    put(data, "a.mp3")
    assert many(["a.mp3"], dry="true")[1]["n"] == 1 and files(data, "archive/sounds") == ["a.mp3"]


def test_pictures(data):
    put(data, "a.png", folder="images"), put(data, "a.png", folder="sounds")
    assert many(["a.png"], "image")[1]["n"] == 1
    assert files(data, "images") == [] and files(data, "sounds") == ["a.png"] and files(data, "archive/images") == ["a.png"]


def test_what_a_set_a_number_or_a_key_uses_stays(data):
    server.settings["sets"] = {"s": {"letters": {"A": {"entries": [{"id": "1", "word": "Affe", "image": "", "tracks": {"DE": {"file": "word.mp3"}}}]}},
                                     "numbers": {"1": {"tracks": {"FX": {"file": "num.mp3"}}}}}}
    server.settings["keymaps"] = {"p": {"ESC": {"action": "sound", "file": "key.mp3"}}}
    for n in ("word.mp3", "num.mp3", "key.mp3", "free.mp3"):
        put(data, n)
    st, r = many(["word.mp3", "num.mp3", "key.mp3", "free.mp3"])
    assert (r["n"], r["kept"]) == (1, {"used": 3}) and files(data, "sounds") == ["key.mp3", "num.mp3", "word.mp3"]


def test_what_an_earlier_state_needs_stays(data, monkeypatch):
    monkeypatch.setattr(server.set_backups, "names", lambda: {"then.mp3"})
    put(data, "then.mp3"), put(data, "a.mp3")
    assert many(["then.mp3", "a.mp3"])[1]["kept"] == {"state": 1} and files(data, "sounds") == ["then.mp3"]


def test_unreadable_earlier_states_refuse_all(data, monkeypatch):
    monkeypatch.setattr(server.set_backups, "names", lambda: None)
    put(data, "a.mp3")
    st, r = many(["a.mp3"])
    assert st == 409 and "früheren Stände" in r["error"] and files(data, "sounds") == ["a.mp3"]


@pytest.mark.parametrize("age,stays", [(0, True), (3500, True), (3700, False), (-500, True)])
def test_a_new_file_stays(data, age, stays):
    put(data, "a.mp3", age=age)
    assert many(["a.mp3"])[1]["kept"] == ({"new": 1} if stays else {})


@pytest.mark.parametrize("job,stays", [
    ({"status": "generating"}, True), ({"status": "queued"}, True),
    ({"status": "done", "target": {"letter": "A"}}, True), ({"status": "done", "held_target": {"letter": "A"}}, True),
    ({"status": "done", "target": {"letter": "A"}, "applied": True}, False), ({"status": "done", "target": None}, False), ({"status": "done"}, False)])
def test_a_job_that_runs_or_waits_for_review_keeps_its_file(data, job, stays):
    put(data, "a.mp3")
    server.gen_jobs["j"] = {"id": "j", "filename": "a.mp3", **job}
    assert many(["a.mp3"])[1]["kept"] == ({"job": 1} if stays else {})


def test_not_while_a_set_is_imported(data, monkeypatch):
    monkeypatch.setattr(server, "_committing", {"t": "x.zip"})
    put(data, "a.mp3"), put(data, "a.png", folder="images")
    assert many(["a.mp3"])[0] == 409 and many(["a.png"], "image")[0] == 409 and many(["a.mp3"], dry=True)[0] == 409
    assert files(data, "sounds") == ["a.mp3"]


def test_not_while_a_set_is_uploaded_or_a_quiz_runs(data, monkeypatch):
    put(data, "a.mp3")
    monkeypatch.setattr(server, "_uploading", {"t": 5})
    assert many(["a.mp3"])[0] == 409
    monkeypatch.setattr(server, "_uploading", {})

    class Quiz:
        active = True
    monkeypatch.setattr(server, "quiz_engine", Quiz())
    st, r = many(["a.mp3"])
    assert st == 409 and "Quiz" in r["error"] and files(data, "sounds") == ["a.mp3"]


def test_not_right_after_a_key(data, monkeypatch):
    monkeypatch.setattr(server, "startup_time", 0)
    monkeypatch.setattr(server, "_run_keymap_action", lambda *a: None)
    monkeypatch.setattr(server, "_handle_builtin", lambda *a: None)
    put(data, "a.mp3")
    server.handle_key("F9", virtual=True)
    st, r = many(["a.mp3"])
    assert st == 409 and "gespielt" in r["error"] and files(data, "sounds") == ["a.mp3"]
    now = time.monotonic()
    monkeypatch.setattr(server.time, "monotonic", lambda: now + server.PLAYING_S + 1)
    assert many(["a.mp3"])[1]["n"] == 1


def test_what_a_previewed_import_needs_stays(data, monkeypatch):
    put(data, "local.mp3"), put(data, "a.mp3")
    monkeypatch.setattr(server, "set_imports", {"t": {"path": "x.zip", "created": time.time(), "members": {}, "set":
                        {"letters": {"A": {"entries": [{"tracks": {"DE": {"file": "local.mp3"}}}]}}, "numbers": {}}}})
    r = many(["local.mp3", "a.mp3"])[1]
    assert (r["n"], r["kept"]) == (1, {"import": 1}) and files(data, "sounds") == ["local.mp3"]


def entry(file):
    return {"s": {"name": "S", "letters": {"A": {"entries": [{"id": "e1", "word": "Affe", "image": "", "tracks": {"DE": {"file": file, "enabled": True}}}]}}}}


def test_what_was_in_use_until_now_stays_for_the_undo(data, monkeypatch):
    """The editor's "Rückgängig" puts the old name back without asking whether the file is there."""
    server.settings["sets"] = entry("was.mp3")
    put(data, "was.mp3"), put(data, "a.mp3")
    call(("/api/archive/many", {"type": "sound", "filenames": ["x.mp3"]}))       # any request that writes: what is used is known
    server.settings["sets"] = entry("other.mp3")
    r = many(["was.mp3", "a.mp3"])[1]
    assert (r["n"], r["kept"]) == (1, {"left": 1}) and files(data, "sounds") == ["was.mp3"]
    now = time.monotonic()
    monkeypatch.setattr(server.time, "monotonic", lambda: now + server.ARCHIVE_LEFT_S + 1)
    assert many(["was.mp3"])[1]["n"] == 1


def test_what_came_back_is_used_again(data):
    server.settings["sets"] = entry("was.mp3")
    put(data, "was.mp3")
    server._note_refs()
    server.settings["sets"] = entry("")
    server._note_refs()
    assert "was.mp3" in server._refs_left
    server.settings["sets"] = entry("was.mp3")
    server._note_refs()
    assert server._refs_left == {} and many(["was.mp3"])[1]["kept"] == {"used": 1}


def test_a_real_request_that_takes_a_file_off_is_noted(data, monkeypatch):
    monkeypatch.setattr(server, "save_settings", lambda *a, **k: None)
    server.settings["sets"] = entry("was.mp3")
    put(data, "was.mp3")

    async def go():
        async with TestClient(TestServer(server.create_app())) as c:
            r = await c.delete("/api/sets/s/letters/A/entries/id/e1")
            return r.status
    assert asyncio.run(go()) == 200 and "was.mp3" in server._refs_left
    assert many(["was.mp3"])[1]["kept"] == {"left": 1}


def test_sounds_not_while_they_are_levelled_pictures_yes(data):
    put(data, "a.mp3"), put(data, "a.png", folder="images")
    assert server._normalize_all_lock.acquire(blocking=False)
    try:
        assert many(["a.mp3"])[0] == 409 and many(["a.png"], "image")[0] == 200
    finally:
        server._normalize_all_lock.release()


def test_an_import_that_starts_meanwhile_stops_the_rest(data, monkeypatch):
    names = [f"f{i:02}.mp3" for i in range(45)]
    for n in names:
        put(data, n)
    real, seen = server._archive_not_now, []

    def look(file_type):
        seen.append(1)
        if len(seen) == 2:
            monkeypatch.setattr(server, "_committing", {"t": "x.zip"})
        real(file_type)
    monkeypatch.setattr(server, "_archive_not_now", look)
    st, r = many(names)
    assert st == 200 and r["n"] == 20 and r["kept"] == {"failed": 25} and "importiert" in r["error"]
    assert len(files(data, "sounds")) == 25 and len(files(data, "archive/sounds")) == 20


def test_a_file_that_gets_used_meanwhile_stays(data, monkeypatch):
    """The sets are looked at again after every few files, with no pause in between."""
    names = [f"f{i:02}.mp3" for i in range(25)]
    for n in names:
        put(data, n)
    real = server._archive_one

    def one(file_type, name):
        if name == "f05.mp3":
            server.settings["sets"] = {"s": {"letters": {"A": {"entries": [{"tracks": {"DE": {"file": "f22.mp3"}}}]}}}}
        return real(file_type, name)
    monkeypatch.setattr(server, "_archive_one", one)
    r = many(names)[1]
    assert r["n"] == 24 and r["kept"] == {"used": 1} and files(data, "sounds") == ["f22.mp3"]


def test_a_full_disk_stops_and_is_told(data, monkeypatch):
    for n in ("a.mp3", "b.mp3", "c.mp3"):
        put(data, n)
    real = server._archive_one

    def one(file_type, name):
        if name != "a.mp3":
            raise server._ArchiveError(507, "Archivieren fehlgeschlagen")
        return real(file_type, name)
    monkeypatch.setattr(server, "_archive_one", one)
    st, r = many(["a.mp3", "b.mp3", "c.mp3"])
    assert (st, r["n"], r["kept"], r["error"]) == (200, 1, {"failed": 2}, "Archivieren fehlgeschlagen")
    assert files(data, "sounds") == ["b.mp3", "c.mp3"]


def test_a_bad_name_or_a_link_does_not_stop_the_others(data, tmp_path):
    put(data, "a.mp3")
    (tmp_path / "secret.mp3").write_text("SECRET-CANARY")
    os.symlink(tmp_path / "secret.mp3", data / "sounds" / "link.mp3")
    st, r = many(["../../secret.mp3", ".hidden.mp3", "x" * 300 + ".mp3", "link.mp3", "a\x00b.mp3", "a.mp3"])
    assert st == 200 and r["n"] == 1 and [a["file"] for a in r["archived"]] == ["a.mp3"]
    assert (tmp_path / "secret.mp3").read_text() == "SECRET-CANARY" and sum(r["kept"].values()) == 5


def test_an_older_file_in_the_archive_is_not_lost_and_undo_takes_the_new_one(data):
    put(data, "a.mp3", b"older", folder="archive/sounds")
    put(data, "a.mp3", b"newer")
    r = many(["a.mp3"])[1]
    assert files(data, "archive/sounds") == ["a.mp3", "a~1.mp3"]
    assert back(r["archived"])[1]["n"] == 1
    assert (data / "sounds/a.mp3").read_bytes() == b"newer" and (data / "archive/sounds/a~1.mp3").read_bytes() == b"older"


def test_undo_takes_only_the_file_it_archived(data):
    put(data, "a.mp3", b"first")
    r = many(["a.mp3"])[1]
    put(data, "a.mp3", b"second")
    many(["a.mp3"])                                  # the first one is a~1.mp3 now
    st, u = back(r["archived"])
    assert st == 404 and "noch im Archiv" in u["error"] and files(data, "sounds") == []
    assert (data / "archive/sounds/a.mp3").read_bytes() == b"second"


def test_undo_gives_another_name_if_that_one_is_taken(data):
    put(data, "a.mp3", b"first"), put(data, "b.mp3")
    r = many(["a.mp3", "b.mp3"])[1]
    put(data, "a.mp3", b"second")
    st, u = back(r["archived"])
    assert (st, u["n"], u["renamed"], u["failed"]) == (200, 2, 1, 0)
    assert (data / "sounds/a.mp3").read_bytes() == b"second" and (data / "sounds/a-2.mp3").read_bytes() == b"first"


def test_undo_goes_on_after_a_file_that_is_gone(data):
    put(data, "a.mp3"), put(data, "b.mp3")
    r = many(["a.mp3", "b.mp3"])[1]
    os.unlink(data / "archive/sounds/a.mp3")
    st, u = back(r["archived"])
    assert (st, u["n"], u["failed"]) == (200, 1, 1) and "a.mp3" in u["error"] and files(data, "sounds") == ["b.mp3"]


def test_undo_not_while_a_set_is_imported(data, monkeypatch):
    put(data, "a.mp3")
    r = many(["a.mp3"])[1]
    monkeypatch.setattr(server, "_committing", {"t": "x.zip"})
    st, u = back(r["archived"])
    assert st == 409 and "importiert" in u["error"] and files(data, "archive/sounds") == ["a.mp3"]


def test_undone_files_can_be_archived_again_at_once(data):
    put(data, "a.mp3")
    back(many(["a.mp3"])[1]["archived"])
    assert many(["a.mp3"])[1]["n"] == 1


@pytest.mark.parametrize("body", [b"", b"{", b"null", b"[]", b"3", {}, {"type": "sound"}, {"type": "x", "filenames": ["a.mp3"]},
                                  {"type": ["sound"], "filenames": ["a.mp3"]}, {"type": "sound", "filenames": []},
                                  {"type": "sound", "filenames": "a.mp3"}, {"type": "sound", "filenames": [1]},
                                  {"type": "sound", "filenames": [None, "a.mp3"]}, {"type": "sound", "filenames": {"a.mp3": 1}}])
def test_an_unreadable_wish_moves_nothing(data, body):
    put(data, "a.mp3")
    ((st, r),) = call(("/api/archive/many", body))
    assert st == 400 and r["error"] and files(data, "sounds") == ["a.mp3"] and files(data, "archive/sounds") == []


def test_a_reviewed_file_stays_until_it_is_on_its_word(data):
    """"Neue übernehmen" detaches the job first and puts the file on the word then."""
    put(data, "cand.mp3")
    server.gen_jobs["j"] = {"id": "j", "filename": "cand.mp3", "status": "done", "target": {"letter": "A"}}
    (st, _), (_, r) = call(("/api/jobs/j/detach", {}), ("/api/archive/many", {"type": "sound", "filenames": ["cand.mp3"]}))
    assert st == 200 and r["kept"] == {"left": 1} and files(data, "sounds") == ["cand.mp3"]


def test_a_forgotten_job_still_keeps_the_file_to_review(data, monkeypatch):
    monkeypatch.setattr(server, "GEN_JOBS_KEEP", 2)
    put(data, "cand.mp3"), put(data, "done.mp3")
    server._register_job({"id": "a", "filename": "cand.mp3", "status": "done", "finished": 1, "target": {"letter": "A"}})
    server._register_job({"id": "b", "filename": "done.mp3", "status": "done", "finished": 2, "target": {"letter": "A"}, "applied": True})
    for i in range(3):
        server._register_job({"id": f"n{i}", "filename": f"n{i}.mp3", "status": "done", "finished": 3 + i, "target": None})
    assert set(server.gen_jobs) == {"n1", "n2"}
    r = many(["cand.mp3", "done.mp3"])[1]
    assert (r["n"], r["kept"]) == (1, {"job": 1}) and files(data, "sounds") == ["cand.mp3"]


def test_an_undo_can_be_tried_again_for_the_rest(data, monkeypatch):
    names = [f"f{i:02}.mp3" for i in range(45)]
    for n in names:
        put(data, n)
    r = many(names)[1]
    real, seen = server._archive_not_now, []

    def look(file_type):
        seen.append(1)
        if len(seen) == 21:
            monkeypatch.setattr(server, "_committing", {"t": "x.zip"})
        real(file_type)
    monkeypatch.setattr(server, "_archive_not_now", look)
    st, u = back(r["archived"])
    assert (st, u["n"], u["failed"], len(u["rest"])) == (200, 20, 25, 25) and "importiert" in u["error"]
    monkeypatch.setattr(server, "_committing", {})
    st, u = back(u["rest"])
    assert (st, u["n"], u["failed"], u["rest"]) == (200, 25, 0, []) and files(data, "sounds") == names


def one(method, path, body):
    async def go():
        async with TestClient(TestServer(server.create_app())) as c:
            r = await c.request(method, path, json=body)
            return r.status, json.loads(await r.read())
    return asyncio.run(go())


UNDOS = [("PATCH", "/api/sets/s/letters/A/entries/e1", {"tracks": {"DE": {"file": "was.mp3", "enabled": True}}}, "sounds"),
         ("PATCH", "/api/sets/s/letters/A/entries/e1", {"image": "was.png"}, "images"),
         ("POST", "/api/sets/s/letters/A/entries", {"id": "e2xxxxxx", "index": 0, "word": "Bär", "image": "was.png"}, "images"),
         ("PATCH", f"/api/sets/s/numbers/1/entries/{server.NUMBER_ENTRY_ID}", {"tracks": {"DE": {"file": "was.mp3", "enabled": True}}}, "sounds"),
         ("POST", "/api/sets/s/numbers/1/backgrounds", {"image": "was.png", "index": 0}, "images")]


def undo_data(data, folder, monkeypatch):
    monkeypatch.setattr(server, "save_settings", lambda *a, **k: None)
    server.settings["sets"] = entry("")
    server.settings["sets"]["s"]["numbers"] = {"1": {"word": "Eins", "tracks": {}, "backgrounds": []}}
    name = "was.mp3" if folder == "sounds" else "was.png"
    put(data, name, b"mine", folder="archive/" + folder)
    return name


@pytest.mark.parametrize("method,path,body,folder", UNDOS)
def test_the_editors_undo_brings_an_archived_file_back(data, monkeypatch, method, path, body, folder):
    """However late it arrives (a browser that was offline): the word never points at a file in the archive."""
    name = undo_data(data, folder, monkeypatch)
    st, _ = one(method, path, {**body, "restore": True})
    assert st == 200 and (data / folder / name).read_bytes() == b"mine" and files(data, "archive/" + folder) == []
    assert name in server._referenced_names()


@pytest.mark.parametrize("method,path,body,folder", UNDOS)
def test_an_undo_sent_twice_is_the_same(data, monkeypatch, method, path, body, folder):
    name = undo_data(data, folder, monkeypatch)
    if "tracks" in body:
        body = {"tracks": {k: body["tracks"]["DE"] for k in ("DE", "EN")}}          # one sound on two tracks
    for _ in range(2):              # its answer got lost: the page sends it again
        assert one(method, path, {**body, "restore": True})[0] == 200
    assert files(data, folder) == [name] and name in server._referenced_names()


@pytest.mark.parametrize("heard,kind,stays", [(("key", "ESC", {"action": "imgsound", "file": "a.mp3", "image": "a.png"}), "sound", True),
                                              (("key", "ESC", {"action": "imgsound", "file": "a.mp3", "image": "a.png"}), "image", True),
                                              (("random", "/data/sounds/a.mp3"), "sound", True), (("word", "A", "e1", 0), "sound", False), (None, "sound", False)])
def test_what_nochmal_would_play_stays(data, monkeypatch, heard, kind, stays):
    monkeypatch.setattr(server, "_heard", heard)
    name = "a.mp3" if kind == "sound" else "a.png"
    put(data, name, folder=kind + "s")
    assert many([name], kind)[1]["kept"] == ({"left": 1} if stays else {})


def test_what_a_sequence_still_has_to_play_stays(data, monkeypatch):
    import threading
    go, ended = threading.Event(), threading.Event()

    class Proc:
        def wait(self):
            go.wait(5)

        def terminate(self):
            pass
    starting = []
    monkeypatch.setattr(server.subprocess, "run", lambda *a, **k: starting.extend(server._sequences.values()))
    monkeypatch.setattr(server.subprocess, "Popen", lambda *a, **k: Proc())
    put(data, "one.mp3"), put(data, "two.mp3"), put(data, "three.mp3")
    server.play_sound_sequence([(str(data / "sounds/one.mp3"), 100), str(data / "sounds/two.mp3")], gap_ms=0, on_done=ended.set)
    try:
        r = many(["one.mp3", "two.mp3", "three.mp3"])[1]
        assert (r["n"], r["kept"]) == (1, {"left": 2}) and files(data, "sounds") == ["one.mp3", "two.mp3"]
    finally:
        go.set()
    assert ended.wait(5) and server._sequences == {}
    assert [os.path.basename(p) for p in starting[0]] == ["one.mp3", "two.mp3"]         # while it starts, too
    assert many(["one.mp3", "two.mp3"])[1]["n"] == 2


def test_a_sequence_that_does_not_start_holds_nothing(data, monkeypatch):
    server.play_sound_sequence([])
    assert server._sequences == {}

    class NoThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")
    monkeypatch.setattr(server.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(server.threading, "Thread", NoThread)
    with pytest.raises(RuntimeError):
        server.play_sound_sequence(["x.mp3"])
    assert server._sequences == {}


@pytest.mark.parametrize("kind,folders", [("sound", "SOUND_DIRS"), ("image", "IMAGE_DIRS")])
def test_the_name_of_an_archived_file_is_not_given_to_another(data, kind, folders):
    """So a late undo, or "Zurückholen", gets its own file and no other one."""
    ext = "mp3" if kind == "sound" else "png"
    put(data, f"was.{ext}", folder=f"{kind}s")
    many([f"was.{ext}"], kind)
    for want in (None, f"was.{ext}"):
        assert server._claim_media_name(want, "was", ext, getattr(server, folders)) == f"was-2.{ext}"
        server._issued_media_names.clear()


@pytest.mark.parametrize("method,path,body,folder", UNDOS)
def test_an_undo_waits_while_a_set_is_imported(data, monkeypatch, method, path, body, folder):
    name = undo_data(data, folder, monkeypatch)
    monkeypatch.setattr(server, "_committing", {"t": "x.zip"})
    before = json.dumps(server.settings["sets"])
    st, r = one(method, path, {**body, "restore": True})
    assert st == 503 and "importiert" in r["error"] and files(data, "archive/" + folder) == [name]
    assert name not in server._referenced_names() and json.loads(before)["s"]["letters"] == server.settings["sets"]["s"]["letters"]


@pytest.mark.parametrize("method,path,body,folder", UNDOS)
def test_an_undo_of_a_file_that_is_nowhere_is_as_before(data, monkeypatch, method, path, body, folder):
    name = undo_data(data, folder, monkeypatch)
    os.unlink(data / "archive" / folder / name)
    assert one(method, path, {**body, "restore": True})[0] == 200 and name in server._referenced_names()


@pytest.mark.parametrize("method,path,body,folder", UNDOS)
def test_only_an_undo_brings_back(data, monkeypatch, method, path, body, folder):
    name = undo_data(data, folder, monkeypatch)
    assert one(method, path, body)[0] == 400 and files(data, "archive/" + folder) == [name]


def test_a_file_that_came_in_without_a_request_is_noted_when_it_leaves(data, monkeypatch):
    """A fill run put it on the word (no request), the page takes it off: its undo may want it back."""
    monkeypatch.setattr(server, "save_settings", lambda *a, **k: None)
    server.settings["sets"] = entry("")
    put(data, "fill.mp3")
    many(["x.mp3"])
    server.settings["sets"]["s"]["letters"]["A"]["entries"][0]["tracks"]["DE"]["file"] = "fill.mp3"

    async def go():
        async with TestClient(TestServer(server.create_app())) as c:
            return (await c.delete("/api/sets/s/letters/A/entries/id/e1")).status
    assert asyncio.run(go()) == 200
    assert many(["fill.mp3"])[1]["kept"] == {"left": 1}


def test_the_largest_batch_can_be_undone(data):
    names = [f"{i:04}" + "ä" * 120 + ".mp3" for i in range(server.ARCHIVE_MANY_MAX)]       # 248 bytes: a name may have 255
    for n in names:
        put(data, n)
    st, r = many(names)
    assert (st, r["n"]) == (200, len(names))
    st, u = call(("/api/archive/restore/many", json.dumps({"type": "sound", "files": r["archived"]}, ensure_ascii=False).encode()))[0]
    assert (st, u["n"]) == (200, len(names)) and len(files(data, "sounds")) == len(names)


def test_too_many(data):
    assert many([f"{i}.mp3" for i in range(server.ARCHIVE_MANY_MAX + 1)])[0] == 400


@pytest.mark.parametrize("body", [b"", b"null", {}, {"type": "sound", "files": []}, {"type": "sound", "files": ["a.mp3"]},
                                  {"type": "sound", "files": [{"name": "a.mp3"}]}, {"type": "sound", "files": [{"name": "a.mp3", "id": 5}]},
                                  {"type": "x", "files": [{"name": "a.mp3", "id": "5"}]}])
def test_an_unreadable_undo_moves_nothing(data, body):
    put(data, "a.mp3", folder="archive/sounds")
    ((st, r),) = call(("/api/archive/restore/many", body))
    assert st == 400 and r["error"] and files(data, "archive/sounds") == ["a.mp3"]


@pytest.mark.parametrize("name", ["../settings.json", "..%2fsettings.json", ".hidden", "a/b.mp3", "x.txt"])
def test_undo_reaches_nothing_outside(data, name):
    ((st, r),) = call(("/api/archive/restore/many", {"type": "sound", "files": [{"name": name, "id": "1"}]}))
    assert st in (404, 409) and r["error"] and (data / "settings.json").exists() and files(data, "sounds") == []


def test_others_are_answered_meanwhile(data, monkeypatch):
    names = [f"f{i:03}.mp3" for i in range(100)]
    for n in names:
        put(data, n)
    pauses, real = [], asyncio.sleep

    async def sleep(s, *a):
        if s == 0:
            pauses.append(1)
        return await real(s, *a)
    monkeypatch.setattr(server.asyncio, "sleep", sleep)
    assert many(names)[1]["n"] == 100
    assert len(pauses) >= 4


# ── The undo of archiving a word (FUNK-138) ──────────────────────────────────

WORD = "/api/sets/s/letters/A/entries/e1xxxxxx"


def word_data(data, monkeypatch):
    monkeypatch.setattr(server, "save_settings", lambda *a, **k: None)
    monkeypatch.setattr(server, "_entry_ops", {})
    server.settings["sets"] = {"s": {"name": "S", "letters": {"A": {"entries": [
        {"id": "e0xxxxxx", "word": "Ast", "image": "", "enabled": True, "tracks": {"DE": {"file": "shared.mp3"}}},
        {"id": "e1xxxxxx", "word": "Affe", "image": "affe.png", "enabled": False, "_imageDesc": "a monkey",
         "tracks": {"DE": {"file": "affe_de.mp3", "enabled": True, "prompt": "Affe!", "volume": 130}, "FX": {"file": "shared.mp3", "enabled": False, "prompt": "", "volume": 80}}},
        {"id": "e2xxxxxx", "word": "Apfel", "image": "", "enabled": True, "tracks": {}}]}}}}
    put(data, "affe.png", folder="images"), put(data, "affe_de.mp3"), put(data, "shared.mp3")
    return server.settings["sets"]["s"]["letters"]["A"]["entries"]


def test_an_archived_word_comes_back_as_it_was(data, monkeypatch):
    entries = word_data(data, monkeypatch)
    before = json.loads(json.dumps(entries))
    st, r = one("POST", WORD + "/archive", {"op": "op000001"})
    assert (st, r["index"], r["kept"], sorted(r["archived"])) == (200, 1, ["shared.mp3"], ["affe.png", "affe_de.mp3"])
    assert [e["id"] for e in entries] == ["e0xxxxxx", "e2xxxxxx"] and files(data, "sounds") == ["shared.mp3"]
    body = {k: r["entry"][k] for k in ("id", "word", "enabled", "image", "_imageDesc", "tracks")}
    st, _ = one("POST", "/api/sets/s/letters/A/entries", {**body, "index": r["index"], "restore": True})
    assert st == 200 and [e["id"] for e in entries] == ["e0xxxxxx", "e1xxxxxx", "e2xxxxxx"]
    assert files(data, "sounds") == ["affe_de.mp3", "shared.mp3"] and files(data, "images") == ["affe.png"]
    for k in ("word", "enabled", "image", "_imageDesc"):
        assert entries[1][k] == before[1][k]
    for k in ("DE", "FX"):
        assert entries[1]["tracks"][k] == before[1]["tracks"][k]
    assert files(data, "archive/sounds") == files(data, "archive/images") == []


def test_asked_again_the_archiving_tells_the_same_and_does_nothing(data, monkeypatch):
    entries = word_data(data, monkeypatch)
    first = one("POST", WORD + "/archive", {"op": "op000001"})
    put(data, "affe.png", b"another one", folder="images")
    assert one("POST", WORD + "/archive", {"op": "op000001"}) == first
    assert files(data, "images") == ["affe.png"] and len(entries) == 2
    for body in ({"op": "op000002"}, {}):              # another page's: the word is not there
        st, r = one("POST", WORD + "/archive", body)
        assert st == 404 and r["error_code"] == "entry_gone"


def test_an_op_belongs_to_its_word(data, monkeypatch):
    entries = word_data(data, monkeypatch)
    one("POST", WORD + "/archive", {"op": "op000001"})
    st, r = one("POST", "/api/sets/s/letters/A/entries/e2xxxxxx/archive", {"op": "op000001"})
    assert (st, r["entry"]["word"]) == (200, "Apfel") and [e["word"] for e in entries] == ["Ast"]


def test_only_so_many_answers_are_kept(data, monkeypatch):
    monkeypatch.setattr(server, "ENTRY_OPS_KEEP", 2)
    entries = word_data(data, monkeypatch)
    for i, e in enumerate(list(entries)):
        assert one("POST", f"/api/sets/s/letters/A/entries/{e['id']}/archive", {"op": f"op00000{i}"})[0] == 200
    assert [k[3] for k in server._entry_ops] == ["op000001", "op000002"]


@pytest.mark.parametrize("op", [5, "", "short", "x" * 41, ["op000001"], {"a": 1}])
def test_an_op_that_is_no_id_archives_nothing(data, monkeypatch, op):
    entries = word_data(data, monkeypatch)
    assert one("POST", WORD + "/archive", {"op": op})[0] == 400 and len(entries) == 3 and files(data, "archive/images") == []


def test_a_failed_archiving_is_not_remembered(data, monkeypatch):
    entries = word_data(data, monkeypatch)

    def fails(*a, **k):
        raise OSError("disk")
    monkeypatch.setattr(server, "save_settings", fails)
    assert one("POST", WORD + "/archive", {"op": "op000001"})[0] == 500 and len(entries) == 3
    monkeypatch.setattr(server, "save_settings", lambda *a, **k: None)
    assert one("POST", WORD + "/archive", {"op": "op000001"})[0] == 200 and len(entries) == 2


def reject(body):
    return one("PUT", "/api/blacklist/A", body)


@pytest.fixture
def rejects(data, monkeypatch):
    word_data(data, monkeypatch)
    monkeypatch.setattr(server, "_blacklist_ops", {})
    monkeypatch.setattr(server, "_blacklist_by", {})

    def call(body):
        st, r = reject(body)
        assert st == 200
        return r["words"]
    return call


def test_an_undo_takes_back_its_own_rejection(rejects):
    assert rejects({"add": "Affe", "op": "op-add-1"}) == ["Affe"]
    assert rejects({"remove": "Affe", "op": "op-undo1", "if_op": "op-add-1"}) == []
    assert server._blacklist_by == {}


def test_an_undo_leaves_a_rejection_that_was_there(rejects):
    assert rejects({"add": "Affe"}) == ["Affe"]                             # another page
    assert rejects({"add": "Affe", "op": "op-add-1"}) == ["Affe"]
    assert rejects({"remove": "Affe", "op": "op-undo1", "if_op": "op-add-1"}) == ["Affe"]


@pytest.mark.parametrize("theirs", [{"add": "Affe", "op": "op-theirs"}, {"add": "Affe"}])
def test_an_undo_leaves_a_newer_rejection(rejects, theirs):
    rejects({"add": "Affe", "op": "op-add-1"})
    rejects({"remove": "Affe"})                                             # another page allows it and rejects it again
    rejects(theirs)
    assert rejects({"remove": "Affe", "op": "op-undo1", "if_op": "op-add-1"}) == ["Affe"]


def test_a_request_that_was_done_is_not_done_again(rejects):
    rejects({"add": "Affe", "op": "op-add-1"})
    rejects({"remove": "Affe", "op": "op-undo1", "if_op": "op-add-1"})      # its answer gets lost
    rejects({"add": "Affe", "op": "op-theirs"})
    assert rejects({"remove": "Affe", "op": "op-undo1", "if_op": "op-add-1"}) == ["Affe"]
    rejects({"remove": "Affe"})
    assert rejects({"add": "Affe", "op": "op-add-1"}) == []


def test_allowing_a_word_by_hand_needs_no_op(rejects):
    rejects({"add": "Affe", "op": "op-add-1"})
    assert rejects({"remove": "Affe", "op": "op-hand1"}) == [] and server._blacklist_by == {}


def test_a_whole_list_forgets_whose_the_words_were(rejects):
    rejects({"add": "Affe", "op": "op-add-1"})
    rejects({"words": ["Apfel"]}), rejects({"words": ["Affe"]})
    assert rejects({"remove": "Affe", "op": "op-undo1", "if_op": "op-add-1"}) == ["Affe"]


def test_an_op_belongs_to_its_letter(rejects):
    rejects({"add": "Affe", "op": "op-add-1"})
    assert one("PUT", "/api/blacklist/B", {"add": "Ball", "op": "op-add-1"})[1]["words"] == ["Ball"]


def test_a_rejection_that_was_not_saved_is_tried_again(rejects, monkeypatch):
    def fails(*a, **k):
        raise OSError("disk")
    monkeypatch.setattr(server, "save_settings", fails)
    assert reject({"add": "Affe", "op": "op-add-1"})[0] == 500
    assert server._blacklist_ops == {} and server._blacklist_by == {}
    monkeypatch.setattr(server, "save_settings", lambda *a, **k: None)
    assert rejects({"add": "Affe", "op": "op-add-1"}) == ["Affe"]


@pytest.mark.parametrize("bad", [5, "", "short", "x" * 41, ["op000001"]])
@pytest.mark.parametrize("body", [{"add": "Affe"}, {"remove": "Aal"}])
@pytest.mark.parametrize("key", ["op", "if_op"])
def test_a_rejection_with_a_bad_op_changes_nothing(rejects, body, key, bad):
    server.settings["blacklist"] = {"A": ["Aal"]}
    assert reject({**body, key: bad})[0] == 400 and server.settings["blacklist"] == {"A": ["Aal"]}


def test_only_an_allowing_can_be_an_undo(rejects):
    assert reject({"add": "Affe", "if_op": "op-add-1"})[0] == 400


def test_a_full_list_says_what_it_has(rejects, monkeypatch):
    monkeypatch.setattr(server, "BLACKLIST_MAX", 1)
    rejects({"add": "Affe"})
    st, r = reject({"add": "Aal", "op": "op-add-1"})
    assert st == 400 and r["words"] == ["Affe"] and server._blacklist_ops == {}


def test_only_so_many_rejections_are_remembered(rejects, monkeypatch):
    monkeypatch.setattr(server, "BLACKLIST_OPS_KEEP", 2)
    for i in range(4):
        rejects({"add": f"Wort{i}", "op": f"op00000{i}"})
    assert list(server._blacklist_ops) == [("A", "op000002"), ("A", "op000003")]


def test_a_rejection_whose_save_is_uncertain_is_its_own_all_the_same(rejects, monkeypatch):
    def unsure(*a, **k):
        raise server._SaveUncertain("disk")
    monkeypatch.setattr(server, "save_settings", unsure)
    assert reject({"add": "Affe", "op": "op-add-1"})[0] == 500 and server.settings["blacklist"] == {"A": ["Affe"]}
    monkeypatch.setattr(server, "save_settings", lambda *a, **k: None)
    assert rejects({"add": "Affe", "op": "op-add-1"}) == ["Affe"]
    assert rejects({"remove": "Affe", "op": "op-undo1", "if_op": "op-add-1"}) == []


def test_an_undo_that_was_done_does_not_undo_a_newer_archiving(data, monkeypatch):
    entries = word_data(data, monkeypatch)
    r = one("POST", WORD + "/archive", {"op": "op000001"})[1]
    back = {**{k: r["entry"][k] for k in ("id", "word", "enabled", "image", "_imageDesc", "tracks")}, "index": 1, "restore": True, "op": "op-undo1"}
    first = one("POST", "/api/sets/s/letters/A/entries", back)
    assert first[0] == 200 and len(entries) == 3                                    # its answer gets lost
    assert one("POST", WORD + "/archive", {"op": "op000002"})[0] == 200             # another page archives it again
    assert one("POST", "/api/sets/s/letters/A/entries", back) == first
    assert len(entries) == 2 and files(data, "archive/images") == ["affe.png"]


def test_an_add_that_was_done_is_not_done_again_after_a_removal(data, monkeypatch):
    entries = word_data(data, monkeypatch)
    new = {"id": "e9xxxxxx", "word": "Ameise", "op": "op-add-1"}
    assert one("POST", "/api/sets/s/letters/A/entries", new)[0] == 200
    assert one("DELETE", "/api/sets/s/letters/A/entries/id/e9xxxxxx", None)[0] == 200
    assert one("POST", "/api/sets/s/letters/A/entries", new)[0] == 200 and len(entries) == 3
    assert one("POST", "/api/sets/s/letters/A/entries", {**new, "op": "op-add-2"})[0] == 200 and len(entries) == 4


def test_an_add_that_was_done_is_told_so_also_when_its_file_went_since(data, monkeypatch):
    entries = word_data(data, monkeypatch)
    put(data, "ameise.png", folder="images")
    new = {"id": "e9xxxxxx", "word": "Ameise", "image": "ameise.png", "op": "op-add-1"}
    first = one("POST", "/api/sets/s/letters/A/entries", new)
    assert first[0] == 200 and one("POST", "/api/sets/s/letters/A/entries/e9xxxxxx/archive", {"op": "op000009"})[0] == 200
    assert one("POST", "/api/sets/s/letters/A/entries", new) == first and len(entries) == 3


@pytest.mark.parametrize("op", [5, "", "short", "x" * 41, ["op000001"]])
def test_an_add_with_a_bad_op_adds_nothing(data, monkeypatch, op):
    entries = word_data(data, monkeypatch)
    assert one("POST", "/api/sets/s/letters/A/entries", {"word": "Ameise", "op": op})[0] == 400 and len(entries) == 3


def test_an_add_that_was_not_saved_is_tried_again(data, monkeypatch):
    entries = word_data(data, monkeypatch)

    def fails(*a, **k):
        raise OSError("disk")
    monkeypatch.setattr(server, "save_settings", fails)
    assert one("POST", "/api/sets/s/letters/A/entries", {"word": "Ameise", "op": "op-add-1"})[0] == 500 and len(entries) == 3
    monkeypatch.setattr(server, "save_settings", lambda *a, **k: None)
    assert one("POST", "/api/sets/s/letters/A/entries", {"word": "Ameise", "op": "op-add-1"})[0] == 200 and len(entries) == 4
