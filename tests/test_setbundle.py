"""Set export / import as ZIP (FUNK-43): round trip, conflicts, hostile files.

Run: python -m pytest tests/ (no hardware needed; uses temp dirs).
"""
import io
import json
import os
import sys
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

import setbundle as sb  # noqa: E402


def _set():
    return {
        "name": "Tiere", "description": "für Lena",
        "letters": {
            "A": {"entries": [
                {"word": "Affe", "image": "a_affe.png", "enabled": True, "_imageDesc": "a cheeky monkey",
                 "tracks": {"FX": {"file": "a_affe.mp3", "enabled": True, "prompt": "Affe kreischt", "volume": 140},
                            "DE": {"file": "a_affe_de.mp3", "enabled": False, "prompt": "Affe", "volume": 80}}},
                {"word": "Ameise", "image": "", "enabled": False, "tracks": {}},
            ]},
            "Ä": {"entries": [{"word": "Äpfel", "image": "ae.png", "enabled": True,
                               "tracks": {"EN": {"file": "apples_en.mp3", "enabled": True, "prompt": "apples", "volume": 100}}}]},
        },
        "numbers": {
            "3": {"word": "Drei Enten", "image_subject": "three ducks",
                  "tracks": {"DE": {"file": "drei.mp3", "enabled": True, "prompt": "Drei Enten", "volume": 120}},
                  "backgrounds": [{"image": "bg_teich.png", "enabled": True}, {"image": "bg_wiese.png", "enabled": False}]},
        },
        "track_order": [{"kind": "DE", "enabled": True}, {"kind": "FX", "enabled": True}, {"kind": "EN", "enabled": False}],
    }


FILES = {"sounds": {"a_affe.mp3": b"AFFE-FX", "a_affe_de.mp3": b"AFFE-DE", "apples_en.mp3": b"APPLES", "drei.mp3": b"DREI"},
         "images": {"a_affe.png": b"PNG-AFFE", "ae.png": b"PNG-AE", "bg_teich.png": b"PNG-TEICH", "bg_wiese.png": b"PNG-WIESE"}}


@pytest.fixture
def dirs(tmp_path):
    def make(name, files=FILES):
        base = tmp_path / name
        for folder in ("sounds", "images"):
            (base / folder).mkdir(parents=True)
            for fname, data in files.get(folder, {}).items():
                (base / folder / fname).write_bytes(data)
        return str(base / "sounds"), str(base / "images")
    return make


def _export(dirs, tmp_path, set_data=None):
    snd, img = dirs("src")
    body = sb.build_zip("tiere", set_data or _set(), snd, img, "test")
    path = tmp_path / "set.zip"
    path.write_bytes(body)
    return str(path)


def _import(path, snd, img, resolutions=None):
    set_data, members = sb.read_zip(path)
    data, summary, txn = sb.apply(path, set_data, members, snd, img, resolutions)
    txn.commit()
    return data, summary


# ── AC4: round trip ──────────────────────────────────────────────────────────

def test_round_trip_preserves_tracks_prompts_volume_backgrounds_and_files(dirs, tmp_path):
    path = _export(dirs, tmp_path)
    snd, img = dirs("dst", files={})
    set_data, members = sb.read_zip(path)
    plan = sb.plan(path, set_data, members, snd, img)
    assert {f["status"] for f in plan} == {"new"} and len(plan) == 8
    imported, summary, txn = sb.apply(path, set_data, members, snd, img)
    txn.commit()
    assert imported == sb.clean_set(_set())
    a = imported["letters"]["A"]["entries"][0]
    assert a["tracks"]["FX"] == {"file": "a_affe.mp3", "enabled": True, "prompt": "Affe kreischt", "volume": 140}
    assert a["tracks"]["DE"]["enabled"] is False and a["_imageDesc"] == "a cheeky monkey"
    assert imported["numbers"]["3"]["backgrounds"][1] == {"image": "bg_wiese.png", "enabled": False}
    assert imported["track_order"][0] == {"kind": "DE", "enabled": True}
    for folder, base in (("sounds", snd), ("images", img)):
        for fname, data in FILES[folder].items():
            assert open(os.path.join(base, fname), "rb").read() == data
    assert len(summary["written"]) == 8 and not summary["renamed"] and not summary["missing"]


def test_export_lists_missing_files_and_never_fails_on_stored_data(dirs, tmp_path):
    snd, img = dirs("src", files={"sounds": {"a_affe.mp3": b"X"}})
    odd = _set()
    odd["letters"]["A"]["entries"][1]["image"] = "../../etc/passwd"     # a stored oddity
    body = sb.build_zip("tiere", odd, snd, img)
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        manifest = json.loads(z.read(sb.MANIFEST))
        assert sorted(z.namelist()) == [sb.MANIFEST, "sounds/a_affe.mp3"]
    assert "images/../../etc/passwd" in manifest["missing"] and "sounds/drei.mp3" in manifest["missing"]


# ── conflicts: rename (default) / keep / overwrite; identical files are reused ─

def test_conflicts_and_identical_files(dirs, tmp_path):
    path = _export(dirs, tmp_path)
    snd, img = dirs("dst", files={"sounds": {"a_affe.mp3": b"OTHER", "drei.mp3": b"DREI", "a_affe_de.mp3": b"OLD-DE"},
                                  "images": {"a_affe.png": b"OTHER-PNG", "a_affe-2.png": b"TAKEN"}})
    set_data, members = sb.read_zip(path)
    status = {f["path"]: f["status"] for f in sb.plan(path, set_data, members, snd, img)}
    assert status["sounds/a_affe.mp3"] == "conflict" and status["sounds/drei.mp3"] == "same"
    assert status["images/a_affe.png"] == "conflict" and status["images/ae.png"] == "new"
    imported, summary, txn = sb.apply(path, set_data, members, snd, img,
                                      {"sounds/a_affe_de.mp3": "overwrite", "images/a_affe.png": "keep"})
    txn.commit()
    assert not [f for f in os.listdir(snd) if f.startswith(".import-")]    # no temp files or backups left
    a = imported["letters"]["A"]["entries"][0]
    # default rename: stored next to the existing file, reference rewritten
    assert a["tracks"]["FX"]["file"] == "a_affe-2.mp3"
    assert open(os.path.join(snd, "a_affe-2.mp3"), "rb").read() == b"AFFE-FX"
    assert open(os.path.join(snd, "a_affe.mp3"), "rb").read() == b"OTHER"          # untouched
    # overwrite: same name, new content
    assert a["tracks"]["DE"]["file"] == "a_affe_de.mp3" and open(os.path.join(snd, "a_affe_de.mp3"), "rb").read() == b"AFFE-DE"
    # keep: reference stays, the existing file stays
    assert a["image"] == "a_affe.png" and open(os.path.join(img, "a_affe.png"), "rb").read() == b"OTHER-PNG"
    assert summary["renamed"] == {"sounds/a_affe.mp3": "a_affe-2.mp3"}
    assert "sounds/drei.mp3" in summary["reused"] and summary["kept"] == ["images/a_affe.png"]
    assert summary["overwritten"] == ["sounds/a_affe_de.mp3"]


def test_rename_skips_names_already_taken(dirs, tmp_path):
    path = _export(dirs, tmp_path)
    snd, img = dirs("dst", files={"sounds": {"drei.mp3": b"X", "drei-2.mp3": b"Y"}})
    imported, summary = _import(path, snd, img)
    assert imported["numbers"]["3"]["tracks"]["DE"]["file"] == "drei-3.mp3"


# ── hostile or broken files ──────────────────────────────────────────────────

def _zip(tmp_path, members, manifest=None, fmt=sb.FORMAT):
    path = tmp_path / "evil.zip"
    with zipfile.ZipFile(path, "w") as z:
        if manifest is not False:
            z.writestr(sb.MANIFEST, json.dumps(manifest or {"format": fmt, "set": _set()}))
        for name, data in members.items():
            z.writestr(name, data)
    return str(path)


@pytest.mark.parametrize("member", ["../evil.mp3", "sounds/../../evil.mp3", "/etc/evil.mp3", "other/x.mp3",
                                    "sounds/.hidden.mp3", "sounds/x.exe", "images/x.mp3", "sounds/sub/x.mp3",
                                    "sounds\\..\\x.mp3"])
def test_unexpected_or_traversing_members_are_rejected(tmp_path, member):
    with pytest.raises(sb.BundleError):
        sb.read_zip(_zip(tmp_path, {member: b"x"}))


@pytest.mark.parametrize("bad_set", [
    {"letters": {"A": {"entries": [{"image": "../x.png"}]}}},
    {"letters": {"A": {"entries": [{"tracks": {"FX": {"file": "/etc/passwd.mp3"}}}]}}},
    {"numbers": {"3": {"backgrounds": [{"image": "x.svg"}]}}},
    {"letters": {"/": {"entries": []}}},
    {"letters": {"A": {"entries": ["not an object"]}}},
    {"letters": {str(i): {"entries": []} for i in range(sb.MAX_LETTERS + 1)}},
])
def test_malformed_sets_are_rejected(tmp_path, bad_set):
    raw = dict(_set(), **bad_set)
    with pytest.raises(sb.BundleError):
        sb.read_zip(_zip(tmp_path, {}, {"format": sb.FORMAT, "set": raw}))


def test_not_a_set_file(tmp_path):
    for path in (_zip(tmp_path, {}, manifest=False), _zip(tmp_path, {}, fmt="something.else")):
        with pytest.raises(sb.BundleError):
            sb.read_zip(path)
    (tmp_path / "plain.zip").write_bytes(b"not a zip at all")
    with pytest.raises(sb.BundleError):
        sb.read_zip(str(tmp_path / "plain.zip"))
    path = tmp_path / "badjson.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(sb.MANIFEST, "{not json")
    with pytest.raises(sb.BundleError):
        sb.read_zip(str(path))


def test_size_and_count_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(sb, "MAX_FILE_BYTES", 10)
    with pytest.raises(sb.BundleError):
        sb.read_zip(_zip(tmp_path, {"sounds/a_affe.mp3": b"x" * 11}))
    monkeypatch.setattr(sb, "MAX_FILE_BYTES", 1000)
    monkeypatch.setattr(sb, "MAX_TOTAL_BYTES", 15)
    with pytest.raises(sb.BundleError):
        sb.read_zip(_zip(tmp_path, {"sounds/a_affe.mp3": b"x" * 10, "sounds/drei.mp3": b"x" * 10}))
    monkeypatch.setattr(sb, "MAX_MEMBERS", 2)
    with pytest.raises(sb.BundleError):
        sb.read_zip(_zip(tmp_path, {"sounds/a_affe.mp3": b"1", "sounds/drei.mp3": b"2"}))


# ── review round 1: atomic import, rollback, concurrent writers, surrogates, central directory ──

def _corrupt(path, member):
    """Flip a byte inside a stored member's data: its CRC no longer matches."""
    with zipfile.ZipFile(path) as z:
        info = z.getinfo(member)
    data = bytearray(open(path, "rb").read())
    start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
    data[start] ^= 0xFF
    open(path, "wb").write(bytes(data))


def test_a_damaged_member_fails_at_preview_and_import_changes_nothing(dirs, tmp_path):
    path = _export(dirs, tmp_path)
    _corrupt(path, "sounds/drei.mp3")
    snd, img = dirs("dst", files={"sounds": {"a_affe.mp3": b"OTHER"}})
    set_data, members = sb.read_zip(path)               # the manifest is fine
    with pytest.raises(sb.BundleError, match="beschädigt"):
        sb.plan(path, set_data, members, snd, img)       # preview reads every member
    with pytest.raises(sb.BundleError):
        sb.apply(path, set_data, members, snd, img, {"sounds/a_affe.mp3": "overwrite"})
    assert sorted(os.listdir(snd)) == ["a_affe.mp3"] and open(os.path.join(snd, "a_affe.mp3"), "rb").read() == b"OTHER"
    assert os.listdir(img) == []


def test_rollback_restores_overwritten_and_removes_created_files(dirs, tmp_path):
    path = _export(dirs, tmp_path)
    snd, img = dirs("dst", files={"sounds": {"a_affe.mp3": b"OTHER"}})
    set_data, members = sb.read_zip(path)
    _, summary, txn = sb.apply(path, set_data, members, snd, img, {"sounds/a_affe.mp3": "overwrite"})
    assert open(os.path.join(snd, "a_affe.mp3"), "rb").read() == b"AFFE-FX" and len(summary["written"]) == 7
    txn.rollback()                                       # e.g. the settings could not be saved
    assert sorted(os.listdir(snd)) == ["a_affe.mp3"] and open(os.path.join(snd, "a_affe.mp3"), "rb").read() == b"OTHER"
    assert os.listdir(img) == []


def test_a_file_appearing_during_the_import_is_never_overwritten(dirs, tmp_path, monkeypatch):
    """Planned as new, but an upload creates the same name before publishing."""
    path = _export(dirs, tmp_path)
    snd, img = dirs("dst", files={})
    set_data, members = sb.read_zip(path)
    real_stage = sb._stage

    def stage_and_race(z, member, base):
        tmp = real_stage(z, member, base)
        if member.filename == "sounds/a_affe.mp3":
            open(os.path.join(base, "a_affe.mp3"), "wb").write(b"UPLOADED MEANWHILE")
        if member.filename == "sounds/drei.mp3":
            open(os.path.join(base, "drei.mp3"), "wb").write(b"DREI")          # identical content
        return tmp

    monkeypatch.setattr(sb, "_stage", stage_and_race)
    imported, summary, txn = sb.apply(path, set_data, members, snd, img)
    txn.commit()
    assert open(os.path.join(snd, "a_affe.mp3"), "rb").read() == b"UPLOADED MEANWHILE"
    assert imported["letters"]["A"]["entries"][0]["tracks"]["FX"]["file"] == "a_affe-2.mp3"
    assert open(os.path.join(snd, "a_affe-2.mp3"), "rb").read() == b"AFFE-FX"
    assert "sounds/drei.mp3" in summary["reused"]


@pytest.mark.parametrize("field", ["word", "description", "name"])
def test_lone_surrogates_are_rejected(field):
    raw = _set()
    if field == "word":
        raw["letters"]["A"]["entries"][0]["word"] = "\ud800"
    else:
        raw[field] = "x\udfff"
    with pytest.raises(sb.BundleError):
        sb.clean_set(raw)
    with pytest.raises(sb.BundleError):
        sb.safe_name("a\ud800.mp3", "sound")


def test_a_huge_central_directory_is_refused_before_zipfile_reads_it(tmp_path, monkeypatch):
    path = _zip(tmp_path, {f"sounds/s{i}.mp3": b"x" for i in range(30)})
    monkeypatch.setattr(sb, "MAX_MEMBERS", 3)             # 25 entries at most (folders and what macOS adds, FUNK-143)

    def no_zipfile(*a, **kw):
        raise AssertionError("zipfile opened before the central directory was checked")

    monkeypatch.setattr(sb.zipfile, "ZipFile", no_zipfile)
    with pytest.raises(sb.BundleError, match="Zu viele"):
        sb.read_zip(path)


def test_clean_set_drops_unknown_fields_and_migrates_legacy_sound():
    raw = _set()
    raw["evil"] = "<script>"
    raw["letters"]["A"]["entries"][0]["_generating"] = True
    raw["letters"]["B"] = {"entries": [{"word": "Bär", "sound": "baer.mp3", "_soundDesc": "brummt"}]}
    raw["numbers"]["3"]["tracks"]["DE"]["volume"] = 999
    clean = sb.clean_set(raw)
    assert "evil" not in clean and "_generating" not in clean["letters"]["A"]["entries"][0]
    assert clean["letters"]["B"]["entries"][0]["tracks"]["FX"] == {"file": "baer.mp3", "enabled": True,
                                                                   "prompt": "brummt", "volume": 100}
    assert clean["numbers"]["3"]["tracks"]["DE"]["volume"] == 200


def test_letters_are_stored_upper_case_like_the_server_does():
    raw = dict(_set(), letters={"b": {"entries": []}, "ß": {"entries": []}, "ö": {"entries": []}})
    assert sorted(sb.clean_set(raw)["letters"]) == ["B", "Ö", "ß"]
    # the capital sharp s is the same letter (FUNK-46); both at once is a duplicate
    assert list(sb.clean_set(dict(_set(), letters={"ẞ": {"entries": []}}))["letters"]) == ["ß"]
    with pytest.raises(sb.BundleError, match="doppelt"):
        sb.clean_set(dict(_set(), letters={"ß": {"entries": []}, "ẞ": {"entries": []}}))
    # an export from before FUNK-46 kept ß content under "SS" (ß.upper())
    assert list(sb.clean_set(dict(_set(), letters={"SS": {"entries": []}}))["letters"]) == ["ß"]


def test_zip64_record_without_sentinels_cannot_bypass_the_check(tmp_path, monkeypatch):
    """Review round 2: zipfile honours a ZIP64 end record even when the classic one
    has ordinary (non-sentinel) counts. The check must read what zipfile reads."""
    monkeypatch.setattr(zipfile, "ZIP_FILECOUNT_LIMIT", 2)
    path = _zip(tmp_path, {f"sounds/s{i}.mp3": b"x" for i in range(30)})
    monkeypatch.setattr(zipfile, "ZIP_FILECOUNT_LIMIT", 0xFFFF)
    data = bytearray(open(path, "rb").read())
    eocd = data.rfind(b"PK\x05\x06")
    data[eocd + 8:eocd + 12] = (1).to_bytes(2, "little") * 2           # entries: 1 (no 0xFFFF sentinel)
    data[eocd + 12:eocd + 16] = (46).to_bytes(4, "little")             # cd size: tiny (no sentinel)
    open(path, "wb").write(bytes(data))
    with zipfile.ZipFile(path) as z:                                    # zipfile still sees all 31 entries
        assert len(z.infolist()) == 31
    monkeypatch.setattr(sb, "MAX_MEMBERS", 3)
    with pytest.raises(sb.BundleError, match="Zu viele"):
        sb._check_central_directory(path)


# ── review round 3: rename targets ───────────────────────────────────────────

def test_rename_never_takes_a_name_the_set_already_refers_to(dirs, tmp_path):
    """The set refers to a.mp3 (conflict) and a-2.mp3 (missing everywhere)."""
    raw = _set()
    raw["letters"]["A"]["entries"][1]["tracks"] = {"FX": {"file": "a_affe-2.mp3", "enabled": True, "prompt": "", "volume": 100}}
    path = _export(dirs, tmp_path, raw)
    snd, img = dirs("dst", files={"sounds": {"a_affe.mp3": b"OTHER"}})
    imported, summary = _import(path, snd, img)
    a = imported["letters"]["A"]["entries"]
    assert a[0]["tracks"]["FX"]["file"] == "a_affe-3.mp3"             # not -2: that name is referenced
    assert a[1]["tracks"]["FX"]["file"] == "a_affe-2.mp3" and "sounds/a_affe-2.mp3" in summary["missing"]
    assert not os.path.exists(os.path.join(snd, "a_affe-2.mp3"))


# ── FUNK-143: a set unpacked and packed again on a Mac ───────────────────────

class _NoUtf8Flag(zipfile.ZipInfo):
    """Like macOS's Finder and ditto: UTF-8 names, but without the UTF-8 flag."""
    def _encodeFilenameFlags(self):
        return self.filename.encode("utf-8"), self.flag_bits & ~0x800


def _repack_like_a_mac(src, dst, folder="Mein Set", extra=None):
    """What the Finder's "Komprimieren" makes of an unpacked export: one folder around it, folders as entries,
    .DS_Store, and __MACOSX/…/._name for every file (downloaded files carry attributes)."""
    with zipfile.ZipFile(src) as z:
        items = [(i.filename, z.read(i)) for i in z.infolist()]
    with zipfile.ZipFile(dst, "w") as out:
        out.writestr(_NoUtf8Flag(folder + "/"), b"")
        for sub in ("sounds/", "images/"):
            out.writestr(_NoUtf8Flag(f"{folder}/{sub}"), b"")
            out.writestr(_NoUtf8Flag(f"__MACOSX/{folder}/{sub}"), b"")
        out.writestr(_NoUtf8Flag(f"{folder}/.DS_Store"), b"\0\0\0\1Bud1")
        out.writestr(_NoUtf8Flag(f"__MACOSX/{folder}/._.DS_Store"), b"AppleDouble")
        for name, data in items:
            out.writestr(_NoUtf8Flag(f"{folder}/{name}"), data)
            d, _, base = name.rpartition("/")
            out.writestr(_NoUtf8Flag(f"__MACOSX/{folder}/{d + '/' if d else ''}._{base}"), b"AppleDouble attributes")
        for name, data in (extra or {}).items():
            out.writestr(_NoUtf8Flag(name), data)
    return str(dst)


def test_a_set_packed_again_on_a_mac_imports_like_the_export(dirs, tmp_path):
    path = _export(dirs, tmp_path)
    mac = _repack_like_a_mac(path, tmp_path / "mac.zip")
    assert sb.read_zip(mac) == sb.read_zip(path)
    snd, img = dirs("dst", files={"sounds": {"a_affe.mp3": b"AFFE-FX", "drei.mp3": b"OTHER"}})
    set_data, members = sb.read_zip(mac)
    assert sb.plan(mac, set_data, members, snd, img) == sb.plan(path, set_data, members, snd, img)
    data, summary = _import(mac, snd, img)
    assert summary["reused"] == ["sounds/a_affe.mp3"] and summary["renamed"] == {"sounds/drei.mp3": "drei-2.mp3"}
    for folder, base in (("sounds", snd), ("images", img)):
        for name, content in FILES[folder].items():
            if name != "drei.mp3":
                assert open(os.path.join(base, name), "rb").read() == content
    assert open(os.path.join(snd, "drei-2.mp3"), "rb").read() == b"DREI"
    assert not [n for n in os.listdir(snd) + os.listdir(img) if n.startswith(".")]


def test_names_a_mac_wrote_as_utf8_without_the_flag_are_read_as_utf8(dirs, tmp_path):
    s = _set()
    s["letters"]["Ü"] = {"entries": [{"word": "Über", "image": "ü_über.png", "enabled": True,
                                      "tracks": {"DE": {"file": "ü_über.mp3", "enabled": True}}}]}
    snd, img = dirs("src", files={"sounds": dict(FILES["sounds"], **{"ü_über.mp3": b"UEBER"}),
                                  "images": dict(FILES["images"], **{"ü_über.png": b"PNG-UEBER"})})
    path = tmp_path / "set.zip"
    path.write_bytes(sb.build_zip("tiere", s, snd, img, "test"))
    mac = _repack_like_a_mac(str(path), tmp_path / "mac.zip")
    with zipfile.ZipFile(mac) as z:                                     # zipfile alone reads CP437
        assert "Mein Set/sounds/├╝_├╝ber.mp3" in z.namelist()
    set_data, members = sb.read_zip(mac)
    assert members["sounds/ü_über.mp3"] == 5 and members["images/ü_über.png"] == 9
    dst_snd, dst_img = dirs("dst", files={})
    _import(mac, dst_snd, dst_img)
    assert open(os.path.join(dst_snd, "ü_über.mp3"), "rb").read() == b"UEBER"


def test_a_name_that_is_no_utf8_stays_as_zipfile_reads_it(tmp_path):
    info = zipfile.ZipInfo("sounds/x.mp3")
    info.filename = "sounds/\x81.mp3".encode("latin-1").decode("cp437")      # one byte 0x81: no UTF-8
    assert sb._utf8_name(info) == info.filename


@pytest.mark.parametrize("extra,text", [
    ({"Mein Set/readme.txt": b"x"}, "„Mein Set/readme.txt“"),                     # inside the folder: named as it is there
    ({"readme.txt": b"x"}, None),                                                 # beside it: no root, nothing fits
    ({"Anderes/funkeykid-set.json": b"{}"}, None),                                # two folders
    ({"Mein Set/sounds/sub/x.mp3": b"x"}, None),
    ({"Mein Set/sounds/x.exe": b"x"}, "Ungültiger Dateiname in der ZIP-Datei: „Mein Set/sounds/x.exe“"),
])
def test_anything_else_beside_the_set_is_still_refused(dirs, tmp_path, extra, text):
    mac = _repack_like_a_mac(_export(dirs, tmp_path), tmp_path / "mac.zip", extra=extra)
    with pytest.raises(sb.BundleError) as e:
        sb.read_zip(mac)
    if text and text.startswith("Ungültiger"):
        assert str(e.value) == text
    elif text:
        assert str(e.value) == f"Das gehört nicht in eine Set-Datei: {text}. Bitte die ZIP-Datei so nehmen, wie sie exportiert wurde."


def test_a_set_file_one_folder_deeper_is_not_found(dirs, tmp_path):
    path = _export(dirs, tmp_path)
    with zipfile.ZipFile(path) as z:
        items = [(i.filename, z.read(i)) for i in z.infolist()]
    deep = tmp_path / "deep.zip"
    with zipfile.ZipFile(deep, "w") as out:
        for name, data in items:
            out.writestr("a/b/" + name, data)
    with pytest.raises(sb.BundleError, match="gehört nicht"):
        sb.read_zip(str(deep))


def test_what_a_mac_adds_never_counts_as_a_file_of_the_set(dirs, tmp_path, monkeypatch):
    path = _export(dirs, tmp_path)
    mac = _repack_like_a_mac(path, tmp_path / "mac.zip")
    monkeypatch.setattr(sb, "MAX_MEMBERS", 9)            # 8 files and the set file; the Mac's ZIP has 26 entries more
    assert sb.read_zip(mac)[1] == sb.read_zip(path)[1]
    monkeypatch.setattr(sb, "MAX_MEMBERS", 8)
    with pytest.raises(sb.BundleError, match="Zu viele"):
        sb.read_zip(mac)


def test_a_file_only_in_macosx_is_not_the_set_s_file(dirs, tmp_path):
    path = _export(dirs, tmp_path)
    with zipfile.ZipFile(path) as z:
        items = [(i.filename, z.read(i)) for i in z.infolist() if i.filename != "sounds/drei.mp3"]
    odd = tmp_path / "odd.zip"
    with zipfile.ZipFile(odd, "w") as out:
        for name, data in items:
            out.writestr(name, data)
        out.writestr("__MACOSX/sounds/drei.mp3", b"DREI")
        out.writestr("sounds/._drei.mp3", b"DREI")
    set_data, members = sb.read_zip(str(odd))
    assert "sounds/drei.mp3" not in members
    snd, img = dirs("dst", files={})
    assert [f["status"] for f in sb.plan(str(odd), set_data, members, snd, img) if f["name"] == "drei.mp3"] == ["missing"]


def test_messages_name_a_mac_s_entry_in_its_letters(dirs, tmp_path, monkeypatch):
    path = _export(dirs, tmp_path)
    mac = _repack_like_a_mac(path, tmp_path / "mac.zip", folder="Ü", extra={"Ü/sounds/ü.mp3": b"x" * 20})
    monkeypatch.setattr(sb, "MAX_FILE_BYTES", 10)
    with pytest.raises(sb.BundleError) as e:
        sb.read_zip(mac)
    assert str(e.value) == "„Ü/sounds/ü.mp3“ ist zu groß (höchstens 0 MB)"
