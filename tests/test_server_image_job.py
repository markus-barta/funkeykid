"""FUNK-146: a generation job that breaks off before or outside its provider call ends as failed and is announced,
never "generating" for good; and the image worker with a stubbed OpenRouter (success, no picture, refusal, timeout).

server.py needs aiohttp; its tests run where aiohttp is present (the lab venv) and are skipped elsewhere.
"""
import asyncio
import base64
import io
import json
import os
import sys
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class Req:
    match_info, headers = {}, {}

    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


@pytest.fixture
def server(monkeypatch, tmp_path):
    pytest.importorskip("aiohttp")
    import server
    data = tmp_path / "data"
    monkeypatch.setattr(server, "DATA_DIR", str(data))
    monkeypatch.setattr(server, "IMAGES_DIR", str(data / "images"))
    monkeypatch.setattr(server, "SOUNDS_DIR", str(data / "sounds"))
    monkeypatch.setattr(server, "AI_SOUNDS_DIR", str(data / "ai-generated" / "sounds"))
    monkeypatch.setattr(server, "SOUND_DIRS", (server.SOUNDS_DIR, server.AI_SOUNDS_DIR))
    monkeypatch.setattr(server, "AI_IMAGES_ORIG_DIR", str(data / "ai-generated" / "images-original"))
    monkeypatch.setattr(server, "AI_IMAGES_RESIZED_DIR", str(data / "ai-generated" / "images-resized"))
    monkeypatch.setattr(server, "IMAGE_DIRS", (server.IMAGES_DIR, server.AI_IMAGES_ORIG_DIR, server.AI_IMAGES_RESIZED_DIR))
    monkeypatch.setattr(server, "gen_jobs", {})
    monkeypatch.setattr(server, "gen_ops", {})
    monkeypatch.setattr(server, "_loop", None)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-CANARY-test-1234")
    return server


@pytest.fixture
def world(server, monkeypatch):
    """What the worker does to the outside: provider calls, costs, the AI log and the pages' events."""
    class World:
        calls, costs, log, events = [], [], [], []
        answer = fail = None

    w = World()
    w.calls, w.costs, w.log, w.events = [], [], [], []

    def urlopen(_transfer, req, timeout=None):
        w.calls.append(req.full_url)
        if w.fail:
            raise w.fail
        return Resp(json.dumps(w.answer).encode())
    monkeypatch.setattr("aiaccounts._Transfer._open", urlopen)
    monkeypatch.setattr(server, "_cost_record", lambda provider, kind, **k: w.costs.append((provider, kind, k.get("usd"))))
    monkeypatch.setattr(server, "_ai_log_entry", lambda *a, **k: w.log.append(a[4] if len(a) > 4 else k.get("status")))
    monkeypatch.setattr(server, "sse_broadcast", lambda kind, d=None: w.events.append((kind, dict(d or {}))))
    return w


def job(server, job_id="img_1", filename="b_ball.png"):
    server._register_job({"id": job_id, "type": "image", "kind": "IMG", "word": "Ball", "filename": filename,
                          "status": "queued", "started": 0})
    return server.gen_jobs[job_id]


def run(server, job_id="img_1", filename="b_ball.png"):
    server._job_run(job_id, server._gen_image_worker, "Ball", "a red ball", filename, "test/model")
    return server.gen_jobs[job_id]


def announced(world, job_id="img_1"):
    return [d.get("status") for kind, d in world.events if kind == "gen_update" and d.get("id") == job_id]


@pytest.mark.parametrize("folder", ["AI_IMAGES_ORIG_DIR", "AI_IMAGES_RESIZED_DIR"])
def test_a_folder_that_cannot_be_made_ends_the_job_before_anything_is_sent(server, world, monkeypatch, folder):
    real = os.makedirs
    bad = getattr(server, folder)

    def makedirs(path, *a, **k):
        if path == bad:
            raise PermissionError(13, "Permission denied", path)
        return real(path, *a, **k)
    monkeypatch.setattr(server.os, "makedirs", makedirs)
    job(server)
    j = run(server)
    assert j["status"] == "error" and j["error"] == server.JOB_NOT_PREPARED and j["error_detail"] == server.JOB_NOT_PREPARED
    assert j["finished"] and announced(world)[-1] == "error"
    assert world.calls == [] and world.costs == [] and world.log == ["error"]


def test_a_model_setting_that_cannot_be_read_ends_the_job_too(server, world, monkeypatch):
    def broken(*a, **k):
        raise OSError("settings unreadable")
    monkeypatch.setattr(server, "_ai_prompt", broken)
    job(server)
    server._job_run("img_1", server._gen_image_worker, "Ball", "a red ball", "b_ball.png", None)
    j = server.gen_jobs["img_1"]
    assert j["status"] == "error" and j["error"] == server.JOB_NOT_PREPARED and world.calls == [] and world.costs == []


def test_whatever_escapes_a_worker_ends_its_job(server, world):
    def worker(job_id):
        server.gen_jobs[job_id]["status"] = "generating"
        raise KeyError("a bug before the worker's own try")
    job(server)
    server._job_run("img_1", worker)
    j = server.gen_jobs["img_1"]
    assert j["status"] == "error" and j["error"] == server.JOB_BROKE_OFF and j["error_detail"] == server.JOB_BROKE_OFF
    assert announced(world)[-1] == "error"


def test_a_result_is_kept_and_its_end_handed_on_once(server, world):
    def worker(job_id):
        server.gen_jobs[job_id].update({"status": "error", "error": "OpenRouter: weg"})
        raise RuntimeError("before it was announced")
    job(server)
    server._job_run("img_1", worker)
    assert server.gen_jobs["img_1"]["error"] == "OpenRouter: weg" and announced(world) == ["error"]


def test_a_picture_made_before_the_worker_broke_off_is_still_finished(server, world):
    def worker(job_id):
        server.gen_jobs[job_id].update({"_done": True, "path": "/images/b_ball.png"})
        raise RuntimeError("after the result, before its end")
    job(server)
    server._job_run("img_1", worker)
    assert server.gen_jobs["img_1"]["status"] == "done" and "_done" not in server.gen_jobs["img_1"]


def test_a_worker_that_returns_without_an_end_has_failed(server, world):
    job(server)
    server._job_run("img_1", lambda job_id: None)
    j = server.gen_jobs["img_1"]
    assert j["status"] == "error" and j["error_detail"] == server.JOB_BROKE_OFF and announced(world) == ["error"]


def test_an_end_the_worker_handed_on_is_not_handed_on_again(server, world):
    world.fail = TimeoutError("timed out")
    job(server)
    run(server)
    assert announced(world).count("error") == 1 and server.gen_jobs["img_1"]["_ended"]


def test_a_broken_output_does_not_keep_a_job_from_its_end(server, world, monkeypatch):
    import builtins

    def no_output(*a, **k):
        raise OSError(28, "No space left on device")
    real = os.makedirs

    def makedirs(path, *a, **k):
        if path == server.AI_IMAGES_ORIG_DIR:
            raise PermissionError(13, "Permission denied", path)
        return real(path, *a, **k)

    def log(*a, **k):
        raise OSError("log full")
    monkeypatch.setattr(server.os, "makedirs", makedirs)
    monkeypatch.setattr(server, "_ai_log_entry", log)
    monkeypatch.setattr(builtins, "print", no_output)
    job(server)
    j = run(server)
    assert j["status"] == "error" and j["error"] == server.JOB_NOT_PREPARED and announced(world)[-1] == "error"


def test_the_tts_worker_breaking_before_its_try_ends_its_job(server, world, monkeypatch):
    def log(*a, **k):
        raise OSError("log full")
    monkeypatch.setattr(server, "_ai_log_entry", log)
    server._register_job({"id": "tts_1", "type": "sound", "word": "Ball", "filename": "ball.mp3", "status": "queued", "started": 0})
    server._job_run("tts_1", server._gen_tts_worker, "Ball", {"voice_id": "v", "model": "m", "lang": "de"}, "ball.mp3")
    assert server.gen_jobs["tts_1"]["status"] == "error" and announced(world, "tts_1")[-1] == "error"


def test_the_image_worker_publishes_a_picture_and_its_cost(server, world):
    world.answer = {"choices": [{"message": {"images": [{"image_url": {"url": "data:image/png;base64,"
                                                                       + base64.b64encode(PNG).decode()}}]}}],
                    "usage": {"cost": 0.04}}
    job(server)
    j = run(server)
    assert j["status"] == "done" and j["path"] == "/images/b_ball.png" and j["size"] == len(PNG)
    assert os.path.isfile(os.path.join(server.IMAGES_DIR, "b_ball.png"))
    assert os.path.isfile(os.path.join(server.AI_IMAGES_ORIG_DIR, "b_ball.png"))
    assert world.costs == [("openrouter", "image", 0.04)] and world.log == ["sending", "ok"]
    assert os.listdir(os.path.join(server.DATA_DIR, ".staging")) == []


@pytest.mark.parametrize("ext", ["png", "jpg", "JPEG", "gif"])
def test_generated_names_and_all_three_images_are_png(server, world, monkeypatch, ext):
    from PIL import Image

    # A provider may supply JPEG regardless of the requested library name.
    source = io.BytesIO()
    Image.new("RGB", (96, 80), "red").save(source, format="JPEG")
    url = "data:image/jpeg;base64," + base64.b64encode(source.getvalue()).decode()
    world.answer = {"choices": [{"message": {"images": [{"image_url": {"url": url}}]}}]}
    monkeypatch.setattr(server, "_issued_media_names", {"ball.png"})
    monkeypatch.setattr(server, "settings", {})
    monkeypatch.setattr(server, "_job_start", lambda *args: server._job_run(*args) or True)
    response = asyncio.run(server.api_generate_image(Req({"word": "Ball", "filename": "ball." + ext})))
    result = json.loads(response.body)
    assert response.status == 200 and result["filename"] == "ball-2.png"
    assert server.gen_jobs[result["job_id"]]["path"] == "/images/ball-2.png"
    for folder in server.IMAGE_DIRS:
        with Image.open(os.path.join(folder, result["filename"])) as saved:
            saved.load()
            assert saved.format == "PNG"
            assert saved.size == ((96, 80) if folder == server.AI_IMAGES_ORIG_DIR else (64, 64))


def test_an_answer_without_a_picture_is_paid_and_says_so(server, world):
    world.answer = {"choices": [{"message": {"content": "Ich kann keine Bilder."}}], "usage": {"cost": 0.01}}
    job(server)
    j = run(server)
    assert j["status"] == "error" and j["error"] == "OpenRouter: Keine Bilddaten erhalten"
    assert world.costs == [("openrouter", "image", 0.01)] and not os.path.exists(os.path.join(server.IMAGES_DIR, "b_ball.png"))


def test_a_refusal_is_not_paid_and_says_why(server, world):
    world.fail = urllib.error.HTTPError("https://openrouter.ai", 402, "Payment Required", {},
                                       io.BytesIO(b'{"error": {"message": "Insufficient credits"}}'))
    job(server)
    j = run(server)
    assert j["status"] == "error" and j["error_code"] == 402 and "Guthaben" in j["error"]
    assert world.costs == [] and announced(world)[-1] == "error"


def test_a_timeout_is_not_paid_and_says_so(server, world):
    world.fail = TimeoutError("timed out")
    job(server)
    j = run(server)
    assert j["status"] == "error" and j["error"] == "Keine Verbindung zu OpenRouter. Ist das Internet erreichbar?"
    assert world.costs == []


@pytest.mark.parametrize("route, body", [("api_generate_sound", {"word": "Ball", "prompt": "boing"}),
                                         ("api_generate_tts", {"text": "Ball"})])
def test_the_old_sound_routes_start_through_the_same_door(server, world, monkeypatch, route, body):
    """They started their thread by hand: a thread that could not start left the job "queued" for good."""
    monkeypatch.setenv("ELEVENLABS_API_KEY", "sk_CANARY-test-1234")
    monkeypatch.setattr(server, "_claim_media_name", lambda want, stem, ext, folders: f"{stem}.{ext}")

    class NoThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")
    monkeypatch.setattr(server.threading, "Thread", NoThread)
    res = asyncio.run(getattr(server, route)(Req(body)))
    d = json.loads(res.body)
    assert d["job"]["status"] == "error" and d["job"]["error"] == "Konnte nicht starten. Versuch es gleich nochmal."


def test_the_old_sound_routes_run_their_worker_through_the_net(server, world, monkeypatch):
    started = []

    class Thread:
        def __init__(self, target=None, args=(), **k):
            started.append((target, args))

        def start(self):
            pass
    monkeypatch.setenv("ELEVENLABS_API_KEY", "sk_CANARY-test-1234")
    monkeypatch.setattr(server.threading, "Thread", Thread)
    asyncio.run(server.api_generate_sound(Req({"word": "Ball", "prompt": "boing"})))
    assert started and started[0][0] is server._job_run and started[0][1][1] is server._gen_sound_worker


def stored_voice_whose_log_fails(server, world, monkeypatch):
    """A voice that ElevenLabs made and funkeykid stored, after which the AI log cannot take a line."""
    monkeypatch.setattr(server, "_tts_bytes", lambda text, profile, bound=None: b"ID3" + b"\0" * 2000)
    monkeypatch.setattr(server, "_store_generated_sound", lambda data, name: True)
    monkeypatch.setattr(server, "_voice_meta_record", lambda name, profile: None)
    monkeypatch.setattr(server, "_slot_entry", lambda *a: None)

    def log(action, model, prompt, result, status, **k):
        if status in ("ok", "error"):
            raise OSError("ai log full")
    monkeypatch.setattr(server, "_ai_log_entry", log)


PROFILE = {"voice_id": "v", "voice_name": "Rachel", "model": "eleven_v4", "lang": "de"}


def test_a_stored_voice_stays_done_when_its_log_line_fails(server, world, monkeypatch):
    stored_voice_whose_log_fails(server, world, monkeypatch)
    server._register_job({"id": "trk_1", "type": "sound", "word": "Affe", "filename": "a_affe_de.mp3", "status": "queued", "started": 0})
    server._job_run("trk_1", server._gen_tts_worker, "Affe", PROFILE, "a_affe_de.mp3")
    j = server.gen_jobs["trk_1"]
    assert j["status"] == "done" and j["path"] == "/sounds/a_affe_de.mp3" and "error" not in j


def test_the_fill_run_ends_a_stored_voice_whose_log_fails_as_done(server, world, monkeypatch):
    """FUNK-146 gate round 2: the fill run started its worker past the net; the stored, paid voice ended as an
    error that was never announced, so it was not put on the word and another run could pay for it again."""
    stored_voice_whose_log_fails(server, world, monkeypatch)
    monkeypatch.setattr(server, "_claim_media_name", lambda want, stem, ext, folders: f"{stem}.{ext}")
    run = {"kind": "DE", "set_id": "s", "id": "fill_1", "stopping": False}
    j = asyncio.run(server._fill_one(run, "A", "e12345", "Affe", "Affe", PROFILE))
    assert j["status"] == "done" and j["path"] == "/sounds/a_affe_de.mp3" and "_done" not in j and j["_ended"]


def test_the_fill_run_goes_through_the_net(server, world, monkeypatch):
    def broken(job_id, *a):
        server.gen_jobs[job_id]["status"] = "generating"
        raise KeyError("before the worker's try")
    monkeypatch.setattr(server, "_gen_tts_worker", broken)
    monkeypatch.setattr(server, "_claim_media_name", lambda want, stem, ext, folders: f"{stem}.{ext}")
    through, real_run = [], server._job_run

    def job_run(job_id, worker, *a):
        through.append(worker)
        return real_run(job_id, worker, *a)
    monkeypatch.setattr(server, "_job_run", job_run)
    run = {"kind": "DE", "set_id": "s", "id": "fill_1", "stopping": False}
    j = asyncio.run(server._fill_one(run, "A", "e12345", "Affe", "Affe", PROFILE))
    assert through == [broken] and j["status"] == "error" and j["error"] == server.JOB_BROKE_OFF and j["_ended"]
