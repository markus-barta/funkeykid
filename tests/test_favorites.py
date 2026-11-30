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
    assert status == 200 and d["ok"] and d["at"] is None and d["favorites"] == get()["favorites"]
    assert st["favorites"] == [favorite("Apfel", 1)] == on_disk()["favorites"]
    rev, server.events[:] = server._fav_rev, []
    assert put("Apfel")[0] == 200                       # once more: nothing to do, nothing told
    assert server._fav_rev == rev and server.events == []
    assert put("Apfel", on=False)[1]["at"] == 0 and st["favorites"] == [] == on_disk()["favorites"]
    assert [name for name, _ in server.events] == ["favorites"]
    assert put("Apfel", on=False)[1]["at"] is None


def test_an_undo_puts_it_back_where_it_was(st):
    for w, letter in (("Affe", "A"), ("Ball", "B"), ("Auto", "A")):
        put(w, letter=letter)
    st["favorites"].insert(0, favorite("ant", 0, of_set="zwei"))
    for at, w, letter in ((0, "Affe", "A"), (1, "Ball", "B"), (2, "Auto", "A")):
        assert put(w, on=False, letter=letter)[1]["at"] == at
        put(w, letter=letter, at=at)
        assert words(st) == ["ant", "Affe", "Ball", "Auto"]
    assert put("Öl", letter="Ö", at=99)[0] == 200 and words(st)[-1] == "Öl"


def test_a_word_that_is_off_can_be_a_favorite(st):
    words_of(st, "A")[1]["enabled"] = False
    assert put("Apfel")[0] == 200 and st["favorites"] == [favorite("Apfel", 1)]
    assert put("Auto")[0] == 200 and st["favorites"][1] == favorite("Auto", 1)


def test_what_the_page_may_not_send(st):
    for body in (ValueError("no json"), None, [], "x", {}, {"letter": "A", "id": "id-Affe"}, {"letter": "A", "id": 1, "on": True},
                 {"letter": 1, "id": "id-Affe", "on": True}, {"letter": "A", "id": "id-Affe", "on": 1},
                 {"letter": "A", "id": "id-Affe", "on": True, "at": -1}, {"letter": "A", "id": "id-Affe", "on": True, "at": True},
                 {"letter": "A", "id": "id-Affe", "on": True, "at": "0"}):
        r = asyncio.run(server._save_errors(Req(body), server.api_put_favorite))
        assert r.status == 400, body
    assert put("weg") == (404, {"error": "entry not found"})
    assert put("Affe", letter="B") == (404, {"error": "entry not found"})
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
    assert put("Apfel") == (500, server._SAVE_FAILED) and put("Affe", on=False) == (500, server._SAVE_FAILED)
    assert json.dumps(st) == before and server.events == [] and get()["rev"] == rev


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


def test_favorites_in_settings_without_sets(st):
    st["sets"], st["favorites"] = {}, [{"letter": "A", "entry_index": 0}]
    server._migrate_favorites()
    assert st["favorites"] == []
