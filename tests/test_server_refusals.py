"""What the server refuses is said in German (FUNK-131).

The page shows the server's own sentence, so every one of them is for the parent: German, without names of fields.
What only a program can send wrong is answered with one German sentence and a "detail" for whoever wrote the request.
"""
import ast
import asyncio
import io
import json
import os
import re
import sys
import urllib.error
import zipfile

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

import pytest  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

import keymap  # noqa: E402
import profiles  # noqa: E402
import progress  # noqa: E402
import quiz  # noqa: E402
import server  # noqa: E402
import setbundle  # noqa: E402

MODULES = ("server.py", "aiaccounts.py", "aireach.py", "setbundle.py", "keymap.py", "profiles.py", "quiz.py", "progress.py")
# exceptions whose text a request is answered with
REFUSALS = {"AccountRefusal", "_Refused", "_TargetError", "_ArchiveError", "BundleError", "KeymapError", "ProfileError", "QuizError", "ProgressError"}
# English on purpose: the release history's own interface (FUNK-88), the page has sentences of its own for it
INTERFACE = {"release history unavailable", "not a calendar version", "no such release in this build's history"}

ENGLISH = set("""a already an and any appears are at be body bytes cannot damaged empty exists expected false field file for found
has have is invalid it large list large least letters missing more most must name no not nothing number numbers object of on one only
open or out please range set sets supported text the this to too true twice unexpected unknown upload use valid word you your""".split())
# words that German has, too
ENGLISH -= {"a", "an", "name", "set", "sets", "text", "has", "open", "field", "is", "it", "list", "on", "no", "or", "to", "most", "any"}
GERMAN = set("""auf aus bitte braucht das datei den der die diese dieser diesen diesem dieses doppelt ein eine einen einer es fehlt
fehlgeschlagen fragen für gefunden gibt hat hilfen höchstens inzwischen ist kein keine keinen kommt konnte konnten leere mit nicht nochmal nur oder
schon sind unbekannt unbekannte unbekannter unbekanntes und unerwarteter ungültige ungültiger versuch vor vorschlag wird wort zahl ziel zu zwei belegung code""".split())


def wrong(text):
    """Why a parent should not read this sentence, or None."""
    words = re.findall(r"[^\W\d_]+", text.lower())
    english = [w for w in words if w in ENGLISH]
    if english:
        return f"English: {english}"
    fields = re.findall(r"\b\w*_\w*\b", text)
    if fields:
        return f"names of fields: {fields}"
    if not any(w in GERMAN or re.search("[äöüß]", w) for w in words):
        return "no German word"
    return None


def texts(node):
    """The sentences an expression can become, values left out."""
    if isinstance(node, ast.Constant):
        return [node.value] if isinstance(node.value, str) else []
    if isinstance(node, ast.JoinedStr):
        return ["".join(v.value if isinstance(v, ast.Constant) else "…" for v in node.values)]
    if isinstance(node, ast.IfExp):
        return texts(node.body) + texts(node.orelse)
    if isinstance(node, ast.BinOp):
        left, right = texts(node.left) or [""], texts(node.right) or [""]
        return [a + b for a in left for b in right if a + b]
    if isinstance(node, ast.Dict):
        return [t for v in node.values for t in texts(v)]
    return []


def source(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return ast.parse(f.read())


def called(node):
    f = node.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""


def sentences():
    """(file, line, sentence) of everything a request can be refused with."""
    for name in MODULES:
        tree = source(name)
        helpers = {f.name: f for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)}
        found = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                found += [v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant) and k.value == "error"]
            elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant)
                                                      and t.slice.value == "error" for t in node.targets):
                found.append(node.value)
            elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Tuple) and isinstance(node.value, ast.Tuple):
                found += [v for t, v in zip(node.targets[0].elts, node.value.elts)
                          if isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant) and t.slice.value == "error"]
            elif isinstance(node, ast.Call) and called(node) in REFUSALS:
                found += node.args[2:] if called(node) == "AccountRefusal" else node.args
        for helper in ("_provider_error", "_no_key", "error_text"):           # their sentences go into "error"
            for node in ast.walk(helpers[helper]) if helper in helpers else ():
                if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "msg":
                    found.append(node.value)
                elif isinstance(node, ast.Return):
                    found.append(node.value.elts[0] if isinstance(node.value, ast.Tuple) else node.value)
        if name == "aireach.py":
            for node in ast.walk(helpers["account"]):
                if isinstance(node, ast.Assign):
                    target = getattr(node.targets[0], "id", "")
                    if target in ("issue", "problem") and isinstance(node.value, ast.Tuple):
                        found.append(node.value.elts[1])
                    elif target == "unknown":
                        found.append(node.value)
        for node in found:
            for text in texts(node):
                yield name, node.lineno, text


def test_every_refusal_is_german():
    all_of_them = list(sentences())
    assert len(all_of_them) > 150                       # the collector finds them
    assert {"aiaccounts.py", "aireach.py"} <= {name for name, _, _ in all_of_them}
    bad = [f"{name}:{line}: {text!r}: {wrong(text)}" for name, line, text in all_of_them
           if text.strip("… :") and text not in INTERFACE and wrong(text)]
    assert not bad, "\n".join(bad)


@pytest.mark.parametrize("text", ["entry not found", "not a ZIP file", "word must be text (at most … characters)", "invalid letter …",
                                  "Einstellungen: volume_key_max erwartet", "… is damaged", "_imageDesc: höchstens 5 Zeichen", "nothing to change",
                                  "Index out of range", "Expecting value: line 1 column 1 (char 0)"])
def test_the_check_sees_what_a_parent_should_not_read(text):
    assert wrong(text)


def test_no_text_of_python_itself_is_an_answer():
    """str(exception) is an answer only where the exception's text was written for the parent; a plain
    ValueError never carries a sentence, its handler could not tell it from Python's own."""
    tree = source("server.py")
    lines = []
    for f in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        for node in ast.walk(f):
            if isinstance(node, ast.Dict):
                for k, v in zip(node.keys, node.values):
                    if isinstance(k, ast.Constant) and k.value == "error" and any(
                            isinstance(x, ast.Call) and called(x) == "str" or isinstance(x, ast.FormattedValue)
                            and isinstance(x.value, ast.Name) and x.value.id in ("e", "ex", "exc") for x in ast.walk(v)):
                        lines.append(f.name)
            if isinstance(node, ast.Call) and called(node) in ("ValueError", "RuntimeError", "Exception") and node.args:
                lines.append(f"{f.name}: {ast.unparse(node)}")
    assert sorted(set(lines)) == ["_refused", "api_quiz_start"]         # the second one: only a QuizError


# ── the real app ─────────────────────────────────────────────────────────────

@pytest.fixture
def st(monkeypatch, tmp_path):
    for sub in ("sounds", "images", "archive", "ai-generated/sounds", "ai-generated/images-original", ".set-imports"):
        (tmp_path / sub).mkdir(parents=True)
    (tmp_path / "settings.json").write_text("{}")
    (tmp_path / "images/b_ball.png").write_bytes(b"img")
    monkeypatch.setattr(server, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(server, "SETTINGS_PATH", str(tmp_path / "settings.json"))
    monkeypatch.setattr(server, "SOUNDS_DIR", str(tmp_path / "sounds"))
    monkeypatch.setattr(server, "IMAGES_DIR", str(tmp_path / "images"))
    monkeypatch.setattr(server, "IMPORT_DIR", str(tmp_path / ".set-imports"))
    monkeypatch.setattr(server, "AI_DIR", str(tmp_path / "ai-generated"))
    monkeypatch.setattr(server, "AI_SOUNDS_DIR", str(tmp_path / "ai-generated/sounds"))
    monkeypatch.setattr(server, "SOUND_DIRS", (str(tmp_path / "sounds"), str(tmp_path / "ai-generated/sounds")))
    monkeypatch.setattr(server, "IMAGE_DIRS", (str(tmp_path / "images"),))
    monkeypatch.setattr(server, "set_imports", {})
    monkeypatch.setattr(server, "gen_jobs", {})
    monkeypatch.setattr(server, "keyboard", None)
    monkeypatch.setattr(server, "fill_run", None)
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    for busy in ("stop_all_sounds", "handle_key"):
        monkeypatch.setattr(server, busy, lambda *a, **kw: None)
    settings = {"active_set": "s", "sets": {"s": {"name": "S", "letters": {"B": {"entries": [
        {"id": "ballid01", "word": "Ball", "image": "", "enabled": True, "tracks": {}}]}}, "numbers": {}},
        "t": {"name": "T", "letters": {}, "numbers": {}}},
        "voice_languages": {"de": {"voice_id": "v" * 20, "voice_name": "V", "model": next(iter(server.TTS_MODELS))}}}
    monkeypatch.setattr(server, "settings", settings)
    return settings


def ask(method, path, **kw):
    async def go():
        async with TestClient(TestServer(server.create_app())) as c:
            r = await c.request(method, path, **kw)
            body = await r.read()
            try:
                return r.status, json.loads(body)
            except ValueError:
                return r.status, body
    return asyncio.run(go())


PARTS = {"account_id": "env-openrouter", "set_id": "s", "letter": "B", "entry_id": "ballid01", "digit": "3", "image": "b_ball.png", "key_id": "CUT", "state_id": "1",
         "profile_id": "custom-x", "slot": "k1", "job_id": "nope", "code": "de", "index": "0", "version": "x"}
# no body is read (or none is needed), and they would start something here
NOT_ASKED = {"/api/sounds/normalize-all", "/api/quiz/start", "/api/reconnect"}


def body_routes():
    for route in server.create_app().router.routes():
        path = route.resource.canonical if route.resource else ""
        if route.method in ("POST", "PUT", "PATCH", "DELETE") and path.startswith("/api/") and path not in NOT_ASKED:
            yield route.method, path


@pytest.mark.parametrize("method,path", sorted(set(body_routes())))
@pytest.mark.parametrize("body", [b"{", b"[]", b'"x"', b"\xff", b"null"])
def test_a_body_nobody_can_read_is_refused_in_german(st, monkeypatch, method, path, body):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "sk_CANARY-test-1234")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-CANARY-test-1234")
    paid = []
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda *a, **kw: paid.append(a) or (_ for _ in ()).throw(OSError("lab")))
    monkeypatch.setattr(server, "_job_start", lambda *a: paid.append(a))
    for part, value in PARTS.items():
        path = re.sub(r"\{%s(:[^}]*)?\}" % part, value, path)
    assert "{" not in path
    status, out = ask(method, path, data=body, headers={"Content-Type": "application/json"})
    assert status < 500 and not paid and not server.gen_jobs and server.fill_run is None, (method, path, status, out)
    if path.startswith(("/api/generate", "/api/suggest", "/api/voices/test", "/api/ai-accounts")) or path.endswith("/fill-voices"):
        assert (status, out["error"]) == (400, server._BAD_REQUEST)
    if status >= 400:
        assert wrong(out["error"]) is None, (method, path, out)


WORD = "/api/sets/s/letters/B/entries"


@pytest.mark.parametrize("method,path,body,status,text", [
    ("PATCH", WORD + "/ballid01", {"word": "x" * 61}, 400, "Wort: höchstens 60 Zeichen"),
    ("PATCH", WORD + "/ballid01", {"_imageDesc": "x" * 501}, 400, "Bildidee: höchstens 500 Zeichen"),
    ("PATCH", WORD + "/ballid01", {"tracks": {"FX": {"prompt": "x" * 301}}}, 400, "Geräusch: Text mit höchstens 300 Zeichen"),
    ("PATCH", WORD + "/ballid01", {"image": "weg.png"}, 400, "Das Bild gibt es nicht mehr: weg.png"),
    ("PATCH", WORD + "/ballid01", {"tracks": {"DE": {"file": "weg.mp3"}}}, 400, "Den Ton gibt es nicht mehr: weg.mp3"),
    ("POST", WORD + "/ballid01/media", {"kind": "IMG", "file": "weg.png"}, 404, "Das Bild gibt es nicht mehr: weg.png"),
    ("POST", WORD + "/ballid01/media", {"kind": "DE", "file": "weg.mp3"}, 404, "Den Ton gibt es nicht mehr: weg.mp3"),
    ("POST", "/api/sets/s/numbers/3/backgrounds", {"image": "weg.png"}, 400, "Das Bild gibt es nicht mehr: weg.png"),
    ("PATCH", "/api/sets/s/numbers/3/backgrounds/weg.png", {"enabled": True}, 404, "Den Hintergrund gibt es nicht mehr"),
    ("POST", "/api/sets", {"id": "s", "name": "S"}, 409, "Ein Set mit dieser Kennung gibt es schon"),
    ("POST", "/api/sets/import/commit", {"token": "x", "name": "x" * 201}, 400, "Der Name ist zu lang oder unlesbar (höchstens 200 Zeichen)"),
    ("PUT", "/api/progress/config", {"mastery": 0}, 400, "Ziel: eine ganze Zahl von 1 bis 10"),
    ("PUT", "/api/quiz/config", {"questions": 7}, 400, "Fragen: 5, 10, 20 oder endlos"),
    ("PUT", "/api/keymap/CUT", {"action": "imgsound", "file": "x.mp3", "image": "x.png", "word": "x" * 99}, 400, "Wort: Text mit höchstens 24 Zeichen"),
    ("POST", "/api/generate/track", {"kind": "DE", "word": ""}, 400, "Es fehlt das Wort"),
    ("POST", "/api/generate/track", {"kind": "DE", "word": "Ball"}, 500, "Für ElevenLabs ist kein Schlüssel hinterlegt. Mehr unter KI & Dienste."),
    ("POST", "/api/suggest-word", {"letter": "B"}, 500, "Für OpenRouter ist kein Schlüssel hinterlegt. Mehr unter KI & Dienste."),
])
def test_what_a_click_can_bring_up(st, method, path, body, status, text):
    got, out = ask(method, path, json=body)
    assert got == status and (text is None or out["error"] == text), out
    assert wrong(out["error"]) is None, out


@pytest.mark.parametrize("method,path,body", [
    ("PATCH", WORD + "/weg00001", {"word": "Ball"}), ("DELETE", WORD + "/id/weg00001", None), ("POST", WORD + "/weg00001/archive", {}),
    ("POST", WORD + "/weg00001/media", {"kind": "IMG", "file": "b_ball.png"}),
    ("PATCH", "/api/sets/s/numbers/3/entries/weg00001", {"word": "drei"}),
])
def test_a_word_that_is_gone_is_known_by_a_code(st, method, path, body):
    assert ask(method, path, json=body) == (404, {"error": "Das Wort gibt es nicht mehr", "error_code": "entry_gone"})


def test_the_page_goes_by_the_code():
    with open(os.path.join(ROOT, "static/index.html"), encoding="utf-8") as f:
        page = f.read()
    assert page.count("r.error_code === 'entry_gone'") == 2
    assert not re.findall(r"\br\.error\s*[=!]==?\s*['\"`]", page)                  # no comparison with a sentence


def test_a_program_reads_what_is_wrong_with_its_request(st):
    status, out = ask("PATCH", WORD + "/ballid01", json={"size": 3})
    assert (status, out) == (400, {"error": "Ungültige Anfrage. Bitte die Seite neu laden.", "detail": "unknown field: size"})
    assert ask("POST", "/api/sets", data=b"{", headers={"Content-Type": "application/json"})[1]["detail"] == "body is not JSON"
    assert ask("POST", "/api/generate/track", json={"op": 5})[1]["detail"] == "op must be an id"


# ── a set file ───────────────────────────────────────────────────────────────

def bundle(files, **of_the_set):
    data = {"format": setbundle.FORMAT, "set": {"name": "S", "letters": {}, **of_the_set}}
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(setbundle.MANIFEST, json.dumps(data))
        for name, content in files.items():
            z.writestr(name, content)
    return out.getvalue()


def broken_crc():
    data = bytearray(bundle({"sounds/a.mp3": b"0123456789"}))
    data[data.index(b"0123456789")] ^= 1
    return bytes(data)


def only(name, content):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(name, content)
    return out.getvalue()


@pytest.mark.parametrize("content,text", [
    (b"no zip", "Das ist keine ZIP-Datei, oder sie ist nicht vollständig"),
    (bundle({})[:-30], "Das ist keine ZIP-Datei, oder sie ist nicht vollständig"),
    (only("readme.txt", "x"), "Das gehört nicht in eine Set-Datei: „readme.txt“. Bitte die ZIP-Datei so nehmen, wie sie exportiert wurde."),
    (only("sounds/a.mp3", "x"), "Das ist keine Set-Datei von funkeykid (funkeykid-set.json fehlt)"),
    (only(setbundle.MANIFEST, "{"), "funkeykid-set.json ist unlesbar"),
    (only(setbundle.MANIFEST, '{"format": "x"}'), "Das ist keine Set-Datei, die dieses funkeykid lesen kann (Format funkeykid.set.v1)"),
    (bundle({}, name=""), "Das Set in funkeykid-set.json hat keinen Namen"),
    (bundle({}, name=5), "Ein Text in funkeykid-set.json ist zu lang oder unlesbar"),
    (bundle({}, letters={"1": {"entries": []}}), "In funkeykid-set.json ist ein unbekannter Buchstabe: „1“"),
    (bundle({}, letters={"A": {"entries": ["x"]}}), "Buchstabe A: ein Wort in funkeykid-set.json ist unlesbar"),
    (bundle({}, letters={"A": {"entries": [{}] * 301}}), "Buchstabe A: höchstens 300 Wörter"),
    (bundle({}, letters={"A": {"entries": [{"image": "../x.png"}]}}), "Ungültiger Dateiname in der ZIP-Datei: „../x.png“"),
    (bundle({}, numbers={"x\x00\ud800" + "y" * 99: {}}), "In funkeykid-set.json ist eine unbekannte Zahl: „x··" + "y" * 77 + "…“"),
    (bundle({"sounds/a.exe": b"x"}), "Ungültiger Dateiname in der ZIP-Datei: „a.exe“"),
    (broken_crc(), "„sounds/a.mp3“ ist beschädigt. Bitte die ZIP-Datei nochmal exportieren oder kopieren."),
])
def test_a_set_file_that_cannot_be_read_says_why(st, tmp_path, content, text):
    path = tmp_path / "x.zip"
    path.write_bytes(content)
    with pytest.raises(setbundle.BundleError) as e:
        set_data, members = setbundle.read_zip(str(path))
        with open(path, "rb"):
            setbundle.apply(str(path), {**set_data, "letters": {"A": {"entries": [{"word": "", "image": "", "enabled": True, "tracks": {
                "FX": {"file": "a.mp3", "enabled": True, "prompt": "", "volume": 100}}}]}}}, members, server.SOUNDS_DIR, server.IMAGES_DIR)
    assert str(e.value) == text
    name = setbundle.MANIFEST
    assert wrong(text.replace(name, "")) is None


def test_a_set_file_that_is_refused_is_refused_in_german_by_the_page_s_request(st):
    boundary = {"Content-Type": "multipart/form-data; boundary=XyZ"}
    body = b'--XyZ\r\nContent-Disposition: form-data; name="file"; filename="x.zip"\r\n\r\nno zip\r\n--XyZ--\r\n'
    assert ask("POST", "/api/sets/import/preview", data=body, headers=boundary) == (
        400, {"error": "Das ist keine ZIP-Datei, oder sie ist nicht vollständig"})
    assert os.listdir(server.IMPORT_DIR) == []


def test_a_full_disk_is_not_called_a_damaged_file(tmp_path, monkeypatch):
    """Before, every failure while a file of a set was written said "… is damaged"."""
    path = tmp_path / "x.zip"
    path.write_bytes(bundle({"sounds/a.mp3": b"0123456789"}))
    real = open

    class Full:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.f.close()

        def write(self, data):
            raise OSError(28, "No space left on device")
    monkeypatch.setattr("builtins.open", lambda p, mode="r", *a, **kw: Full(real(p, mode, *a, **kw)) if ".import-" in str(p) and "w" in mode
                        else real(p, mode, *a, **kw))
    with zipfile.ZipFile(path) as z, pytest.raises(setbundle.BundleError) as e:
        setbundle._stage(z, z.getinfo("sounds/a.mp3"), str(tmp_path))
    assert str(e.value) == "Eine Datei des Sets konnte nicht gespeichert werden (Speicher voll?)"
    assert not [n for n in os.listdir(tmp_path) if n.startswith(".import-")]


# ── a keyboard file ──────────────────────────────────────────────────────────

def keyboard_file(**change):
    prof = {"id": "x", "name": "X", "rows": [{"keys": [{"slot": "k1", "code": "A", "label": "A"}]}], **change.pop("profile", {})}
    return {"format": profiles.EXPORT_FORMAT, "profile": prof, "keymap": {}, **change}


@pytest.mark.parametrize("data", [
    {}, {"format": "x"}, keyboard_file(profile={"rows": []}), keyboard_file(profile={"rows": [5]}), keyboard_file(profile={"rows": [{"keys": [5]}]}),
    keyboard_file(profile={"rows": [{"keys": [{"slot": "k1", "code": "A"}, {"slot": "k1", "code": "B"}]}]}),
    keyboard_file(profile={"rows": [{"keys": [{"stack": [{}]}]}]}), keyboard_file(profile={"rows": [{"keys": [{"gap": 99}]}]}),
    keyboard_file(profile={"rows": [{"keys": [{"slot": "k1", "code": "A", "suggest": {"action": "x"}}]}]}),
    keyboard_file(profile={"rows": [{"keys": [{"slot": "k1", "code": "A", "icon": "x"}]}]}),
    keyboard_file(profile={"rows": [{"keys": [{"slot": "k1", "code": "A", "also": 5}]}]}),
    keyboard_file(profile={"rows": [{"keys": [{"slot": "k1", "code": "A", "h": 99}]}]}), keyboard_file(profile={"hint": 5}),
    keyboard_file(keymap=["x"]), keyboard_file(keymap={"CUT": 5}), keyboard_file(keymap={"CUT": {"action": "func", "func": "x"}}),
    keyboard_file(keymap={"CUT": {"action": "sound", "file": "../x"}}), keyboard_file(keymap={"CUT": {"action": "letter", "letter": "!"}}),
    keyboard_file(keymap={"nope nope": {"action": "none"}}),
])
def test_a_keyboard_file_that_cannot_be_read_says_why(data):
    with pytest.raises(profiles.ProfileError) as e:
        profiles.import_bundle(data, "custom-x")
    assert wrong(str(e.value)) is None, str(e.value)


def test_the_other_checks_speak_german_too():
    for check in (lambda: quiz.validate_config({"mode": "x"}, keymap.LETTERS), lambda: quiz.validate_config({"letters": ["?"]}, keymap.LETTERS),
                  lambda: quiz.validate_config({"hint_image": 5}, keymap.LETTERS), lambda: quiz.validate_config([], keymap.LETTERS),
                  lambda: progress.validate_mastery(0), lambda: keymap.validate({"action": "sound", "file": "x.mp3", "volume": -1})):
        with pytest.raises(ValueError) as e:
            check()
        assert wrong(str(e.value)) is None, str(e.value)


# ── what an AI service answers ───────────────────────────────────────────────

def test_an_answer_that_is_no_json_is_not_shown_as_python_says_it():
    for exc in (json.JSONDecodeError("Expecting value", "<html>", 0), UnicodeDecodeError("utf-8", b"x", 0, 1, "invalid start byte")):
        msg, code, detail = server._provider_error("openrouter", exc)
        assert msg == "OpenRouter hat eine unlesbare Antwort geschickt. Versuch es gleich nochmal." and code is None and detail
    assert server._provider_error("elevenlabs", server._Refused("TTS-Ausgabe zu klein"))[0] == "ElevenLabs: TTS-Ausgabe zu klein"


@pytest.mark.parametrize("exc,text", [
    (urllib.error.URLError("nodename nor servname provided"), "Keine Verbindung zu {}. Ist das Internet erreichbar?"),
    (urllib.error.HTTPError("https://x", 401, "Unauthorized", {}, io.BytesIO(b"")), "{} hat den Schlüssel abgelehnt (ungültig oder abgelaufen). Prüfe ihn unter KI & Dienste."),
    (json.JSONDecodeError("Expecting value", "", 0), "{} hat eine unlesbare Antwort geschickt. Versuch es gleich nochmal."),
])
def test_the_services_page_says_in_german_what_a_service_answered(monkeypatch, exc, text):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "sk_CANARY-test-1234")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-CANARY-test-1234")

    def urlopen(*a, **kw):
        raise exc
    monkeypatch.setattr("aiaccounts._Transfer._open", urlopen)
    if getattr(exc, "code", None) == 401:
        text = "Der Anbieter hat den Schlüssel abgelehnt. Bitte prüfe ihn am Host."
    out = json.loads(asyncio.run(server.api_integrations_status(None)).body)
    assert out["elevenlabs"] == {"status": "error", "error": text.format("ElevenLabs")}
    assert out["openrouter"] == {"status": "error", "error": text.format("OpenRouter")}
