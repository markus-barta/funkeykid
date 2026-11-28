"""Keyboard profiles (FUNK-63): built-in data, geometry, validation, custom edits.

Run: python -m pytest tests/ (no evdev or hardware needed).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

import keymap as km  # noqa: E402
import profiles as pf  # noqa: E402


def _key(profile, slot):
    return next(k for k in pf.iter_keys(profile) if k["slot"] == slot)


# ── built-in profiles ────────────────────────────────────────────────────────


# ── custom profiles ──────────────────────────────────────────────────────────

def test_new_id_is_a_free_slug():
    assert pf.new_id("Meine Tastatur", {}) == "custom-meine-tastatur"
    assert pf.new_id("Meine Tastatur", {"custom-meine-tastatur": 1}) == "custom-meine-tastatur-2"
    assert pf.new_id("Größe ÄÖÜ", {}) == "custom-groesse-aeoeue"
    assert pf.new_id("!!!", {}) == "custom-tastatur"


def test_duplicate_is_a_deep_independent_copy():
    src = pf.BUILTIN["acme-bk03"]
    c = pf.duplicate(src, "custom-kids", "Kinder")
    assert (c["id"], c["name"], c["kind"], c["base"]) == ("custom-kids", "Kinder", "custom", "acme-bk03")
    c2 = pf.edit_key(c, "cut", {"label": "✂"})
    assert _key(c2, "cut")["label"] == "✂"
    assert _key(c, "cut")["label"] == "" and _key(src, "cut")["label"] == ""
    # a copy of a copy remembers the built-in it came from
    assert pf.duplicate(c, "custom-kids-2", "Kinder 2")["base"] == "acme-bk03"


@pytest.mark.parametrize("slot,patch", [
    ("cut", {"code": "cut"}), ("cut", {"w": True}), ("cut", {"fn": "line\nbreak"}), ("nope", {"label": "x"}),
])
def test_edit_key_rejects(slot, patch):
    c = pf.duplicate(pf.BUILTIN["acme-bk03"], "custom-k", "K")
    with pytest.raises(pf.ProfileError):
        pf.edit_key(c, slot, patch)


def test_old_shift_entries_are_ignored_but_can_be_deleted():
    """Review round 1: a LEFTSHIFT entry saved under FUNK-62 must not fire and must stay removable."""
    old = {"LEFTSHIFT": {"action": "func", "func": "volup"}, "CTRL+LEFTSHIFT": {"action": "none"}}
    assert km.resolve(old, "LEFTSHIFT") == (None, None)
    assert km.resolve(old, "LEFTSHIFT", ("LEFTCTRL",)) == (None, None)
    assert km.parse_key_id("LEFTSHIFT", allow_reserved=True) == ("LEFTSHIFT", ())
    with pytest.raises(km.KeymapError):
        km.parse_key_id("SHIFT_1", allow_reserved=True)    # never storable, so never deletable


def test_customs_skips_invalid_stored_profiles_and_mismatched_ids():
    good = pf.duplicate(pf.BUILTIN["mac-de"], "custom-m", "M")
    stored = {"custom-m": good, "custom-bad": {"id": "custom-bad", "rows": []}, "custom-other": dict(good)}
    out = pf.customs(stored)
    assert list(out) == ["custom-m"]
    assert pf.get("custom-m", out)["name"] == "M"
    assert pf.get("acme-bk03", out) is pf.BUILTIN["acme-bk03"]
    assert pf.get("custom-gone", out) is None
    assert [p["id"] for p in pf.all_profiles(out)] == list(pf.BUILTIN) + ["custom-m"]


# ── default kind (for colouring keys by their built-in role) ─────────────────


def test_lone_surrogates_cannot_reach_settings():
    """FUNK-43 review: JSON allows "\\ud800"; settings.json must stay UTF-8."""
    c = pf.duplicate(pf.BUILTIN["acme-bk03"], "custom-k", "K")
    with pytest.raises(pf.ProfileError):
        pf.edit_key(c, "cut", {"label": "\ud800"})
    with pytest.raises(pf.ProfileError):
        pf.rename(c, name="x\udfff")


def test_revision_grows_with_every_edit():
    """Review round 4: the UI installs a profile snapshot only if its rev is newer."""
    c = pf.duplicate(pf.BUILTIN["acme-bk03"], "custom-k", "K")
    assert c["rev"] == 0 and pf.render(c)["rev"] == 0 and pf.render(pf.BUILTIN["pc-de"])["rev"] == 0
    c1 = pf.edit_key(c, "cut", {"label": "a"})
    c2 = pf.rename(c1, name="K2")
    assert (c1["rev"], c2["rev"]) == (1, 2)
    assert pf.duplicate(c2, "custom-k2", "K3")["rev"] == 0
    assert pf.validate(dict(c2, rev=True))["rev"] == 0 and pf.validate(dict(c2, rev=-1))["rev"] == 0


def test_copy_name_fits_the_name_limit():
    """Review FUNK-64: "<long name> (Kopie)" must still be a valid name."""
    for prof in pf.BUILTIN.values():
        name = pf.copy_name(prof["name"])
        assert name.endswith(" (Kopie)") and len(name) <= pf.PROFILE_NAME_MAX
        pf.duplicate(prof, "custom-c", name)
