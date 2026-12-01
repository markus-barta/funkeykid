"""Favorites are words of a set (FUNK-117)."""
import asyncio
import json
import threading

import pytest
import server
from test_place import entry, favorite, press, st, words_of  # noqa: F401  (st: the fixture)


class Req:
    can_read_body = True
    headers = {}

    def __init__(self, body=None, set_id="eins"):
        self.body, self.match_info, self.query = body, {"set_id": set_id}, {}

    async def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return json.loads(json.dumps(self.body))


@pytest.fixture(autouse=True)
def _ops(monkeypatch):
    monkeypatch.setattr(server, "_fav_ops", {}, raising=False)
    monkeypatch.setattr(server, "_fav_made", {}, raising=False)
    monkeypatch.setattr(server, "_fav_order", {}, raising=False)


def put(word, on=True, letter="A", set_id="eins", **more):
    body = word if not isinstance(word, str) else {"letter": letter, "id": f"id-{word}", "on": on, **more}
    r = asyncio.run(server._save_errors(Req(body, set_id), server.api_put_favorite))
    return r.status, json.loads(r.body)


def get():
    return json.loads(asyncio.run(server.api_get_favorites(Req())).body)


def on_disk():
    with open(server.SETTINGS_PATH, encoding="utf-8") as f:
        return json.load(f)


def words(st):
    return [f["id"][3:] for f in st["favorites"]]


def keys(n=10):
    return [w for d in "1234567890"[:n] for w in press(f"SHIFT_{d}")]


# ── keys ─────────────────────────────────────────────────────────────────────

def test_shift_and_a_digit_plays_the_favorite_of_that_place(st):
    press("B", "TAB", "A", "A", "TAB", "Ö", "TAB")
    assert words(st) == ["Ball", "Apfel", "Öl"] and on_disk()["favorites"] == st["favorites"]
    assert press("SHIFT_2", "SHIFT_1", "SHIFT_3", "SHIFT_4", "SHIFT_0") == ["Apfel", "Ball", "Öl"]


CHANGES = {
    "added before": lambda e: e.insert(0, entry("Aal")),
    "removed before": lambda e: e.pop(0),
    "switched off before": lambda e: e[0].update(enabled=False),
    "renamed": lambda e: e[1].update(word="Äpfel"),
    "moved": lambda e: e.reverse(),
}


@pytest.mark.parametrize("change", list(CHANGES))
@pytest.mark.parametrize("restart", [False, True])
def test_a_favorite_stays_its_word(st, change, restart):
    press("A", "A", "TAB")
    CHANGES[change](words_of(st, "A"))
    if restart:
        server.save_settings()
        server.settings.clear()
        server.settings.update(on_disk())
        server._migrate_favorites()
        server._new_place()
    word = "Äpfel" if change == "renamed" else "Apfel"
    assert press("B", "SHIFT_1", "TAB") == ["Ball", word, f"{word}: kein Favorit mehr"]


def test_a_favorite_that_is_off_keeps_its_place_and_is_silent(st):
    press("A", "TAB", "B", "TAB")
    words_of(st, "A")[0]["enabled"] = False
    assert keys() == ["Ball"] and press("SHIFT_2") == ["Ball"]
    words_of(st, "A")[0]["enabled"] = True
    assert keys() == ["Affe", "Ball"]


def test_a_word_that_is_gone_takes_no_place_and_comes_back(st):
    press("A", "TAB", "B", "TAB")
    gone = words_of(st, "A").pop(0)
    assert press("SHIFT_1", "SHIFT_2") == ["Ball"]
    words_of(st, "A").append(gone)                      # undo
    assert press("SHIFT_1", "SHIFT_2") == ["Affe", "Ball"]
    letter = st["sets"]["eins"]["letters"].pop("A")
    assert press("SHIFT_1") == ["Ball"]
    st["sets"]["eins"]["letters"]["A"] = letter
    assert keys() == ["Affe", "Ball"]


def test_favorites_belong_to_their_set(st):
    press("A", "TAB")
    server._activate_next_set()
    assert keys() == []
    assert press("A", "A", "TAB") == ["ant", "apple", "apple: Favorit 1"]
    assert press("SHIFT_1") == ["apple"]
    server._activate_next_set()
    assert keys() == ["Affe"] and words(st) == ["Affe", "apple"]


def test_the_same_id_in_another_letter_or_set_is_another_word(st):
    words_of(st, "B")[0]["id"] = "id-Affe"
    st["sets"]["zwei"]["letters"]["A"]["entries"][0]["id"] = "id-Affe"
    assert press("A", "TAB", "B", "TAB") == ["Affe", "Affe: Favorit 1", "Ball", "Ball: Favorit 2"]
    server._activate_next_set()
    assert press("A", "TAB") == ["ant", "ant: Favorit 1"]
    assert len(st["favorites"]) == 3


def test_ten_favorites_of_a_set(st):
    st["sets"]["eins"]["letters"]["A"]["entries"] = [entry(f"A{n}") for n in range(12)]
    for n in range(10):
        assert press("A", "TAB")[1] == f"A{n}: Favorit {n + 1}"
    assert press("A", "TAB")[1] == "Max 10 Favoriten" and len(st["favorites"]) == 10
    assert put("A11")[0] == 409
    words_of(st, "A").pop(4)                            # gone: its place is free
    assert press("A", "TAB")[1] == "A11: Favorit 10" and len(st["favorites"]) == 11
    words_of(st, "A").insert(4, entry("A4"))            # eleven: the last has no key
    assert keys() == [f"A{n}" for n in range(10)]
    server._activate_next_set()
    assert press("A", "TAB") == ["ant", "ant: Favorit 1"]


def test_the_list_does_not_grow_without_end(st, monkeypatch):
    monkeypatch.setattr(server, "FAVORITES_KEPT", 4)
    st["favorites"] = [favorite("weg1", 0), favorite("Affe", 0), favorite("weg2", 0), favorite("x", 0, of_set="weg")]
    press("B", "TAB")
    assert words(st) == ["Affe", "weg2", "x", "Ball"]
    st["favorites"] = [favorite(w, 0) for w in ("Affe", "Apfel", "Auto")] + [favorite("Ball", 0, "B")]
    press("B", "TAB")
    assert words(st) == ["Affe", "Apfel", "Auto", "Ball", "Baum"]          # no word that is there goes


def test_a_key_tells_the_pages(st):
    rev = server._fav_rev
    server.events.clear()
    server._handle_builtin("A")
    server._handle_builtin("TAB")
    told = [d for name, d in server.events if name == "favorites"]
    assert told == [{"boot": server.BOOT_ID, "rev": rev + 1, "favorites": [{"set": "eins", "letter": "A", "id": "id-Affe"}]}]
    assert get() == told[0]


# ── the page ─────────────────────────────────────────────────────────────────

def test_the_page_marks_and_takes_away(st):
    status, d = put("Apfel")
    assert status == 200 and d == {"ok": True, "changed": True, **get()}
    assert st["favorites"] == [favorite("Apfel", 1)] == on_disk()["favorites"]
    rev, server.events[:] = server._fav_rev, []
    assert put("Apfel")[1]["changed"] is False          # once more: nothing to do, nothing told
    assert server._fav_rev == rev and server.events == []
    assert put("Apfel", on=False)[1]["changed"] and st["favorites"] == [] == on_disk()["favorites"]
    assert [name for name, _ in server.events] == ["favorites"]
    assert put("Apfel", on=False)[1]["changed"] is False


def three(st):
    for w, letter in (("Affe", "A"), ("Ball", "B"), ("Auto", "A")):
        put(w, letter=letter, op="mark-" + w)
    st["favorites"] = [favorite("ant", 0, of_set="zwei")] + st["favorites"]


@pytest.mark.parametrize("word, letter", [("Affe", "A"), ("Ball", "B"), ("Auto", "A")])
@pytest.mark.parametrize("retried", [False, True])
def test_an_undo_puts_it_back_where_it_was(st, word, letter, retried):
    three(st)
    for _ in range(1 + retried):                        # the first answer was lost
        assert put(word, on=False, letter=letter, op="away")[1]["changed"] and word not in words(st)
    for _ in range(1 + retried):
        assert put(word, letter=letter, op="back", undo="away")[1]["changed"]
    assert words(st) == ["ant", "Affe", "Ball", "Auto"]
    put(word, on=False, letter=letter)                  # taken away again, by another page
    assert put(word, letter=letter, op="again", undo="away")[1]["changed"] is False and word not in words(st)      # undone once


@pytest.mark.parametrize("away", ["AB", "BA", "ABC", "CBA", "BCA", "CAB"])
@pytest.mark.parametrize("back", [1, -1])
def test_undos_of_two_pages_keep_the_order(st, away, back):
    three(st)
    which = {"A": ("Affe", "A"), "B": ("Ball", "B"), "C": ("Auto", "A")}
    for x in away:
        assert put(which[x][0], on=False, letter=which[x][1], op="away" + x)[1]["changed"]
    for x in away[::back]:
        assert put(which[x][0], letter=which[x][1], op="back" + x, undo="away" + x)[1]["changed"]
    assert words(st) == ["ant", "Affe", "Ball", "Auto"]


def test_a_word_marked_anew_has_its_own_place(st):
    three(st)
    put("Affe", on=False, op="one")                     # page 1
    put("Affe", op="two")                               # page 2 marks it again, and takes it away
    put("Affe", on=False, op="three")
    assert put("Affe", op="u1", undo="one")[1]["changed"] and words(st) == ["ant", "Affe", "Ball", "Auto"]
    assert put("Affe", op="u3", undo="three")[1]["changed"] is False
    put("Affe", on=False, op="four")
    assert put("Affe", op="u4", undo="three")[1]["changed"] and words(st) == ["ant", "Ball", "Auto", "Affe"]


def test_no_new_set_inherits_a_deleted_sets_favorites(st):
    def create(**body):
        r = asyncio.run(server._save_errors(Req(body), server.api_create_set))
        return r.status, json.loads(r.body)
    put("Affe")
    assert create(name="Kopie", duplicate_from="eins")[1]["id"] == "kopie"
    assert asyncio.run(server._save_errors(Req(None, "eins"), server.api_delete_set)).status == 200
    assert create(id="eins", name="Eins", duplicate_from="kopie")[0] == 409
    assert create(name="Eins", duplicate_from="kopie")[1]["id"] == "eins-2"
    assert words(st) == ["Affe"]
    row = json.loads(asyncio.run(server.api_set_backups(Req())).body)["rows"][0]
    req = Req({"set": "eins"})
    req.match_info = {"state_id": row["id"]}
    assert asyncio.run(server._save_errors(req, server.api_set_backup_restore)).status == 200
    st["active_set"] = "eins"
    server._new_place()
    assert keys() == ["Affe"]


def test_an_undo_never_marks_a_word_of_another_set_with_the_same_name(st, monkeypatch):
    def create(**body):
        return json.loads(asyncio.run(server._save_errors(Req(body), server.api_create_set)).body)
    put("Affe")
    create(name="Kopie", duplicate_from="eins")
    put("Affe", on=False, op="away")
    assert asyncio.run(server._save_errors(Req(None, "eins"), server.api_delete_set)).status == 200
    assert "gibt es schon" in create(id="eins", name="Eins", duplicate_from="kopie")["error"]
    assert create(name="Eins", duplicate_from="kopie")["id"] == "eins-2"
    monkeypatch.setattr(server, "_fav_ops", {})         # a restart: nobody names it any more
    assert create(name="Eins", duplicate_from="kopie")["id"] == "eins"
    assert put("Affe", op="back", undo="away")[1]["changed"] is False and words(st) == []


def test_the_order_remembered_is_bounded(st, monkeypatch):
    monkeypatch.setattr(server, "FAVORITES_KEPT", 3)
    st["sets"]["eins"]["letters"]["A"]["entries"] = [entry(f"A{n}") for n in range(20)]
    for n in range(20):
        put(f"A{n}")
        put(f"A{n}", on=False)
    put("A0")
    assert len(server._fav_order["eins"]) <= 7 and words(st) == ["A0"]


def test_an_undo_takes_away_what_it_marked(st):
    put("Affe", op="mark")
    put("Apfel", op="mark2")
    assert put("Affe", on=False, op="undo", undo="mark")[1]["changed"] and words(st) == ["Apfel"]


def test_an_undo_leaves_what_another_page_or_a_key_marked(st):
    put("Affe", op="one")
    assert put("Affe", op="two")[1]["changed"] is False                    # two pages: the second changed nothing
    assert put("Affe", on=False, op="u", undo="two")[1]["changed"] is False and words(st) == ["Affe"]
    put("Affe", on=False, op="away")
    put("Affe", op="three")                                                 # marked anew
    assert put("Affe", on=False, op="u1", undo="one")[1]["changed"] is False and words(st) == ["Affe"]
    press("A", "TAB", "TAB")                                                # away and on again, by the keyboard
    assert put("Affe", on=False, op="u3", undo="three")[1]["changed"] is False and words(st) == ["Affe"]
    assert put("Affe", op="u2", undo="away")[1]["changed"] is False         # there already
    assert put("Affe", on=False, op="u4", undo="unknown")[1]["changed"] is False and words(st) == ["Affe"]
    assert put("Affe", on=False)[1]["changed"] and words(st) == []          # no undo: simply away


def test_a_retry_after_another_change_changes_nothing_more(st):
    assert put("Affe", on=True, op="mark")[1]["changed"]
    put("Affe", on=False)
    d = put("Affe", on=True, op="mark")[1]                                  # the answer was lost
    assert d["changed"] and d["favorites"] == [] and words(st) == []
    assert put("Affe", on=False, op="u", undo="mark")[1]["changed"] is False


def test_an_undo_brings_back_an_eleventh(st):
    st["sets"]["eins"]["letters"]["A"]["entries"] = [entry(f"A{n}") for n in range(12)]
    st["favorites"] = [favorite(f"A{n}", n) for n in range(11)]
    assert put("A2", on=False, op="away")[1]["changed"] and len(st["favorites"]) == 10
    assert put("A2", op="fake", undo="unknown")[1]["changed"] is False and put("A11", op="other", undo="away")[1]["changed"] is False
    assert put("A11")[0] == 409
    assert put("A2", op="back", undo="away")[1]["changed"] and words(st) == [f"A{n}" for n in range(11)]
    put("A2", on=False)
    assert put("A2", op="back2", undo="away")[1]["changed"] is False and len(st["favorites"]) == 10        # undone once


def test_an_undo_while_the_word_or_its_set_is_gone(st):
    """Another page removed the word meanwhile, and brings it back later."""
    three(st)
    put("Ball", on=False, letter="B", op="away")
    gone = words_of(st, "B").pop(0)
    assert put("Ball", letter="B", op="new")[0] == 404
    assert put("Ball", letter="B", op="back", undo="away")[1]["changed"] and words(st) == ["ant", "Affe", "Ball", "Auto"]
    assert st["favorites"][2] == favorite("Ball", 0, "B") and keys() == ["Affe", "Auto"]
    words_of(st, "B").append(gone)
    assert keys() == ["Affe", "Ball", "Auto"]
    put("Affe", on=False, op="away2")
    one = st["sets"].pop("eins")
    assert put("Affe", op="new2")[0] == 404 and put("Affe", op="back2", undo="away2")[1]["changed"]
    st["sets"]["eins"] = one
    assert words(st) == ["ant", "Affe", "Ball", "Auto"]


def test_an_undo_after_a_restart(st, monkeypatch):
    three(st)
    put("Affe", on=False, op="away")
    monkeypatch.setattr(server, "_fav_ops", {}, raising=False)
    monkeypatch.setattr(server, "_fav_made", {}, raising=False)
    assert put("Affe", op="back", undo="away")[1]["changed"] is False
    assert put("Ball", on=False, letter="B", op="u", undo="mark-Ball")[1]["changed"] is False
    assert words(st) == ["ant", "Ball", "Auto"]


def test_the_changes_remembered_are_bounded(st, monkeypatch):
    monkeypatch.setattr(server, "FAV_OPS_KEPT", 3)
    for n in range(8):
        put("Affe", on=n % 2 == 0, op=f"o{n}")
    assert list(server._fav_ops) == ["o5", "o6", "o7"]


def test_a_word_that_is_off_can_be_a_favorite(st):
    words_of(st, "A")[1]["enabled"] = False
    assert put("Apfel")[0] == 200 and st["favorites"] == [favorite("Apfel", 1)]
    assert put("Auto")[0] == 200 and st["favorites"][1] == favorite("Auto", 1)


def test_what_the_page_may_not_send(st):
    for body in (ValueError("no json"), None, [], "x", {}, {"letter": "A", "id": "id-Affe"}, {"letter": "A", "id": 1, "on": True},
                 {"letter": 1, "id": "id-Affe", "on": True}, {"letter": "A", "id": "id-Affe", "on": 1},
                 {"letter": "A", "id": "id-Affe", "on": True, "op": 1}, {"letter": "A", "id": "id-Affe", "on": True, "op": ""},
                 {"letter": "A", "id": "id-Affe", "on": True, "op": "x" * 65}, {"letter": "A", "id": "id-Affe", "on": True, "undo": []}):
        r = asyncio.run(server._save_errors(Req(body), server.api_put_favorite))
        assert r.status == 400, body
    assert put("weg") == (404, {"error": "Das Wort gibt es nicht mehr", "error_code": "entry_gone"})
    assert put("Affe", letter="B") == (404, {"error": "Das Wort gibt es nicht mehr", "error_code": "entry_gone"})
    assert put("Affe", set_id="weg")[0] == 404
    assert "favorites" not in st or st["favorites"] == []
    st["favorites"] = [favorite("weg", 0)]
    assert put("weg", on=False)[0] == 200 and st["favorites"] == []       # one whose word is gone can be taken away


def test_a_favorite_that_cannot_be_saved_is_none(st, monkeypatch):
    put("Affe")
    before = json.dumps(st)

    def no(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(server.atomicwrite, "replace", no)
    rev, server.events[:] = server._fav_rev, []
    assert put("Apfel", op="o") == (500, server._SAVE_FAILED) and put("Affe", on=False, op="p") == (500, server._SAVE_FAILED)
    assert json.dumps(st) == before and server.events == [] and get()["rev"] == rev and server._fav_ops == {}


def test_a_key_never_plays_from_a_list_that_is_not_saved(st, monkeypatch):
    put("Affe")
    put("Ball", letter="B")
    keyboard = threading.Thread(target=lambda: server._handle_builtin("SHIFT_1"))

    def no(*a, **k):
        keyboard.start()
        keyboard.join(0.3)                              # the press, as far as it gets
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(server.atomicwrite, "replace", no)
    server.events.clear()
    assert put("Affe", on=False)[0] == 500
    keyboard.join(5)
    assert [d["word"] for name, d in server.events if name == "keypress"] == ["Affe"]


PRESSED = {"TAB": (["A"], ["Affe: Favorit 2"]), "SHIFT_1": ([], ["Ball"])}


@pytest.mark.parametrize("key", list(PRESSED))
@pytest.mark.parametrize("write", ["activate", "delete word"])
def test_a_key_in_a_write_that_fails(st, monkeypatch, key, write):
    """What a page is just writing may be taken back: Tab and Shift + digit wait and see what stands."""
    put("Ball", letter="B")
    before, said = PRESSED[key]
    press(*before)
    st["sets"]["zwei"]["letters"]["A"]["entries"][0]["id"] = "id-Ball"
    st["favorites"].append(favorite("Ball", 0, of_set="zwei"))
    keyboard = threading.Thread(target=lambda: server._handle_builtin(key))
    done = []

    def no(*a, **k):
        if not done:
            done.append(1)
            keyboard.start()
            keyboard.join(0.3)
            raise OSError(28, "No space left on device")
    monkeypatch.setattr(server.atomicwrite, "replace", lambda *a, **k: no() or ("rename", None))
    server.events.clear()

    if write == "activate":
        handler, req = server.api_activate_set, Req(set_id="zwei")
    else:
        handler, req = server.api_delete_entry_by_id, Req()
        req.match_info = {"set_id": "eins", "letter": "B", "entry_id": "id-Ball"}
    assert asyncio.run(server._save_errors(req, handler)).status == 500
    keyboard.join(5)
    assert [d["word"] for name, d in server.events if name == "keypress"] == said


@pytest.mark.parametrize("key, said", [("SHIFT_1", ["Affe"]), ("TAB", ["Affe: kein Favorit mehr"])])
def test_a_key_between_a_deletion_and_its_failing_save(st, monkeypatch, key, said):
    """The word was out of the list before the save took the lock: its key played the next favorite."""
    put("Affe")
    put("Ball", letter="B")
    press("A")
    keyboard = threading.Thread(target=lambda: server._handle_builtin(key))

    def fails(entries, snapshot):
        keyboard.start()
        keyboard.join(0.3)
        entries[:] = snapshot
        raise server._SaveFailed()
    monkeypatch.setattr(server, "_save_or_restore", fails)
    server.events.clear()
    req = Req()
    req.match_info = {"set_id": "eins", "letter": "A", "entry_id": "id-Affe"}
    assert asyncio.run(server._save_errors(req, server.api_delete_entry_by_id)).status == 500
    keyboard.join(5)
    assert [d["word"] for name, d in server.events if name == "keypress"] == said


def test_a_favorite_plays_the_word_as_it_stood(st, monkeypatch):
    """Right after it was chosen a page renames the word and cannot save it."""
    put("Affe")
    real, renamed = server._play_entry, []

    def no(*a, **k):
        renamed.append(words_of(st, "A")[0]["word"])
        real(*play)
        raise OSError(28, "No space left on device")

    def chosen(*a):
        nonlocal play
        play = a
        req = Req({"word": "Äpfel"})
        req.match_info = {"set_id": "eins", "letter": "A", "entry_id": "id-Affe"}
        assert asyncio.run(server._save_errors(req, server.api_patch_entry)).status == 500
    play = None
    monkeypatch.setattr(server.atomicwrite, "replace", no)
    monkeypatch.setattr(server, "_play_entry", chosen)
    server.events.clear()
    server._handle_builtin("SHIFT_1")
    assert renamed == ["Äpfel"] and words_of(st, "A")[0]["word"] == "Affe"
    assert [d["word"] for name, d in server.events if name == "keypress"] == ["Affe"]


@pytest.mark.parametrize("key, said", [("SHIFT_1", ["Affe"]), ("TAB", ["Affe: kein Favorit mehr"])])
def test_a_failing_switch_as_a_key_looks_for_the_set(st, monkeypatch, key, said):
    put("Affe")
    st["favorites"].append(favorite("ant", 0, of_set="zwei"))
    press("A")
    real, page, writing, go_on = server._active, [], threading.Event(), threading.Event()

    def no(*a, **k):
        writing.set()
        go_on.wait(5)
        raise OSError(28, "No space left on device")

    def active():
        if not page:                                    # the first look is the key's
            page.append(threading.Thread(target=lambda: asyncio.run(server._save_errors(Req(set_id="zwei"), server.api_activate_set))))
            page[0].start()
            writing.wait(0.3)                           # the switch, as far as it gets
        return real()
    with monkeypatch.context() as m:
        m.setattr(server.atomicwrite, "replace", no)
        m.setattr(server, "_active", active)
        server.events.clear()
        keyboard = threading.Thread(target=lambda: server._handle_builtin(key))
        keyboard.start()
        keyboard.join(1)
        go_on.set()
        keyboard.join(5)
        page[0].join(5)
    assert [d["word"] for name, d in server.events if name == "keypress"] == said and st["active_set"] == "eins"


def test_a_key_and_the_page_at_once(st):
    """Neither loses the other's: the list is read and replaced in one step."""
    def keyboard():
        for _ in range(40):
            server._toggle_favorite()
    press("A")
    t = threading.Thread(target=keyboard)
    t.start()
    for n in range(40):
        put("Ball", on=n % 2 == 0, letter="B")
    put("Ball", letter="B")
    t.join(10)
    assert words(st) == ["Ball"] and on_disk()["favorites"] == st["favorites"]


def test_the_routes():
    paths = {(r.method, r.resource.canonical) for r in server.create_app().router.routes()}
    assert ("GET", "/api/favorites") in paths and ("PUT", "/api/sets/{set_id}/favorites") in paths


# ── from before ──────────────────────────────────────────────────────────────

def test_favorites_from_before_become_their_words(st):
    words_of(st, "A")[0]["enabled"] = False             # the number counts the enabled words
    st["favorites"] = [{"letter": "B", "entry_index": 1}, {"letter": "A", "entry_index": 1}, {"letter": "Ö", "entry_index": 0}]
    server._migrate_favorites()
    assert st["favorites"] == [favorite("Baum", 1, "B"), favorite("Auto", 1), favorite("Öl", 0, "Ö")]
    assert keys() == ["Baum", "Auto", "Öl"]
    kept = json.dumps(st["favorites"])
    server._migrate_favorites()                         # every start
    assert json.dumps(st["favorites"]) == kept


def test_favorites_from_a_release_before_after_a_rollback(st):
    """Release 53 adds {letter, entry_index} and leaves the new ones as they are."""
    st["favorites"] = [favorite("Apfel", 1), {"letter": "B", "entry_index": 0}, {"letter": "A", "entry_index": 1}]
    words_of(st, "A").insert(0, entry("Aal"))
    server._migrate_favorites()
    assert st["favorites"] == [favorite("Apfel", 1), favorite("Ball", 0, "B"), favorite("Affe", 1)]


@pytest.mark.parametrize("stored, left", [
    ([], []), ({}, []), ("x", []), (None, None), ([None, 1, "x", {}, {"letter": "A"}, {"letter": 1, "entry_index": 0}], []),
    ([{"letter": "A", "entry_index": n} for n in (3, -1, True, "0", None)], []),
    ([{"letter": "Z", "entry_index": 0}], []),
    ([{"letter": "A", "entry_index": 0}] * 2, ["Affe"]),
    ([{"set": "eins", "letter": "A", "id": "id-weg"}], ["weg"])])
def test_favorites_that_are_none(st, stored, left):
    st["favorites"] = stored
    if stored is None:
        del st["favorites"]
    server._migrate_favorites()
    assert ("favorites" in st) == (left is not None)
    assert left is None or words(st) == left
    press("A", "TAB", "SHIFT_1")
    get()


@pytest.mark.parametrize("stored", [True, 1, 2.5, "x", {"A": 1}, None, [], [1, None], [{"letter": "A", "entry_index": 1}]])
def test_a_start_with_odd_favorites(st, stored):
    with open(server.SETTINGS_PATH, "w", encoding="utf-8") as f:
        json.dump({**st, "favorites": stored}, f)
    assert server.load_settings()["favorites"] == ([favorite("Apfel", 1)] if isinstance(stored, list) and stored and isinstance(stored[0], dict)
                                                   else None if stored is None else [])


def test_favorites_in_settings_without_sets(st):
    st["sets"], st["favorites"] = {}, [{"letter": "A", "entry_index": 0}]
    server._migrate_favorites()
    assert st["favorites"] == []
