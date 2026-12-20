"""FUNK-149: a voice memo from the phone (.m4a, also .aac, .webm, .opus) can be uploaded into a sound slot; it is
turned into an mp3 with ffmpeg, which reads it only with the demuxer of its ending (never a guess from the content).

These run the app's real upload route (server.create_app). The tests with real recordings need ffmpeg and are
skipped without it; the others replace ffmpeg.
"""
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

aiohttp = pytest.importorskip("aiohttp")
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

import server  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg not installed")
# how a phone or a browser records: container and codec, as ffmpeg makes them
RECORDERS = {"m4a": ["-c:a", "aac", "-f", "ipod"], "aac": ["-c:a", "aac", "-f", "adts"],
             "webm": ["-c:a", "libopus", "-f", "webm"], "opus": ["-c:a", "libopus", "-f", "ogg"]}


@pytest.fixture
def data(monkeypatch, tmp_path):
    d = tmp_path / "data"
    for sub in ("sounds", "images", "ai-generated/sounds"):
        (d / sub).mkdir(parents=True)
    (d / "sounds/b_ball.mp3").write_bytes(b"older")
    monkeypatch.setattr(server, "DATA_DIR", str(d))
    monkeypatch.setattr(server, "SOUNDS_DIR", str(d / "sounds"))
    monkeypatch.setattr(server, "IMAGES_DIR", str(d / "images"))
    monkeypatch.setattr(server, "AI_DIR", str(d / "ai-generated"))
    monkeypatch.setattr(server, "AI_SOUNDS_DIR", str(d / "ai-generated/sounds"))
    monkeypatch.setattr(server, "SOUND_DIRS", (str(d / "sounds"), str(d / "ai-generated/sounds")))
    monkeypatch.setattr(server, "settings", {"sets": {}})
    monkeypatch.setattr(server, "_issued_media_names", set())
    monkeypatch.setattr(server, "normalize_mp3", lambda src, dst, **kw: False)     # "Gleiche Lautheit" off
    return d


def upload(name, content):
    body = (f'--XyZ\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            'Content-Type: application/octet-stream\r\n\r\n').encode() + content + b"\r\n--XyZ--\r\n"

    async def go():
        async with TestClient(TestServer(server.create_app())) as c:
            r = await c.post("/api/sounds/upload", data=body, headers={"Content-Type": "multipart/form-data; boundary=XyZ"})
            return r.status, json.loads(await r.read())
    return asyncio.run(go())


def leftovers(d):
    st = d / ".staging"
    return sorted(os.listdir(st)) if st.exists() else []


def recording(tmp_path, ext):
    out = tmp_path / f"memo.{ext}"
    subprocess.run([FFMPEG, "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=1",
                    *RECORDERS[ext], str(out)], check=True)
    return out.read_bytes()


def is_mp3(path):
    """ffprobe calls it mp3 and ffmpeg decodes all of it without an error."""
    codec = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name",
                            "-of", "csv=p=0", str(path)], capture_output=True, text=True).stdout.strip()
    decoded = subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-"],
                             capture_output=True)
    return codec == "mp3" and decoded.returncode == 0 and not decoded.stderr


@needs_ffmpeg
@pytest.mark.parametrize("ext", sorted(RECORDERS))
def test_a_recording_becomes_a_playable_mp3_under_its_name(data, tmp_path, ext):
    status, out = upload(f"Oma.{ext}", recording(tmp_path, ext))
    assert status == 200, out
    assert out["file"] == "Oma.mp3" and out["normalized"] is False
    published = data / "sounds/Oma.mp3"
    assert is_mp3(published)
    assert (data / "ai-generated/sounds/Oma.mp3").read_bytes() == published.read_bytes()   # the reference: the mp3, not the m4a
    assert not list((data / "sounds").glob(f"*.{ext}")) and leftovers(data) == []


@needs_ffmpeg
def test_a_taken_name_gets_the_next_free_one(data, tmp_path):
    (data / "sounds/Oma.mp3").write_bytes(b"there")
    status, out = upload("Oma.m4a", recording(tmp_path, "m4a"))
    assert status == 200 and out["file"] == "Oma-2.mp3" and (data / "sounds/Oma.mp3").read_bytes() == b"there"


@needs_ffmpeg
def test_with_gleiche_lautheit_on_the_mp3_is_normalized_and_the_reference_stays_raw(data, tmp_path, monkeypatch):
    seen = []

    def norm(src, dst, **kw):
        seen.append(src.rpartition(".")[2])
        with open(dst, "wb") as f:
            f.write(b"ID3-normalized")
        return True
    monkeypatch.setattr(server, "normalize_mp3", norm)
    status, out = upload("Oma.m4a", recording(tmp_path, "m4a"))
    assert status == 200 and out["normalized"] is True and seen == ["mp3"]
    assert (data / "sounds/Oma.mp3").read_bytes() == b"ID3-normalized"
    assert is_mp3(data / "ai-generated/sounds/Oma.mp3") and leftovers(data) == []


@needs_ffmpeg
@pytest.mark.parametrize("content", [b"not a recording at all", b"",
                                     b"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nfile:///etc/hosts\n#EXT-X-ENDLIST\n",
                                     b"ffconcat version 1.0\nfile '/etc/hosts'\n"])
def test_what_is_no_recording_is_refused_and_leaves_nothing(data, content):
    """A playlist named .m4a must not make ffmpeg read another file: the m4a demuxer is forced."""
    status, out = upload("Oma.m4a", content)
    assert status == 415 and out["error"] == "Diese Aufnahme lässt sich nicht lesen. Ist es wirklich eine Tonaufnahme?"
    assert sorted(os.listdir(data / "sounds")) == ["b_ball.mp3"] and os.listdir(data / "ai-generated/sounds") == []
    assert leftovers(data) == []


def test_the_demuxer_comes_from_the_ending(data, monkeypatch):
    calls = []

    def run(argv, timeout):
        calls.append(argv)
        with open(argv[-1], "wb") as f:
            f.write(b"ID3" + b"\0" * 4000)                # an mp3 of a real recording's size
        return 0, b""
    monkeypatch.setattr(server, "_run_ffmpeg", run)
    for ext, demux in (("m4a", "mov"), ("aac", "aac"), ("webm", "matroska"), ("opus", "ogg")):
        status, out = upload(f"x.{ext}", b"whatever")
        assert status == 200
        argv = calls[-1]
        assert argv[argv.index("-i") - 2:argv.index("-i")] == ["-f", demux]
    assert leftovers(data) == []


def test_without_ffmpeg_a_recording_is_refused_but_an_mp3_still_works(data, monkeypatch):
    def run(argv, timeout):
        raise FileNotFoundError("ffmpeg")
    monkeypatch.setattr(server, "_run_ffmpeg", run)
    status, out = upload("Oma.m4a", b"whatever")
    assert status == 500 and out["error"].startswith("ffmpeg fehlt auf dem Server")
    assert sorted(os.listdir(data / "sounds")) == ["b_ball.mp3"] and leftovers(data) == []
    status, out = upload("Opa.mp3", b"ID3-mp3")
    assert status == 200 and out["file"] == "Opa.mp3"


def test_a_conversion_that_takes_too_long_is_refused(data, monkeypatch):
    def run(argv, timeout):
        raise subprocess.TimeoutExpired(argv, timeout)
    monkeypatch.setattr(server, "_run_ffmpeg", run)
    status, out = upload("Oma.webm", b"whatever")
    assert status == 415 and "zu lange" in out["error"] and leftovers(data) == []


def test_other_types_are_still_refused_and_the_message_names_the_new_ones(data):
    status, out = upload("Oma.flac", b"whatever")
    assert status == 400 and out["error"] == "Dateiname ungültig (erlaubt: mp3, wav, ogg, m4a, aac, webm, opus)"


def test_the_loudness_step_reads_with_the_demuxer_of_the_ending(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(server, "_normalize_enabled", lambda: True)

    def run(argv, timeout):
        calls.append(argv)
        return 0, b""
    monkeypatch.setattr(server, "_run_ffmpeg", run)
    for ext in ("mp3", "wav", "ogg"):
        server.normalize_mp3(str(tmp_path / f"in.{ext}"), str(tmp_path / "out.mp3"))
        argv = calls[-1]
        assert argv[argv.index("-i") - 2:argv.index("-i")] == ["-f", server.FFMPEG_DEMUXER[ext]]


def test_every_sound_upload_field_on_the_page_takes_the_servers_types():
    with open(os.path.join(ROOT, "static", "index.html"), encoding="utf-8") as f:
        page = f.read()
    inputs = re.findall(r'<input type="file"[^>]*>', page)
    sound_inputs = [i for i in inputs if "soundAccept" in i]
    assert len(sound_inputs) == 4                                   # word slots, digit slots, key map, Dateien
    assert all(".png" in i for i in inputs if i not in sound_inputs)    # every other file field is for pictures
    assert page.count(".mp3,.wav") == 1                             # the shared list only: no field has its own
    listed = re.search(r"soundAccept: '([^']+)'", page).group(1).split(",")
    assert listed == ["." + e for e in server.UPLOAD_EXTS["sound"] + server.UPLOAD_CONVERT["sound"]]


@needs_ffmpeg
def test_a_recording_that_is_too_long_is_refused(data, tmp_path):
    """A small Opus file can decode to hours: at most RECORDING_MAX_S + 1 s are decoded and written."""
    out = tmp_path / "long.opus"
    subprocess.run([FFMPEG, "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
                    "-t", str(server.RECORDING_MAX_S + 30), "-c:a", "libopus", "-b:a", "6k", "-f", "ogg", str(out)], check=True)
    status, body = upload("Oma.opus", out.read_bytes())
    assert status == 413 and body["error"] == "Die Aufnahme ist zu lang (höchstens 2 Minuten)."
    assert sorted(os.listdir(data / "sounds")) == ["b_ball.mp3"] and leftovers(data) == []


def test_ffmpegs_error_output_is_kept_short():
    code, err = server._run_ffmpeg([sys.executable, "-c", "import sys; sys.stderr.write('x' * 5_000_000); sys.exit(3)"], 30)
    assert code == 3 and err == b"x" * server.FFMPEG_ERR_KEEP


def test_a_hanging_ffmpeg_is_killed():
    import time
    t = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        server._run_ffmpeg([sys.executable, "-c", "import time; time.sleep(30)"], 0.3)
    assert time.monotonic() - t < 10


def test_a_storage_error_after_converting_leaves_nothing(data, monkeypatch):
    def run(argv, timeout):
        with open(argv[-1], "wb") as f:
            f.write(b"ID3" + b"\0" * 4000)                # an mp3 of a real recording's size
        return 0, b""
    monkeypatch.setattr(server, "_run_ffmpeg", run)
    real = os.path.getsize

    def getsize(p):
        if ".staging" in str(p) and str(p).endswith(".mp3"):
            raise OSError(5, "Input/output error")
        return real(p)
    monkeypatch.setattr(server.os.path, "getsize", getsize)
    status, out = upload("Oma.m4a", b"whatever")
    assert status == 507 and leftovers(data) == [] and sorted(os.listdir(data / "sounds")) == ["b_ball.mp3"]


def test_only_two_conversions_run_at_once(data, monkeypatch):
    monkeypatch.setattr(server, "_convert_slots", server.threading.BoundedSemaphore(2))
    assert server._convert_slots.acquire() and server._convert_slots.acquire()
    real = server._convert_slots.acquire
    monkeypatch.setattr(server._convert_slots, "acquire", lambda timeout=None: real(timeout=0.05))
    status, out = upload("Oma.m4a", b"whatever")
    assert status == 503 and "gleich nochmal" in out["error"] and leftovers(data) == []


@needs_ffmpeg
def test_squeezed_timestamps_do_not_get_round_the_length_limit(data, tmp_path):
    """150 s of sound whose timestamps claim 0.15 s: -t trusts them, -fs and the size check do not (gate round 2)."""
    out = tmp_path / "squeezed.webm"
    subprocess.run([FFMPEG, "-nostdin", "-loglevel", "quiet", "-f", "lavfi", "-i", "sine=frequency=330:duration=150",
                    "-af", "asetpts=PTS/1000", "-c:a", "libopus", "-f", "webm", str(out)], check=True)
    status, body = upload("Oma.webm", out.read_bytes())
    assert status == 413 and leftovers(data) == [] and sorted(os.listdir(data / "sounds")) == ["b_ball.mp3"]


def test_a_recording_without_sound_is_refused(data, monkeypatch):
    calls = []

    def run(argv, timeout):
        calls.append(argv)
        with open(argv[-1], "wb") as f:
            f.write(b"ID3" + b"\0" * 144)          # what ffmpeg writes for a file with no audio packets
        return 0, b""
    monkeypatch.setattr(server, "_run_ffmpeg", run)
    status, out = upload("Oma.m4a", b"whatever")
    assert status == 415 and out["error"] == "In dieser Aufnahme ist kein Ton."
    argv = calls[0]
    assert argv[argv.index("-abort_on") + 1] == "empty_output"
    assert int(argv[argv.index("-fs") + 1]) == server.RECORDING_MAX_BYTES + 1
    assert leftovers(data) == [] and sorted(os.listdir(data / "sounds")) == ["b_ball.mp3"]


def test_no_thread_for_its_output_still_ends_ffmpeg(monkeypatch):
    started = []
    real_popen = server.subprocess.Popen

    def popen(*a, **k):
        p = real_popen(*a, **k)
        started.append(p)
        return p

    class NoThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

        def is_alive(self):
            return False
    monkeypatch.setattr(server.subprocess, "Popen", popen)
    monkeypatch.setattr(server.threading, "Thread", NoThread)
    with pytest.raises(RuntimeError):
        server._run_ffmpeg([sys.executable, "-c", "import time; time.sleep(30)"], 30)
    assert started and started[0].returncode is not None and started[0].stderr.closed


def test_an_upload_that_cannot_be_converted_now_says_so(data, monkeypatch):
    def run(argv, timeout):
        raise RuntimeError("can't start new thread")
    monkeypatch.setattr(server, "_run_ffmpeg", run)
    status, out = upload("Oma.m4a", b"whatever")
    assert status == 503 and leftovers(data) == []


def test_any_other_failure_leaves_nothing_in_staging(data, monkeypatch):
    def broken(tmp, convert):
        raise ValueError("unexpected")
    monkeypatch.setattr(server, "_upload_sound_prepare", broken)
    status, out = upload("Oma.m4a", b"whatever")
    assert status == 500 and out["error"].startswith("Die Datei konnte nicht verarbeitet werden") and leftovers(data) == []


def test_an_upload_that_cannot_even_be_started_leaves_nothing(data, monkeypatch):
    """FUNK-150: the executor refuses the job (shut down): the staged upload goes, the page hears why."""
    def submit(fn, *args):
        raise RuntimeError("cannot schedule new futures after shutdown")
    monkeypatch.setattr(server, "_submit", submit)
    status, out = upload("Oma.m4a", b"whatever")
    assert status == 503 and out["error"] == "Gerade geht das nicht. Versuch es gleich nochmal." and leftovers(data) == []


def test_an_upload_is_published_off_the_event_loop(data, monkeypatch):
    """FUNK-150: where staging and the library are on different file systems publication copies; the loop never waits."""
    import threading
    where, claimed = [], []
    real, real_free = server._publish_exact, server._free_media_name

    def publish_exact(src, dst):
        if os.path.dirname(dst) in (server.SOUNDS_DIR, server.IMAGES_DIR):
            where.append(threading.current_thread() is threading.main_thread())
        return real(src, dst)

    def free(*a, **k):                      # names are claimed on the event loop only (FUNK-150 gate round 2)
        claimed.append(threading.current_thread() is threading.main_thread())
        return real_free(*a, **k)
    monkeypatch.setattr(server, "_publish_exact", publish_exact)
    monkeypatch.setattr(server, "_free_media_name", free)
    assert upload("Opa.mp3", b"ID3-mp3")[0] == 200

    async def go():
        body = (b'--XyZ\r\nContent-Disposition: form-data; name="file"; filename="bild.png"\r\n'
                b'Content-Type: application/octet-stream\r\n\r\n' + b"png" + b"\r\n--XyZ--\r\n")
        async with TestClient(TestServer(server.create_app())) as c:
            r = await c.post("/api/images/upload", data=body, headers={"Content-Type": "multipart/form-data; boundary=XyZ"})
            return r.status
    assert asyncio.run(go()) == 200
    assert where == [False, False] and claimed == [True, True] and leftovers(data) == []


def test_an_upload_and_a_generation_never_get_the_same_name(data, monkeypatch):
    """The upload's name is claimed before its file work starts: a generation that asks meanwhile gets the next."""
    import threading
    going, go_on, real = threading.Event(), threading.Event(), server._publish_exact

    def slow(src, dst):
        if os.path.dirname(dst) == server.SOUNDS_DIR:
            going.set()
            go_on.wait(5)
        return real(src, dst)
    monkeypatch.setattr(server, "_publish_exact", slow)

    async def go():
        body = (b'--XyZ\r\nContent-Disposition: form-data; name="file"; filename="Oma.mp3"\r\n'
                b'Content-Type: application/octet-stream\r\n\r\n' + b"ID3-mp3" + b"\r\n--XyZ--\r\n")
        async with TestClient(TestServer(server.create_app())) as c:
            up = asyncio.ensure_future(c.post("/api/sounds/upload", data=body,
                                               headers={"Content-Type": "multipart/form-data; boundary=XyZ"}))
            while not going.is_set():
                await asyncio.sleep(0.01)
            generated = server._claim_media_name(None, "Oma", "mp3", server.SOUND_DIRS)    # a job asking now
            go_on.set()
            r = await up
            return generated, json.loads(await r.read())
    generated, out = asyncio.run(go())
    assert out["file"] == "Oma.mp3" and generated == "Oma-2.mp3"


def test_a_failure_after_a_cancelled_publication_is_consumed_and_cleaned(monkeypatch, caplog):
    """Cancelled while the file work runs: cleanup waits for it, and its later error is read, not left behind."""
    import gc
    import logging
    import threading
    going, go_on, cleaned = threading.Event(), threading.Event(), threading.Event()

    def publish(name):
        going.set()
        go_on.wait(5)
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(server, "_claim_media_name", lambda want, stem, ext, folders: want)

    async def go():
        t = asyncio.ensure_future(server._publish_upload(publish, "Oma.mp3", (), cleaned.set))
        while not going.is_set():
            await asyncio.sleep(0.01)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        early = cleaned.is_set()                  # not before the running publish has ended
        go_on.set()
        for _ in range(300):
            if cleaned.is_set():
                break
            await asyncio.sleep(0.01)
        return early
    with caplog.at_level(logging.ERROR, logger="asyncio"):
        early = asyncio.run(go())
        gc.collect()
    assert not early and cleaned.is_set()
    assert not [r for r in caplog.records if "never retrieved" in r.getMessage()]
