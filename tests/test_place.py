"""The place in the words, and what "Nochmal" plays again (FUNK-116)."""
import copy
import json
import os

import pytest

import server


def entry(word, enabled=True):
    return {"id": f"id-{word}", "word": word, "enabled": enabled, "image": "", "tracks": {}}


def a_set(name, numbers=None, **letters):
    return {"name": name, "letters": {k: {"entries": [entry(w) for w in words]} for k, words in letters.items()},
            "numbers": numbers or {}}


def number(word, *images):
    return {"word": word, "tracks": {}, "backgrounds": [{"image": i, "enabled": True} for i in images]}


@pytest.fixture
def st(monkeypatch, tmp_path):
    st = {"volume": 50, "active_set": "eins", "random_sounds_enabled": False, "favorites": [], "sets": {
        "eins": a_set("Eins", {"5": number("fünf", "5a.png", "5b.png", "5c.png"), "6": number("sechs")},
                      A=["Affe", "Apfel", "Auto"], B=["Ball", "Baum"], Ö=["Öl"]),
        "zwei": a_set("Zwei", {"5": number("five", "x.png", "y.png")}, A=["ant", "apple"], C=["cat"], Z=["zoo"])}}
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(st))
    sounds = tmp_path / "sounds"
    sounds.mkdir()
    for f in ("hupe.mp3", "klick.mp3"):
        (sounds / f).write_bytes(b"x")
    for name, value in {"settings": st, "SETTINGS_PATH": str(path), "_settings_write_mode": None,
                        "letter_place": {}, "cycle_index": {}, "last_letter": None, "flat_pos": -1, "_place_set": None,
                        "_heard": None, "number_cycle_index": {}, "last_number": None, "display": None,
                        "SOUNDS_DIR": str(sounds), "startup_time": 0, "keyboard": None, "current_volume": 50}.items():
        monkeypatch.setattr(server, name, value, raising=False)
    monkeypatch.setattr(server, "events", [], raising=False)
    monkeypatch.setattr(server, "sounds", [], raising=False)
    monkeypatch.setattr(server, "sse_broadcast", lambda name, data: server.events.append((name, data)))
    monkeypatch.setattr(server, "play_sound_sequence", lambda files, *a, **k: server.sounds.append(files))
    return st


def favorite(word, n, letter="A", of_set="eins"):
    return {"set": of_set, "letter": letter, "id": f"id-{word}", "entry_index": n}


def press(*keys):
    """What is heard: the words (a number with its picture) of these presses."""
    out = []
    for key in keys:
        server.events.clear()
        server._handle_builtin(key)
        out += [d["word"] + (f"/{d['image']}" if d["image"] else "") for name, d in server.events if name == "keypress"]
    return out


# ── arrows ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("key, words", [
    ("RIGHT", ["Affe", "Apfel", "Auto", "Ball", "Baum", "Öl", "Affe"]),
    ("LEFT", ["Öl", "Baum", "Ball", "Auto", "Apfel", "Affe", "Öl"]),
    ("DOWN", ["Affe", "Ball", "Öl", "Affe"]),
    ("UP", ["Öl", "Ball", "Affe", "Öl"])])
def test_the_arrows_start_at_the_first_or_the_last(st, key, words):
    assert press(*[key] * len(words)) == words


@pytest.mark.parametrize("key, word", [("RIGHT", "ant"), ("LEFT", "zoo"), ("DOWN", "ant"), ("UP", "zoo")])
def test_the_arrows_start_anew_after_a_set_switch(st, key, word):
    assert press("B", "RIGHT") == ["Ball", "Baum"]
    server._activate_next_set()
    assert press(key) == [word]


def test_letters_and_arrows_share_the_place(st):
    assert press("B", "RIGHT", "RIGHT", "LEFT", "LEFT", "LEFT") == ["Ball", "Baum", "Öl", "Baum", "Ball", "Auto"]
    assert press("A", "B", "A", "B", "B") == ["Affe", "Ball", "Affe", "Ball", "Baum"]
    assert press("A", "DOWN", "A", "UP") == ["Affe", "Ball", "Affe", "Öl"]


def test_returning_to_a_letter_plays_the_word_it_was_at(st):
    assert press("A", "A", "B", "A", "A", "A") == ["Affe", "Apfel", "Ball", "Apfel", "Auto", "Affe"]


def words_of(st, letter):
    return st["sets"]["eins"]["letters"][letter]["entries"]


CHANGES = {
    "added before": lambda st: words_of(st, "A").insert(0, entry("Aal")),
    "added in a letter before": lambda st: st["sets"]["eins"]["letters"].update({"0A": {"entries": [entry("Null")]}}),
    "removed before": lambda st: words_of(st, "A").pop(0),
    "switched off before": lambda st: words_of(st, "A")[0].update(enabled=False),
    "the word itself removed": lambda st: words_of(st, "B").pop(0),
    "the word itself switched off": lambda st: words_of(st, "B")[0].update(enabled=False),
    "its letter emptied": lambda st: words_of(st, "B").clear(),
    "its letter gone": lambda st: st["sets"]["eins"]["letters"].pop("B"),
}


@pytest.mark.parametrize("change", list(CHANGES))
@pytest.mark.parametrize("key", ["RIGHT", "LEFT", "DOWN", "UP"])
def test_a_changed_word_list_moves_no_place(st, change, key):
    assert press("B") == ["Ball"]
    CHANGES[change](st)
    left_over = [e["word"] for e in st["sets"]["eins"]["letters"].get("B", {}).get("entries", []) if e["enabled"]]
    first = next(e["word"] for e in words_of(st, "A") if e["enabled"])
    after = [w for w in left_over if w != "Ball"] + ["Öl"]
    assert press(key) == [{"RIGHT": after[0], "LEFT": "Auto", "DOWN": "Öl", "UP": first}[key]]


@pytest.mark.parametrize("change, words", [
    (lambda e: e.insert(0, entry("Aal")), ["Auto", "Aal"]),
    (lambda e: e.pop(0), ["Auto", "Apfel"]),
    (lambda e: e[0].update(enabled=False), ["Auto", "Apfel"]),
    (lambda e: e.pop(1), ["Auto", "Affe"]),
    (lambda e: e[1].update(enabled=False), ["Auto", "Affe"]),
    (lambda e: e.pop(2), ["Affe", "Apfel"])])
def test_a_letter_goes_on_after_its_word(st, change, words):
    assert press("A", "A") == ["Affe", "Apfel"]
    change(words_of(st, "A"))
    assert press("A", "A") == words


def test_returning_to_a_letter_whose_word_is_gone(st):
    assert press("A", "A", "B") == ["Affe", "Apfel", "Ball"]
    words_of(st, "A").pop(1)
    assert press("A") == ["Auto"]


def test_words_without_ids(st):
    for letter in "AB":
        for e in words_of(st, letter):
            del e["id"]
    assert press("RIGHT", "RIGHT", "ENTER", "LEFT", "A", "B", "A") == ["Affe", "Apfel", "Apfel", "Affe", "Apfel", "Ball", "Apfel"]


def test_a_set_without_words(st):
    st["sets"]["eins"]["letters"] = {"A": {"entries": [entry("Affe", enabled=False)]}}
    assert press("RIGHT", "LEFT", "UP", "DOWN", "A", "ENTER", "TAB") == []


# ── Nochmal ──────────────────────────────────────────────────────────────────

def key_action(action, kid="F9"):
    server.events.clear()
    server._run_keymap_action(kid, action)


def test_again_is_what_was_heard(st):
    assert press("ENTER") == []
    assert press("A", "ENTER", "ENTER", "A", "ENTER") == ["Affe", "Affe", "Affe", "Apfel", "Apfel"]
    assert press("DOWN", "ENTER", "LEFT", "ENTER") == ["Ball", "Ball", "Auto", "Auto"]
    key_action({"action": "func", "func": "replay"})
    assert [d["word"] for _, d in server.events] == ["Auto"]


def test_again_after_a_number_is_the_number_with_its_picture(st):
    assert press("A", "5", "5", "ENTER", "ENTER") == ["Affe", "fünf/5a.png", "fünf/5b.png", "fünf/5b.png", "fünf/5b.png"]
    assert press("5", "ENTER") == ["fünf/5c.png", "fünf/5c.png"]             # the pictures go on where they were
    assert press("A", "ENTER", "6", "ENTER") == ["Apfel", "Apfel", "sechs", "sechs"]


def test_again_after_the_numbers_picture_is_gone(st):
    press("5", "5")
    st["sets"]["eins"]["numbers"]["5"]["backgrounds"][1]["enabled"] = False
    assert press("ENTER") == ["fünf/5a.png"]
    st["sets"]["eins"]["numbers"]["5"]["backgrounds"] = []
    assert press("ENTER") == ["fünf"]
    del st["sets"]["eins"]["numbers"]["5"]
    assert press("ENTER") == []


@pytest.mark.parametrize("action", [
    {"action": "sound", "file": "hupe.mp3", "volume": 80},
    {"action": "imgsound", "file": "hupe.mp3", "volume": 80, "image": "auto.png", "word": "Hupe"}])
def test_again_after_a_keys_own_sound(st, monkeypatch, action):
    shown = []

    class Display:
        def publish_letter(self, *a, **k):
            shown.append(a)
    monkeypatch.setattr(server, "display", Display())
    press("A")
    shown.clear()
    key_action(action)
    first, sounds = [d for _, d in server.events], copy.deepcopy(server.sounds)
    again = press("ENTER")
    assert len(first) == 1 and again == [d["word"] + (f"/{d['image']}" if d["image"] else "") for d in first]
    assert server.sounds == sounds * 2 == [[(os.path.join(server.SOUNDS_DIR, "hupe.mp3"), 80)]] * 2
    assert shown == ([("", "Hupe", "auto.png")] * 2 if action["action"] == "imgsound" else [])


def test_again_after_a_random_sound(st, monkeypatch):
    for word, f in (("Affe", "hupe.mp3"), ("Apfel", "klick.mp3")):
        e = next(e for e in words_of(st, "A") if e["word"] == word)
        e["tracks"] = {"DE": {"file": f, "enabled": True}}
    st["random_sounds_enabled"] = True
    press("A")
    server.sounds.clear()
    picks = iter([1, 0])
    monkeypatch.setattr(server.random, "choice", lambda paths: sorted(paths)[next(picks)])
    assert press("Q", "ENTER") == []
    assert server.sounds == [[os.path.join(server.SOUNDS_DIR, "klick.mp3")]] * 2


def test_again_moves_no_place(st):
    assert press("A", "5", "ENTER", "A", "B", "ENTER", "ENTER", "RIGHT", "ENTER", "RIGHT") == [
        "Affe", "fünf/5a.png", "fünf/5a.png", "Apfel", "Ball", "Ball", "Ball", "Baum", "Baum", "Öl"]


def test_again_after_a_changed_word_list(st):
    press("A", "A")
    words_of(st, "A").pop(0)
    assert press("ENTER") == ["Apfel"]
    words_of(st, "A")[0]["enabled"] = False
    assert press("ENTER") == []
    words_of(st, "A")[0]["enabled"] = True
    assert press("ENTER") == ["Apfel"]


@pytest.mark.parametrize("heard", ["A", "5", "key"])
def test_nothing_is_heard_again_after_a_set_switch(st, heard):
    if heard == "key":
        key_action({"action": "sound", "file": "hupe.mp3"})
    else:
        press(heard)
    server._activate_next_set()
    assert press("ENTER", "TAB") == []


def test_a_number_starts_at_its_first_picture_after_a_set_switch(st):
    assert press("5", "5") == ["fünf/5a.png", "fünf/5b.png"]
    server._activate_next_set()
    assert press("5", "5", "ENTER") == ["five/x.png", "five/y.png", "five/y.png"]


def test_a_number_pressed_before_the_switch_is_told(st):
    press("5", "5")
    server.settings["active_set"] = "zwei"              # switched, _new_place comes next
    assert press("ENTER") == []
    assert press("5") == ["five/x.png"]


# ── Favoriten ────────────────────────────────────────────────────────────────

def test_tab_marks_the_word_that_was_heard(st):
    assert press("A", "A", "TAB") == ["Affe", "Apfel", "Apfel: Favorit 1"]
    assert st["favorites"] == [favorite("Apfel", 1)]
    assert press("B", "SHIFT_1", "TAB") == ["Ball", "Apfel", "Apfel: kein Favorit mehr"]      # heard: the favorite
    assert st["favorites"] == []


def test_a_favorite_is_the_place(st):
    press("B", "B", "TAB", "A")
    assert press("SHIFT_1", "ENTER", "LEFT", "SHIFT_1", "RIGHT") == ["Baum", "Baum", "Ball", "Baum", "Öl"]
    assert press("SHIFT_2", "ENTER") == ["Öl"]          # there is no second one


@pytest.mark.parametrize("heard", ["5", "key"])
def test_tab_after_something_that_is_no_word_changes_nothing(st, heard):
    press("A")
    if heard == "key":
        key_action({"action": "sound", "file": "hupe.mp3"})
    else:
        press(heard)
    assert press("TAB") == ["Nur Wörter werden Favorit"]
    assert st["favorites"] == [] and [name for name, _ in server.events] == ["keypress"]


def test_tab_counts_the_words_that_are_on(st):
    words_of(st, "A")[0]["enabled"] = False
    press("A", "A", "TAB")
    assert st["favorites"] == [favorite("Auto", 1)]
    assert press("B", "SHIFT_1") == ["Ball", "Auto"]


# ── while a page changes something (gate round 1) ────────────────────────────

@pytest.mark.parametrize("key, word", [("A", "Auto"), ("RIGHT", "Auto"), ("LEFT", "Affe")])
def test_a_word_removed_during_a_press(st, monkeypatch, key, word):
    """The place was looked up in the list after the removal, the neighbour chosen from the one before."""
    press("A", "A")
    real = server._spot

    def removed(*a):
        if len(words_of(st, "A")) == 3:
            words_of(st, "A").pop(0)
        return real(*a)
    monkeypatch.setattr(server, "_spot", removed)
    assert press(key) == [word]


def test_a_word_switched_off_during_a_press(st, monkeypatch):
    press("A", "A")
    real = server._go

    def switched_off(*a):
        words_of(st, "A")[0]["enabled"] = False
        return real(*a)
    monkeypatch.setattr(server, "_go", switched_off)
    server.events.clear()
    server._handle_builtin("A")
    assert [(d["word"], d["entry_index"]) for _, d in server.events] == [("Auto", 2)]      # as it was when it was chosen


class SwitchAfter:
    """_place_lock, and the set is switched the moment it is released for the first time."""
    def __init__(self, lock):
        self.lock, self.done = lock, False

    def __enter__(self):
        return self.lock.__enter__()

    def __exit__(self, *a):
        self.lock.__exit__(*a)
        if not self.done:
            self.done = True
            server._activate_next_set()


def two_sets_with_tracks(st):
    """Set "eins" plays the German tracks only, "zwei" the English ones."""
    for of_set, kind in (("eins", "DE"), ("zwei", "EN")):
        s = st["sets"][of_set]
        s["track_order"] = [{"kind": k, "enabled": k == kind} for k in ("FX", "DE", "EN")]
        for e in (s["letters"]["A"]["entries"][0], s["numbers"]["5"]):
            e["tracks"] = {"DE": {"file": "hupe.mp3", "enabled": True}, "EN": {"file": "klick.mp3", "enabled": True}}
    st["favorites"] = [favorite("Affe", 0)]


PRESSES = pytest.mark.parametrize("key, before, word", [
    ("ENTER", "5", "fünf/5a.png"), ("ENTER", "A", "Affe"), ("5", None, "fünf/5a.png"), ("A", None, "Affe"),
    ("RIGHT", None, "Affe"), ("DOWN", None, "Affe"), ("SHIFT_1", None, "Affe")])


@PRESSES
def test_a_press_before_a_switch_plays_its_own_sets(st, monkeypatch, key, before, word):
    """The switch comes right after the press has chosen: its word, its picture and its set's tracks."""
    two_sets_with_tracks(st)
    if before:
        press(before)
    server.sounds.clear()
    with monkeypatch.context() as m:
        m.setattr(server, "_place_lock", SwitchAfter(server._place_lock))
        assert [w for w in press(key) if w != "Zwei"] == [word]
    assert server.sounds == [[(os.path.join(server.SOUNDS_DIR, "hupe.mp3"), 100)]]
    assert st["active_set"] == "zwei" and press("ENTER") == []


@PRESSES
def test_a_set_deleted_during_a_press_plays_its_own_tracks(st, monkeypatch, key, before, word):
    """The set goes while the press is choosing: the word was one of that set, the tracks those of the next."""
    two_sets_with_tracks(st)
    if before:
        press(before)
    server.sounds.clear()
    real, gone = server._own_place, []

    def deleted(*a):
        if not gone:
            gone.append(st["sets"].pop("eins"))          # api_delete_set takes it out before it comes to _new_place
            st["active_set"] = "zwei"
        return real(*a)
    with monkeypatch.context() as m:
        m.setattr(server, "_own_place", deleted)
        assert press(key) == [word]
    assert server.sounds == [[(os.path.join(server.SOUNDS_DIR, "hupe.mp3"), 100)]]
    server._new_place()
    assert press("ENTER") == [] and press("A") == ["ant"]


class DeletedMeanwhile(dict):
    """settings: the active set is deleted between a look at active_set and one at the sets."""
    armed = False

    def get(self, key, *a):
        if key == "sets" and self.armed and "eins" in self["sets"]:
            del self["sets"]["eins"]
        return super().get(key, *a)


@pytest.mark.parametrize("key, words", [("ENTER", []), ("TAB", []), ("5", ["five/x.png"]), ("A", ["ant"]), ("LEFT", ["zoo"])])
def test_a_set_deleted_as_a_press_looks_for_it(st, monkeypatch, key, words):
    """The id of the old set came with the next one's words: the place and what was heard went on in it."""
    settings = DeletedMeanwhile(st)
    monkeypatch.setattr(server, "settings", settings)
    press("A", "A", "5", "5")
    settings.armed = True
    assert press(key) == words and "eins" not in settings["sets"]
    settings["active_set"] = "zwei"                     # as api_delete_set does next
    server._new_place()
    assert press("ENTER") == [] and press("A") == ["ant"]


def test_the_active_set_does_not_exist(st):
    st["active_set"] = "weg"                            # the first one counts
    assert press("A", "A", "ENTER", "RIGHT", "5", "ENTER", "B", "TAB", "SHIFT_1") == [
        "Affe", "Apfel", "Apfel", "Auto", "fünf/5a.png", "fünf/5a.png", "Ball", "Ball: Favorit 1", "Ball"]
    key_action({"action": "sound", "file": "hupe.mp3"})
    server.sounds.clear()
    press("ENTER")
    assert len(server.sounds) == 1
    st["sets"] = {}
    assert press("A", "RIGHT", "DOWN", "5", "ENTER", "TAB", "SHIFT_1") == []


def test_a_random_sound_of_the_set_before_is_not_repeated(st, monkeypatch):
    words_of(st, "A")[0]["tracks"] = {"DE": {"file": "hupe.mp3", "enabled": True}}

    def chosen(paths):
        server._activate_next_set()
        return paths[0]
    monkeypatch.setattr(server.random, "choice", chosen)
    server._play_random_sound()
    server.sounds.clear()
    assert press("ENTER") == [] and server.sounds == []
