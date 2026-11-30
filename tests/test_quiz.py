"""Quiz mode engine (FUNK-39): pure state machine, no audio or aiohttp needed."""
import io
import os
import random
import sys
import wave

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

import quiz as qz  # noqa: E402

UNIVERSE = tuple("ABCDEFGHIJKLMNOPQRSTUVWXYZ") + ("Ä", "Ö", "Ü", "ß")


def entry(word, de=True, fx=True):
    clips = {"word": (f"{word}_de.mp3", 100) if de else None, "sound": (f"{word}_fx.mp3", 90) if fx else None}
    return {"word": word, "image": f"{word}.png", "clips": clips,
            "files": [c for c in (clips["sound"], clips["word"]) if c]}


class Rig:
    """A quiz with fake playback, display, scheduler and clock."""

    def __init__(self, pool=None, seed=1):
        self.pool_data = pool if pool is not None else {"A": [entry("affe")], "B": [entry("ball")],
                                                        "C": [entry("clown")]}
        self.played, self.shown, self.snaps, self.records, self.timers = [], [], [], [], []
        self.results = []
        self.t = 1000.0
        self.quiz = qz.Quiz(pool=self.pool, play=self.play, show=lambda *a: self.shown.append(a),
                            broadcast=self.snaps.append, record=self.records.append,
                            schedule=lambda d, fn, *a: self.timers.append((d, fn, a)),
                            result=lambda *a: self.results.append(a),
                            now=lambda: self.t, wall=lambda: self.t, rng=random.Random(seed))

    def pool(self, letters):
        return {k: v for k, v in self.pool_data.items() if not letters or k in letters}

    def play(self, clips, on_done):
        self.played.append((list(clips), on_done))

    def done(self, i=-1):
        """The playback i ends (naturally or cut short)."""
        self.played[i][1]()

    def fire(self, kind):
        """Run (and remove) the first pending timer whose function name contains ``kind``."""
        for i, (_, fn, args) in enumerate(self.timers):
            if kind in fn.__name__:
                del self.timers[i]
                fn(*args)
                return True
        return False

    def start(self, **cfg):
        self.quiz.start(qz.validate_config(cfg, UNIVERSE))

    @property
    def target(self):
        return self.quiz.question["letter"]

    def wrong_letter(self):
        return next(l for l in UNIVERSE if l != self.target)


# ── config ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw", [{"mode": "loud"}, {"questions": True}, {"letters": ["1"]}, []])
def test_config_rejects(raw):
    with pytest.raises(qz.QuizError):
        qz.validate_config(raw, UNIVERSE)


@pytest.mark.parametrize("mode,de,fx,want", [
    ("word", True, True, "word"), ("word", False, True, "sound"),
    ("sound", True, True, "sound"), ("sound", True, False, "word"),
])
def test_pick_clip(mode, de, fx, want):
    e = entry("x", de, fx)
    assert qz.pick_clip(e, mode, random.Random(0)) == e["clips"][want]


# ── the game loop ────────────────────────────────────────────────────────────


def test_right_answer_plays_jingle_then_entry_then_next_question():
    r = Rig()
    r.start()
    letter, files = r.target, r.quiz.question["files"]
    assert r.quiz.answer(letter) == "right"
    assert r.quiz.phase == "feedback"
    assert r.played[-1][0] == ["right"] + files
    assert r.shown[-1][:2] == ("right", letter)
    assert r.quiz.answer(letter) is None                # presses during feedback do nothing
    r.done()
    assert r.fire("_next_if")
    assert r.quiz.question["n"] == 2 and r.quiz.phase == "asking"
    s = r.quiz.session
    assert (s["correct"], s["first_try"], s["wrong"]) == (1, 1, 0)


def test_wrong_answer_retries_then_reveals():
    r = Rig()
    r.start()
    letter = r.target
    assert r.quiz.answer(r.wrong_letter()) == "wrong"
    assert r.played[-1][0] == ["wrong", r.quiz.question["clip"]]
    r.done()                                            # the question was played again
    assert r.quiz.phase == "asking" and r.quiz.question["tries"] == 1
    assert r.quiz.answer(r.wrong_letter()) == "revealed"
    assert r.shown[-1][:2] == ("revealed", letter)
    assert r.played[-1][0] == ["wrong"] + r.quiz.question["files"]
    r.done()
    assert r.fire("_next_if") and r.quiz.question["n"] == 2
    s = r.quiz.session
    assert (s["correct"], s["revealed"], s["wrong"]) == (0, 1, 2)
    assert s["letters"][letter] == {"right": 0, "wrong": 2}


def test_session_ends_after_its_questions_and_is_recorded():
    r = Rig()
    r.start(questions=5)
    for i in range(5):
        if i == 2:
            r.quiz.answer(r.wrong_letter())
            r.done()
        r.quiz.answer(r.target)
        r.done()
        r.fire("_next_if")
    assert not r.quiz.active and r.quiz.phase == "idle"
    (rec,) = r.records
    assert (rec["answered"], rec["correct"], rec["first_try"], rec["wrong"], rec["reason"]) == (5, 5, 4, 1, "fertig")
    assert r.quiz.last == rec and r.snaps[-1]["last"] == rec and not r.snaps[-1]["active"]
    assert r.shown[-1] == ("done", "5/5", "super", "") and r.played[-1][0] == ["done"]


def test_stop_records_only_answered_sessions_and_silences():
    r = Rig()
    r.start()
    r.quiz.stop()
    assert r.records == [] and r.played[-1][0] == [] and not r.quiz.active
    r.start()
    r.quiz.answer(r.target)
    r.quiz.stop()
    assert len(r.records) == 1 and r.records[0]["reason"] == "gestoppt" and r.records[0]["answered"] == 1


def test_start_twice_or_without_letters_fails():
    r = Rig()
    r.start()
    with pytest.raises(qz.QuizError):
        r.start()
    r2 = Rig(pool={})
    with pytest.raises(qz.QuizError):
        r2.start()
    assert not r2.quiz.active


# ── late callbacks and timers never act on a newer state ────────────────────


def test_reminder_repeats_the_question_after_silence():
    r = Rig()
    r.start(remind_seconds=10)
    plays = len(r.played)
    r.done()                                            # question played: the reminder is armed
    delay = next(d for d, fn, _ in r.timers if fn.__name__ == "_on_remind")
    assert delay == 10
    r.t += 10
    assert r.fire("_on_remind")
    assert len(r.played) == plays + 1 and r.played[-1][0] == [r.quiz.question["clip"]]
    r.done()
    r.t += 10
    assert r.fire("_on_remind")
    r.done()
    assert not any(fn.__name__ == "_on_remind" for _, fn, _ in r.timers)   # MAX_REMINDERS reached


def test_repeat_replays_the_question_only_while_asking():
    r = Rig()
    r.start()
    r.quiz.repeat()
    assert r.played[-1][0] == [r.quiz.question["clip"]]
    r.quiz.answer(r.target)
    n = len(r.played)
    r.quiz.repeat()
    assert len(r.played) == n


# ── help after a wrong try; the question stays on the display (FUNK-112) ─────

@pytest.mark.parametrize("letter,image", [(True, True), (True, False), (False, True)])
def test_a_wrong_try_shows_the_letter_to_look_for(letter, image):
    r = Rig()
    r.start(hint_letter=letter, hint_image=image)
    picture = f"{r.quiz.question['word']}.png" if image else ""
    assert r.shown == [("question", "?", "", picture)]          # never before a wrong try
    assert r.quiz.answer(r.wrong_letter()) == "wrong"
    assert r.shown[1:] == [("help", r.target, "", picture) if letter else ("question", "?", "", picture)]
    r.done()
    r.quiz.repeat()
    assert r.shown[-1] == r.shown[1]                            # the help stays for this question …
    r.quiz.answer(r.target)
    r.done()
    r.fire("_next_if")
    assert r.shown[-1][:2] == ("question", "?")                 # … and ends with it


def test_help_is_on_unless_turned_off():
    old = {"mode": "word", "questions": 10, "letters": [], "hint_image": True, "remind_seconds": 0}
    assert qz.validate_config(old, UNIVERSE)["hint_letter"] is True        # settings from before FUNK-112
    assert qz.validate_config({"hint_letter": False}, UNIVERSE)["hint_letter"] is False
    with pytest.raises(qz.QuizError):
        qz.validate_config({"hint_letter": 1}, UNIVERSE)


def test_the_right_letter_counts_while_the_question_is_played_again():
    r = Rig()
    r.start(questions=0)
    first = r.target
    assert r.quiz.answer(r.wrong_letter()) == "wrong"
    retry = len(r.played) - 1
    assert r.quiz.answer(r.wrong_letter()) is None              # hitting all keys does not use up the second try
    assert r.quiz.question["tries"] == 1 and len(r.played) == retry + 1
    assert r.quiz.answer(first, "keyboard") == "right"
    assert r.quiz.answer(first, "keyboard") is None             # once
    r.done(retry)                                               # the cut-short retry ends late
    assert r.quiz.phase == "feedback" and r.quiz.answer(first) is None
    s = r.quiz.session
    assert (s["correct"], s["first_try"], s["wrong"]) == (1, 0, 1)
    assert r.results == [(first, True, False, "keyboard")]      # a helped answer is not a first try
    r.done()
    r.fire("_next_if")
    assert r.quiz.question["n"] == 2


def test_an_open_question_is_shown_again_before_the_display_goes_idle():
    r = Rig()
    r.start()
    delay = [d for d, fn, _ in r.timers if fn.__name__ == "_on_show"]
    assert delay == [qz.SHOW_AGAIN_SECONDS] and delay[0] < 10
    for n in (2, 3):
        assert r.fire("_on_show") and len(r.shown) == n and r.shown[-1] == r.shown[0]
    r.quiz.repeat()                                             # shows at once; only this showing is renewed
    assert len(r.shown) == 4
    r.fire("_on_show")                                          # the older showing's timer
    assert len(r.shown) == 4
    r.fire("_on_show")
    assert len(r.shown) == 5
    r.quiz.answer(r.wrong_letter())                             # help, renewed while the question is played again
    r.fire("_on_show")                                          # stale
    assert len(r.shown) == 6
    r.fire("_on_show")
    assert len(r.shown) == 7 and r.shown[-1][0] == "help"
    r.done()
    r.fire("_on_show")                                          # … and when the child may answer again
    assert len(r.shown) == 8 and r.shown[-1][0] == "help"


def test_the_reminder_shows_the_question_too():
    r = Rig()
    r.start(remind_seconds=10)
    r.done()
    r.t += 10
    n = len(r.shown)
    assert r.fire("_on_remind") and len(r.shown) == n + 1 and r.shown[-1] == r.shown[0]


@pytest.mark.parametrize("how", ["right", "revealed", "right while played again", "stop"])
def test_nothing_is_shown_over_an_ended_question(how):
    r = Rig()
    r.start()
    if how != "stop":
        if how != "right":
            r.quiz.answer(r.wrong_letter())
        if how == "revealed":
            r.done()
            r.quiz.answer(r.wrong_letter())
        else:
            r.quiz.answer(r.target)
    else:
        r.quiz.stop()
    n, kind = len(r.shown), r.shown[-1][0]
    while r.fire("_on_show"):
        pass
    assert len(r.shown) == n and kind == {"stop": "question"}.get(how, how.split()[0])


# ── jingles ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", list(qz.JINGLES))
def test_jingles_are_short_valid_wavs(name):
    data = qz.jingle_wav(name)
    assert data == qz.jingle_wav(name)                  # deterministic
    with wave.open(io.BytesIO(data)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 22050)
        seconds = w.getnframes() / w.getframerate()
    assert 0.3 < seconds < 1.5


# ── progress hook (FUNK-40) ──────────────────────────────────────────────────

def test_each_ended_question_is_reported_once_with_its_origin():
    r = Rig()
    r.start(questions=0)
    first = r.target
    assert r.quiz.answer(first, "keyboard") == "right"                 # right on the first try
    r.done(); r.fire("next_if")
    second = r.target
    assert r.quiz.answer(r.wrong_letter(), "keyboard") == "wrong"      # a wrong try is not an end
    assert r.results == [(first, True, True, "keyboard")]
    r.done()
    assert r.quiz.answer(second, "test") == "right"                    # right on the second try
    r.done(); r.fire("next_if")
    third = r.target
    r.quiz.answer(r.wrong_letter())
    r.done()
    assert r.quiz.answer(r.wrong_letter()) == "revealed"
    r.done(); r.fire("next_if")
    r.quiz.stop()                                                      # a stopped question is not reported
    assert r.results == [(first, True, True, "keyboard"), (second, True, False, "test"),
                         (third, False, False, None)]


def test_start_asks_a_question_with_its_clip_and_a_hint_picture():
    r = Rig()
    r.start()
    q = r.quiz.question
    assert r.quiz.phase == "asking" and q["n"] == 1
    assert r.played[-1][0] == [r.pool_data[q["letter"]][0]["clips"]["word"]]
    assert r.shown[-1] == ("question", "?", "", f"{q['word']}.png")
    snap = r.snaps[-1]
    assert snap["active"] and snap["question"]["letter"] == q["letter"] and snap["rev"] == r.quiz.rev


def test_restart_ignores_the_old_sessions_timers():
    r = Rig()
    r.start()
    r.quiz.answer(r.target)
    r.done()                                            # schedules _next_if for session 1
    r.quiz.stop()
    r.start()
    n = r.quiz.question["n"]
    r.fire("_next_if")
    assert r.quiz.question["n"] == n == 1


def test_repeat_voids_the_cut_short_playback_and_its_reminder():
    """Enter during a long question: the cut-short clip's end must not arm a reminder that
    would interrupt the replay; the replay arms its own."""
    r = Rig()
    r.start(remind_seconds=10)
    cut = len(r.played) - 1
    r.quiz.repeat()
    r.done(cut)                                         # the cut-short clip ends late
    assert not any(fn.__name__ == "_on_remind" for _, fn, _ in r.timers)
    r.done()                                            # the replay ends
    assert sum(fn.__name__ == "_on_remind" for _, fn, _ in r.timers) == 1


def test_a_single_letter_may_repeat():
    r = Rig(pool={"A": [entry("affe"), entry("apfel")]})
    r.start(questions=5)
    for _ in range(4):
        assert r.target == "A"
        r.quiz.answer("A")
        r.done()
        r.fire("_next_if")


def test_letter_subset():
    r = Rig()
    r.start(letters=["B"], questions=0)
    for _ in range(5):
        assert r.target == "B"
        r.quiz.answer("B")
        r.done()
        r.fire("_next_if")


def test_inactivity_ends_the_session():
    r = Rig()
    r.start()
    r.quiz.answer(r.target)
    r.t += qz.INACTIVE_STOP_SECONDS - 1
    assert r.fire("_on_watch") and r.quiz.active        # not yet: watched again
    r.t += 1
    assert r.fire("_on_watch") and not r.quiz.active
    assert r.records[0]["reason"] == "inaktiv"


# ── rounds: each letter and each word once before any comes again (FUNK-122) ──

def _ask(r, n, stop_every=0, **cfg):
    """n questions answered right, over several quizzes; what came: [(letter, word)]."""
    came = []
    while len(came) < n:
        if not r.quiz.active:
            r.start(questions=0, **cfg)
        came.append((r.target, r.quiz.question["word"]))
        r.quiz.answer(r.target)
        if len(came) == n or (stop_every and len(came) % stop_every == 0):
            r.quiz.stop()                                               # before the next question is up
        else:
            r.done()
            r.fire("_next_if")
    return came


def _thirty():
    return {l: [entry(f"{l}1"), entry(f"{l}2"), entry(f"{l}3")] for l in UNIVERSE}


@pytest.mark.parametrize("seed", range(8))
@pytest.mark.parametrize("stop_every", [0, 10, 7, 1])
def test_every_letter_comes_once_before_any_comes_again(seed, stop_every):
    r = Rig(pool=_thirty(), seed=seed)
    letters = [l for l, _ in _ask(r, 90, stop_every)]
    for i in range(0, 90, 30):
        assert sorted(letters[i:i + 30]) == sorted(UNIVERSE)
    assert all(a != b for a, b in zip(letters, letters[1:]))            # also from one round to the next
    assert letters[:30] != letters[30:60]                               # a new order


@pytest.mark.parametrize("seed", range(8))
def test_every_word_of_a_letter_comes_once_before_it_comes_again(seed):
    r = Rig(pool=_thirty(), seed=seed)
    came = _ask(r, 180, 10)
    for letter in UNIVERSE:
        words = [w for l, w in came if l == letter]
        assert len(words) == 6
        assert len(set(words[:3])) == len(set(words[3:])) == 3


def test_a_revealed_letter_has_come_a_stopped_one_has_not():
    r = Rig(pool=_thirty(), seed=3)
    r.start(questions=0)
    revealed = r.target
    for _ in range(qz.MAX_TRIES):
        r.quiz.answer(r.wrong_letter())
        r.done()
    r.fire("_next_if")
    stopped = r.target
    r.quiz.answer(r.wrong_letter())                                     # one wrong try, then the parent stops it
    r.quiz.stop()
    letters = [l for l, _ in _ask(r, 29)]
    assert sorted(letters) == sorted(set(UNIVERSE) - {revealed})        # the rest of the round, with the stopped one
    assert letters[0] != stopped


def test_a_choice_of_letters_has_its_own_rounds_and_leaves_the_others():
    r = Rig(pool=_thirty(), seed=5)
    first = [l for l, _ in _ask(r, 10)]
    chosen = [first[0], first[1], next(l for l in UNIVERSE if l not in first)]
    some = [l for l, _ in _ask(r, 7, letters=chosen)]
    assert some[0] == chosen[2]                                         # the one still to come
    assert set(some[1:4]) == set(some[4:7]) == set(chosen)
    rest = [l for l, _ in _ask(r, 19)]
    assert sorted(rest) == sorted(set(UNIVERSE) - set(first) - {chosen[2]})


def test_another_set_never_leaves_the_quiz_without_a_question():
    r = Rig(pool={"A": [entry("affe")], "B": [entry("ball")]})
    assert {l for l, _ in _ask(r, 2)} == {"A", "B"}
    r.pool_data = {"A": [entry("apfel")], "C": [entry("clown")]}        # A and B have come, C has not
    came = _ask(r, 3)
    assert came[0] == ("C", "clown") and ("A", "apfel") in came
    r.pool_data = {"A": [entry("apfel")]}
    assert _ask(r, 2) == [("A", "apfel")] * 2
    r.pool_data = {"A": [entry(""), entry("")]}                         # words without a text
    assert _ask(r, 3) == [("A", "")] * 3
