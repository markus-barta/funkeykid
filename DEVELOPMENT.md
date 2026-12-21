# funkeykid — Development Guide

**Version**: INSPR-CalVer3 (`version.json`; see the UI footer or `/api/version`, and DEPLOY.md § Versioning)
**Repo**: https://github.com/markus-barta/funkeykid
**Host**: hsb1 (Home Server Barta 1)
**Image**: ghcr.io/markus-barta/funkeykid:latest
**Task tracking**: [PPM](https://pm.barta.cm) — project `FUNK` (id 5). Issue keys like `FUNK-1` / `FUNK-2` referenced below resolve there. No `+pm/backlog/` in this repo.
**Related repos**: [pixdcon](https://github.com/markus-barta/pixdcon), the Pixoo display controller (separate codebase; it runs the scene in `scene/`, which belongs to this repository, FUNK-102). nixcfg holds hsb1's host configuration: how the container runs.

---

## Architecture

```
┌──────────────────────────────────────────────────────┐
│  funkeykid Docker container (Python 3.12 + aiohttp)  │
│  Port 8081 — ghcr.io/markus-barta/funkeykid:latest   │
│                                                       │
│  server.py ─── Web server + REST API + SSE            │
│      ├── keyboard.py ── evdev listener (BT keyboard)  │
│      ├── display.py ─── MQTT publish + Pixoo direct   │
│      ├── version.py ─── Version info                  │
│      └── static/index.html ── SPA (Alpine.js+DaisyUI) │
│                                                       │
│  /data/ (Docker volume mounts — ALL persistent)       │
│      ├── settings.json ── Config + sets + letters     │
│      ├── sounds/ ── Active .mp3 files                 │
│      ├── images/ ── Active .png files (64×64)         │
│      ├── ai-generated/ ── Preserved AI output         │
│      │   ├── sounds/ ── Generated sounds              │
│      │   ├── images-original/ ── Full-res PNGs        │
│      │   └── images-resized/ ── Resized (64×64)       │
│      └── archive/ ── Archived/unused assets           │
│          ├── sounds/                                  │
│          └── images/                                  │
└──────────────┬───────────┬────────────────────────────┘
               │           │
       MQTT publish    Pixoo HTTP (optional)
               │
               ▼
┌─────────────────────────────┐
│  pixdcon2-edge (pixdcon)    │
│  runs scene/funkeykid.js    │
│  Renders on Pixoo64 display │
│  (192.168.1.189)            │
└─────────────────────────────┘
```

### Data Flow: Keypress → Sound + Display

```
Physical keyboard (ACME BK03, Bluetooth)
    → /dev/input/eventN (evdev)
    → keyboard.py: scancode → layout map (QWERTZ Y↔Z) → letter
    → server.py handle_key():
        1. SSE broadcast "rawkey" (ALL keys, even unmapped)
        2. SSE broadcast "keypress" (letter + word + sound + image)
        3. play_sound() → pactl set-sink-volume 100% → paplay via kiosk PipeWire → speakers
        4. display.publish_letter() → MQTT → pixdcon → Pixoo64
    → Web UI updates instantly via SSE EventSource

Keyboard connect/disconnect:
    → keyboard.py detects via evdev
    → display.publish_keyboard_status() → MQTT (retained) → pixdcon home scene
    → home.js: 3 green dots (connected) or 2 gray dots (disconnected) in header
```

---

## Host Setup (hsb1)

### Container and host configuration (nixcfg)

hsb1 runs the container from the nixcfg compose spec, `hosts/hsb1/docker/compose-spec.nix` (service `funkeykid`), plus the `spec` overlay in `hosts/hsb1/configuration.nix`. Together they are the source of truth:
- the `funkeykid` service: image, env, agenix env files, mounts;
- the configuration.nix overlay: the `FUNKEYKID_KEYBOARD` pin and the CA bundle.

The spec is rendered to `/etc/compose/hsb1/docker-compose.yml` and reconciled by `compose-hsb1.service`. There is no hand-edited compose file. DEPLOY.md § Production Setup has the summary, file paths and the locked roll. Change the host side only through nixcfg, with an OPS ticket.

### NixOS Module (`modules/funkeykid.nix` in nixcfg)

The options are `enable` (off: hsb1 uses Docker), `keyboardName`, `hardwareIsolation` and `bluetoothReconnect`. See DEPLOY.md § NixOS Module.

**CRITICAL**: `hardwareIsolation` MUST stay `true` even with Docker. Without it:
- Child's keypresses type into host terminals
- Power/suspend keys shut down the system

### File Locations on hsb1

| Path | Purpose | Persistent |
|------|---------|-----------|
| `~/docker/mounts/funkeykid/settings.json` | Settings, sets, letter entries | ✅ |
| `~/docker/mounts/funkeykid/.vault/ai-accounts.json` | AI accounts and encrypted keys (FUNK-152) | ✅ |
| `~/docker/mounts/funkeykid/sounds/` | Active sound files (.mp3) | ✅ |
| `~/docker/mounts/funkeykid/images/` | Active image files (.png, 64×64) | ✅ |
| `~/docker/mounts/funkeykid/ai-generated/sounds/` | AI-generated sounds (preserved) | ✅ |
| `~/docker/mounts/funkeykid/ai-generated/images-original/` | Full-res AI images (PNG) | ✅ |
| `~/docker/mounts/funkeykid/ai-generated/images-resized/` | Resized AI images (64×64) | ✅ |
| `~/docker/mounts/funkeykid/archive/sounds/` | Archived/unused sounds | ✅ since FUNK-67; `/data` is one directory mount. Before that, archived files stayed in the container and were lost on recreate |
| `~/docker/mounts/funkeykid/archive/images/` | Archived/unused images | ✅ since FUNK-67 |
| `~/docker/mounts/funkeykid/backup-v1.0/` | v1.0 backup (sounds + images + settings) | ✅ |
| `/run/agenix/hsb1-funkeykid-api-env` | Host API keys (ElevenLabs + OpenRouter) and optional `FUNKEYKID_VAULT_KEY` (OPS-1123), agenix from nixcfg `secrets/` | ✅ (in nixcfg) |
| `/run/agenix/hsb1-smarthome-env` | MQTT credentials, agenix from nixcfg `secrets/` | ✅ (in nixcfg) |

---

## Audio Routing (CRITICAL)

```
kiosk user (uid 1001) owns PipeWire with real audio hardware:
  → alsa_output.pci-0000_00_1b.0.analog-stereo (speakers/HDMI)

mba user (uid 1000) has PipeWire with only a null/dummy sink:
  → auto_null (NO audio output!)

babycam (VLC) runs as kiosk → kiosk PipeWire → speakers
funkeykid (Docker) → mounts kiosk pulse socket → same PipeWire → speakers
Both audio streams mix via PipeWire.
```

**Rules:**
- Mount the kiosk runtime dir `/run/user/1001` (the whole dir, not just `pulse/`; see FAQ "No sound after reboot"), NOT `/run/user/1000` (mba)
- Set `XDG_RUNTIME_DIR=/run/user/1001` and `PULSE_SERVER=unix:/run/user/1001/pulse/native`
- paplay exits 0 on null sink but produces no audible output — always verify with real sink
- DO NOT break kiosk's PipeWire session — babycam depends on it

**Sink volume pinning (v2.5+):** Every `play_sound()` call runs
`pactl set-sink-volume @DEFAULT_SINK@ 100%` before `paplay`. This prevents
PipeWire sink drift (observed at 41%) from making sounds quiet. Safe because
babycam volume is controlled via VLC's internal telnet interface, not the sink.

---

## Keyboard (configurable, default ACME BK03 Bluetooth)

### Exclusive grab (v3.2.0, FUNK-59)

funkeykid owns the kids' keyboard **exclusively**: it opens every evdev node
of the configured device and takes an `EVIOCGRAB` on each one. A Bluetooth
keyboard usually registers several nodes for one device, e.g. `ACME BK03`,
`ACME BK03 Consumer Control` and `ACME BK03 System Control`, and the last one
carries the sleep/power keys. While grabbed, no key event reaches anything
else on the host: not X11/libinput (the kiosk session, VLC babycam hotkeys),
not logind (sleep/power), not the in-kernel console or SysRq.

- Nodes match by name: exactly the configured name, or that name plus a space
  and a suffix. Nodes of the same physical device (same Bluetooth address, or
  same USB parent) are included whatever their name.
- Always on, by design; there is no setting to turn it off. For emergency host
  input, plug in a USB keyboard (hsb1 has one attached).
- A (re)connected keyboard is picked up and grabbed within about 1 s (the old
  code polled every 5 s).
- If a grab fails (another process holds the node), the listener keeps
  working, logs a WARNING, reports `exclusive: false` (UI: red "Nicht
  exklusiv!" badge; Pixoo: warning state) and retries every 5 s.
- The host-side udev isolation in nixcfg (`modules/funkeykid.nix`) stays as
  the second layer for the time funkeykid is not running. It must name the
  same device.
- Tests: `tests/test_keyboard.py` (pure helpers, device switching, status) and
  `tests/test_keyboard_devices.py` (FUNK-147: `_sync_nodes`, `_run` and
  `_battery_loop` with a fake evdev, a fake `select()` and a fake clock).

### Choosing the keyboard

Precedence: env `FUNKEYKID_KEYBOARD` > `settings.keyboard_device` > `"ACME BK03"`.

- When the host sets `FUNKEYKID_KEYBOARD`, the Settings field is locked ("vom
  Host festgelegt"): the device and its host isolation are changed together
  in nixcfg.
- Otherwise the Settings field offers the connected input devices (from the
  diagnostics scan). A change hot-swaps the listener, and the old device's
  grabs are released first. No container restart is needed.

### Keyboard language (FUNK-64)

evdev reports **US QWERTY scancodes**. The keyboard language (`settings.language`: `de` or `us`) picks the map in `keyboard.py` from the code a key sends to the key funkeykid treats it as:

```python
KEYPAD = {"KP0": "0", …, "KP9": "9", "KPENTER": "ENTER"}   # both languages: pad digits play numbers
LAYOUTS = {
    "us": dict(KEYPAD),
    "de": {
        **KEYPAD,
        "Y": "Z",  # evdev KEY_Y (US top-row) = German Z (next to T)
        "Z": "Y",  # evdev KEY_Z (US bottom-row) = German Y
        "RIGHTBRACE": "EQUAL",  # + key
        "SLASH": "MINUS",       # - key
        "LEFTBRACE": "Ü", "SEMICOLON": "Ö", "APOSTROPHE": "Ä",   # umlauts are letters
        "MINUS": "ß",           # ß key: a letter since FUNK-46 (was "Leiser" before)
    },
}
```

### BT Connection

1. NixOS `acme-bk03-reconnect.service` → 5× connect on boot
2. Keyboard → `/dev/input/eventN` when connected
3. Container needs the `/dev/input` **bind mount**, which makes nodes created after container start visible. The listener rescans every second; "Neu verbinden" restarts it.
4. The Bluetooth address is never hardcoded: diagnostics take it from the connected device (evdev `uniq`) or from `bluetoothctl devices` by name. MAC addresses belong only in encrypted `.age` files.
5. Battery: the kernel HID battery (`/sys/class/power_supply/hid-<addr>-battery`) first, then BlueZ `Battery Percentage` from `bluetoothctl info`. It is refreshed on connect and every 60 s. `null` when the keyboard reports nothing.
6. Low-battery warning: `settings.battery_low_threshold` (percent, default 20, 0 = off), set in the Settings tab. Rechargeable NiMH cells (1.2 V) report low levels early, so lower the threshold for them. Drives the UI badge and `battery_low` on MQTT.

### Volume limit for the keys (FUNK-118)

`settings.volume_key_max` (10–100, default 100 = none; Einstellungen → Ton, "Lauter-Taste höchstens"): `_set_volume`, the one way a key changes the volume (plus, the function "Lauter", mute coming back), never goes above it. A volume above it, set on the page, stays until a key lowers it. `PUT /api/settings` with a limit below the present volume, and without a volume of its own, lowers the volume to it in the same save and sends the SSE event `volume`. A key that changes nothing writes nothing. A damaged stored value counts as no limit; `GET /api/settings` always gives the limit that counts.

### Startup Grace Period

3 seconds after container start, all keypresses are ignored. Prevents stale BT events from triggering sounds during container restart/weekly update.

### Key map (FUNK-62)

Every key of the kids' keyboard can do something. The pure logic is in `keymap.py`, with tests in `tests/test_keymap.py`. The UI is the Tastatur tab, section "Tastenbelegung".

- **Key id** = the code the keyboard sends: the evdev name without `KEY_`, such as `CUT`, `A`, or `Y` (the German Z). Ctrl, Alt and Meta held at the time are prefixed in a fixed order, as in `CTRL+X`. Shift is not part of the id: Shift + digit stays the favourite shortcut. Ids never depend on the language layout. `keyboard.py` tracks the held modifiers per input node and passes them to `handle_key(key, raw, mods)`.
- **Storage:** `settings["keymaps"][<profile>][<key id>] = action`, one map per keyboard profile (see below). `PUT /api/settings` never touches `keymaps`, `keyboard_profile` or `keyboard_profiles`.
- **Resolution:** an entry for the id with modifiers wins; then an entry for the profile key this id belongs to (`also`, see Keyboard profiles); then an entry for the plain key; otherwise the built-in behaviour, unchanged. Built-in: letters, digits, Space = Stopp, + and − = volume, Enter = play again, Tab = favourite, arrows = navigation. Any other key plays a random sound only if "Zufällige Töne" is on.
- **Actions:**
  - `letter` (the content of a letter or digit);
  - `sound` (a file from `sounds/` and a volume);
  - `imgsound` (plus an image from `images/` and a word, which go to the Pixoo as `publish_letter("", word, image)`);
  - `func` (`keymap.FUNCTIONS`: volume ±, mute, stop, replay, favourite, next set, random sound, navigation);
  - `none` (silent).
- **Learn mode:** every press sends the `rawkey` SSE event with `id`, `matched`, `action`, `default`, `unassigned`, `profile`, `code` (the profile key behind an `also` id, else null) and `stand_in` (that key has no entry of its own, so the plain key answered). In learn mode the UI selects the pressed key.
- **Unassigned presses:** a press with neither an entry nor a built-in role is remembered, and so is a `stand_in` press. Real presses are counted per key id in the progress (`settings["progress"]["silent"]`, FUNK-113: kept across restarts, forgotten 30 days after the last press, at most 100 ids, cleared by a progress reset); virtual ones are known for this run and count 0. The page lists the most pressed first, Übersicht names the top three. The list is made for the active profile and its map when it is read (a `stand_in` press under its key's code). It appears in "Gedrückt, aber ohne eigene Wirkung" and in `/api/diagnostics` as `keymap_unassigned_seen`.
- **Suggestions (FUNK-110):** `GET /api/keymap` lists the open `suggestions` of the active profile (no entry for any id the key sends, no built-in function). `POST /api/keymap-suggestions?profile=<id>` `{"suggestions": {id: action}}` assigns, in one write, those that are still open and still the same; a failed save undoes it in memory and in the file (500, "nichts wurde geändert"), or, if the file cannot be put back, keeps it and says so (500): load the key map again after a 500. It answers with the key map and `applied`; another active profile is 409. Nothing is assigned without that call.
- **Virtual press:** `POST /api/press/{id}` presses a key by id, exactly like the keyboard. `?dry=1` only resolves it, so you can check a mapping without a sound; `&without=<id>` then leaves one entry out (what a reset would leave). The virtual test keyboard (`/api/test/{letter}`) goes through the same path, via the inverse layout.
- **Shift** cannot be mapped (`LEFTSHIFT`, `RIGHTSHIFT`): Shift + digit is the favourite shortcut.

- **A key's sound (FUNK-135).** The panel of the chosen key takes a file from the library sheet (`lib.key`), an upload, or a sound made by the AI (`kmGenStart`: `/api/generate/track`
  kind FX without a target, 3 s, `taste_<name>_fx.mp3`; the special keys have a prepared sentence, `kmGenIdeas`). `kmGens` holds one per keyboard and key; a start has an id (FUNK-130), its job
  is found by it (`_kmGenSee`: events and the job list). The result is taken into the panel and heard if the key is still the chosen one and starting it was the newest act there (`_kmRev`); else it waits there
  ("Neu: …", "Nehmen") and lies in the library. Nothing is assigned before "Speichern".

### Keyboard profiles (FUNK-63)

A profile describes what a keyboard looks like and what each key sends. The UI draws the keyboard from it, so a custom keyboard is a key list, not a picture. The pure logic is in `profiles.py`, with tests in `tests/test_profiles.py`.

- **Data:** rows of keys in key units (1 = one letter key). A key has a `slot` (its stable name in the profile), a `code` (the key id it sends, `""` = nothing reaches funkeykid, like fn), a width, legends (`label` in the middle, `shift` top left, `altgr` bottom left, `fn` in red), an optional `icon`, `guess` for a code that is assumed until a real press confirms it, an optional `suggest` (a function, letter or "nothing" the UI offers), and an optional `also`: further ids the same key sends in another keyboard mode. The BK03's scissors key is `CUT` with `also: ["META+X", "CTRL+X"]`; hsb1 saw META+X and META+C on 2026-11-29 (FUNK-106). An assignment is stored under `code` and fires for all of them; without one, META+X plays the letter X as before. Changing a key's code in a copy drops its `also`. Copies made before FUNK-106 have none. Rows can hold gaps and stacks (two half-height keys, like the BK03's ↑/↓). `profiles.layout()` turns this into absolute `x, y, w, h`.
- **Built-in** profiles are read-only:
  - `acme-bk03` is the default. Drawn from a photo: media keys on the top row with F1–F12 on fn, and OS-mode switching on fn+Q/W/E. The top-row codes are guesses.
  - The generic PC and Mac profiles exist for each language, with and without a number pad (FUNK-64).
  - The Mac profiles are drawn from a photo of the Apple Magic Keyboard with Touch ID (and number pad) (FUNK-66). That means a 14.5-unit main block, function-row icons with guessed media codes and F1–F12 on fn, Touch ID, F13–F19, 🌐 fn bottom-left, the document/home/end navigation cluster, and Mac-German legends (€ on E, @ on L).
- **Custom:** a duplicate of any profile, stored validated in `settings["keyboard_profiles"][custom-<slug>]`; it starts with a copy of the source's key map. Its keys' legends, code, icon and width can be edited, including "take the code of the last pressed key" for a key the drawing gets wrong. Deleting a custom profile deletes its key map; if it was active, `acme-bk03` becomes active again.
- **Active profile:** `settings["keyboard_profile"]`, switched with `POST /api/keyboards/{id}/activate` (SSE `keyboard_profile`). An unknown or deleted id falls back to `acme-bk03`. The active profile's key map is what the real keyboard uses.
- **UI:** Tastatur tab. The drawing marks each key by what it does (letter content, sound, image + sound, function, nothing, or reserved), a press on the real keyboard lights its key up, and learn mode selects it. `/api/keymap` adds `defaults` (built-in label and kind per code of the active profile) and `seen_codes` (ids pressed since start, which confirm guessed codes).
- **"Standard"** (FUNK-64): `keyboard_profile = "default"` follows the language × PC/Mac (`keyboard_family`) × number pad (`keyboard_numpad`) and resolves to one of the generic built-ins `pc-de`, `pc-de-num`, `mac-de`, `mac-de-num`, `pc-us`, `pc-us-num`, `mac-us` or `mac-us-num`. Its key map is that profile's map. Changing the language can therefore switch the active profile, and the server announces that (SSE `keyboard_profile`).
- **Export / import** (FUNK-64): `GET /api/keyboards/{id}/export` downloads `{"format": "funkeykid.keyboard.v1", "profile", "keymap"}`, for built-ins too. `POST /api/keyboards/import` with `{"bundle", "name"?}` creates a new custom profile with that key map and never activates it. Everything is validated like a UI edit. Entries whose sound or image is missing on this machine are skipped and listed in `skipped`.
- **Not yet:** a phone or tablet keyboard (FUNK-65).

### Set export / import as ZIP (FUNK-43)

A set travels as one ZIP. The logic is in `setbundle.py`, with tests in `tests/test_setbundle.py`. The UI is the Sets tab: "Exportieren" on each card, and "Set importieren (ZIP)".

- **File:** `funkeykid-set.json` holds `{"format": "funkeykid.set.v1", "set_id", "set", "missing"}`. The set carries name, description, letters (entries with word, image, `_imageDesc` and FX/DE/EN tracks with file, enabled, prompt and volume), numbers (word, image subject, tracks, backgrounds) and track order. The ZIP also holds `sounds/<file>` and `images/<file>` for every referenced file that exists. Export never fails on stored data: files it cannot include are listed in `missing`.
- **Import, step 1 (preview):** the upload is streamed into `<data>/import-staging/<token>.zip` (400 MB at most) and checked strictly:
  - only `funkeykid-set.json`, `sounds/<name>` and `images/<name>` are allowed, with plain names and known extensions;
  - a set unpacked and packed again on a Mac is the same set (FUNK-143): what macOS adds (`__MACOSX/…`, `.DS_Store`, `._*`) is left out, one folder around everything is the root if `funkeykid-set.json` is directly in it, and a name without the UTF-8 flag that is valid UTF-8 is read as UTF-8 (the Finder writes them so; zipfile alone reads CP437). Folders and the Mac's entries count only toward a total of 3 × the member limit + 16 entries;
  - no duplicates and no encryption;
  - sizes and member counts are capped, and members are read one by one, never with `extractall`;
  - the set is rebuilt from known fields.

  Each referenced file then gets a status: `new`, `same` (identical, reused), `conflict` (same name, other content), `local` (not in the ZIP, but here) or `missing`. Previews expire after an hour.
- **Import, step 2 (commit):** the token is claimed at once, so a second commit fails. Files are written through temp files under a lock. A conflict is resolved per file: `rename` (the default: stored as `name-2.ext`, with references rewritten), `keep` (use the file here) or `overwrite` (replaces it for every set that uses it). The import always creates a new set with a fresh id, and activates it only if asked.
- **Not in scope:** merging into an existing set. The blacklist is global. Favourites are kept outside the sets (each names its set, FUNK-117): a ZIP has none.

### Earlier states of the sets (FUNK-114)

`setbackup.py` keeps states of all sets in `/data/set-backups/sets-<ms>-<why>.json` (`{at, why, active_set, sets}`; no other settings, no media). The folder is 0700 (FUNK-115). Tests: `tests/test_set_backups.py`.

- **When:** at start, as read from `settings.json` and before any migration (`load_settings`); when the day changes (`_sets_day_tick` in the progress loop, retried after 10 minutes); before a set is deleted. A state equal to the newest one is not written again, except before a deletion. Keeping a state never stops the start or the loop; a deletion is refused (500) if its state cannot be kept.
- **What stays:** the newest 10, the first of each of the last 30 days, every `delete` of the last 30 days, at most 100 files.
- **What the page shows** (`GET /api/set-backups`): the sets of the states that differ from now, each state of a set once, with the words that are gone, changed or added, and the digits. Both sides go through `_state_set()` (as the export, with all digits), so a normalization or migration is no difference. An entry id is no content. States that cannot be read right now are counted (`unread`) and said on the page; damaged ones (`damaged`) too, and what is readable in them is still listed.
- **Bringing one back** adds a set: a deleted one under its own id and name, otherwise `<Name> (Stand 29.11.)` under a free id. Nothing is replaced or activated. The answer counts the sounds and pictures that are no longer in the library (archived since).
- **Names:** a file name in a kept state is not given to another generated file (`_free_media_name`); while not every state can be read whole, generated names get a random part.

Deleting the active set sends `active_set` and starts the next set's words from the beginning (`_active_set_changed`). The place in the words (`letter_place`, `last_letter`) belongs to one set (`_place_set`): a key reads its words and moves the place under `_place_lock`, every switch clears it there (`_new_place`).

### Language migration (FUNK-64)

`settings.language` replaces `settings.keyboard_layout`. A missing `language` is taken from `keyboard_layout` (`profiles.language_of`), so an existing `de` or `us` setup keeps its letter mapping. Every key that had a role before keeps it. Only keys that had no built-in role gain one: the umlaut keys (and only if the set has content for them), the pad digits and pad Enter. `PUT /api/language` writes `keyboard_layout` in step, so a rollback to an older image still finds the same layout. `PUT /api/settings` never writes `keyboard_layout` any more.

Letters: for `de` the Letters tab also offers Ä, Ö, Ü and ß.

### ß is a letter (FUNK-46)

On a German keyboard the ß key (`KEY_MINUS`) plays the set's ß content, like the umlaut keys; without content it plays a random sound if that setting is on. It is the one key that gave up a built-in role: before FUNK-46 it lowered the volume, as the − key (`KEY_SLASH`) and the volume keys still do. A key-map entry on `MINUS` still wins.

Python and JavaScript turn `"ß".upper()` into `"SS"`, so letters are normalized with `keymap.norm_letter()` (upper case, ß stays ß, the capital ẞ becomes ß) on every letter route, the test key, key-map actions and set ZIP import. No German word starts with ß, so the AI suggestion asks for a word that contains one. Content stored under `SS` or `ẞ` by older versions (only the API could write it) moves to `ß` when the settings load.

Since ß is spelled `ss` in slugs, "Busse" and "Buße" share one. So a generation job never writes over an existing file or another running job's file: the server takes the requested name (or `{slug}.{ext}`) when it is free, else a free variant (`b_busse_de-2.mp3` …, `_claim_media_name`), rejects names with a path, and returns the name in its response. Since FUNK-72 the entry editor puts that name on its entry only when the job is done (by job id and entry id, never by word; see "Entry editor" below); since FUNK-76 the numbers do the same (see "Zahlen" below). A new set never reuses an existing set's id (`_new_set_id`; before, "Neues Set" twice emptied the first set). Favorites that pointed at `SS`/`ẞ` move with their entries, and removing a favorite is saved (it used to come back after a restart).

---

## Sound Generation (ElevenLabs)

### API

```
POST https://api.elevenlabs.io/v1/sound-generation
Header: xi-api-key: <active ElevenLabs key>
Body: {"text": "prompt", "duration_seconds": 3-6, "prompt_influence": 0.6}
Response: Binary MP3 audio (application/octet-stream)
```

### Cost

| Method | Credits |
|--------|---------|
| Auto duration | 100 credits/generation |
| Manual duration | 20 credits/second |

### Prompt Tips

- Be specific: "happy puppy barking and tail wagging" > "dog sound"
- Include action: "guitar strumming four cheerful chords" > "guitar"
- For longer sounds, specify duration: `duration_seconds: 5-6`
- Use `prompt_influence: 0.6-0.8` for consistent results

### File Naming

Files generated for letter entries from the editor: `{letter}_{word}_{fx|de|en}.mp3` (pictures `{letter}_{word}.png`); digits and their backgrounds name files their own way, and the older single routes without a requested name use `{word}.mp3` / `{word}.png`. Lowercase, umlauts normalized in the letter and the word: ä→ae, ö→oe, ü→ue, ß→ss; a name already taken gets `-2`, `-3`, … (`_claim_media_name`)

### Storage

1. Generated → staged in `/data/.staging`, normalized there, published to `/data/sounds/{filename}` (active, used by the player); the raw file is linked into `/data/ai-generated/sounds/{filename}`, best effort: if that fails, only the published file is kept — FUNK-73
2. Archived → `/data/archive/sounds/{filename}` (word menu › „Archivieren (Dateien aufheben)“, or Dateien › Unbenutzt)

---

## Image Generation (OpenRouter + Gemini)

### API

```
POST https://openrouter.ai/api/v1/chat/completions
Header: Authorization: Bearer <active OpenRouter key>
Body: {
  "model": "google/gemini-3-pro-image-preview",      (default; overridable through `settings.ai_prompts.image_model`, which the page has no field for)
  "messages": [{"role": "user", "content": "Generate a 512x512 image: ..."}]
}
Response: JSON with choices[0].message.images[0].image_url.url (base64 data URI)
```

### Image Extraction

```python
images = response["choices"][0]["message"]["images"]
b64_data = images[0]["image_url"]["url"].split(",", 1)[1]
raw_png = base64.b64decode(b64_data)
```

### Style Prompt Template

```
Pixar-style 3D cartoon of {description}. Vibrant saturated colors,
soft lighting, rounded friendly shapes, big expressive eyes.
Simple composition, recognizable at 64x64 pixels.
Studio quality children's animation style.
```

### File Naming

`{letter}_{word}.png` — same convention as sounds

### Storage & Resize

1. Generated (PNG at the supplied dimensions) → `/data/ai-generated/images-original/{filename}` (preserved forever)
2. Resized (64×64) → `/data/ai-generated/images-resized/{filename}`
3. Copied (64×64) → `/data/images/{filename}` (active, used by display)
4. Resize: Pillow `Image.resize((64, 64), Image.LANCZOS)` in container
5. macOS resize: `sips -z 64 64 file.png`

### Original Images

96 original full-resolution images from v2.0 are preserved at:
`~/docker/mounts/funkeykid/ai-generated/images-original/`

These are the "master" copies. Never delete this directory.

---

## AI Word Suggestion

### API

```
POST /api/suggest-word
Body: {"letter": "B"}
Response: {
  "word": "Boot",
  "sound_description": "Splashing water sound",
  "image_description": "A small wooden boat floating on a lake"
}
```

Uses OpenRouter (default `openai/gpt-4.1-mini`, settable as „Modell für Wort-Vorschläge“, `suggest_model`) with a German-language prompt that:
- Targets ages 2-5
- Requires concrete objects/animals (not abstract concepts)
- Requires identifiable sounds
- Excludes already-used words in all sets
- Returns structured JSON with sound/image descriptions for downstream generation

---

## File routes, uploads and archive stay in their folders (FUNK-73)

`/ai/…`, `/sounds/…` and `/images/…` serve a file only if its resolved path is a regular file inside the route's folder (`_safe_file`): aiohttp decodes `%2f` inside a route's parameter, so `..%2f` used to reach any file the process could read, `/proc/self/environ` with the API keys included. Uploads take only the last part of the browser's file name, only the library's extensions (sounds: mp3, wav, ogg; pictures: png, jpg, jpeg, gif) or, for sounds, a recording (m4a, aac, webm, opus) that is turned into an mp3 (FUNK-149, § Normalization), and at most 20 / 10 MB. They are staged in `/data/.staging` (outside every served folder), normalized there, and published with `_publish_exact` / `_publish_new`: a hard link or an exclusive copy, never over an existing name and never through a symlink, under `_library_names_lock` (FUNK-145: the archive takes a name away under it too, and the loudness batch writes over a sound only under it, after checking that the sound is still the file it backed up). The lock is held only for the moment a name appears or goes (FUNK-150: request handlers wait for it on the event loop): a copy that cannot be linked is first made beside the destination as a hidden `.part` file (only where a folder takes no links at all is the copy made under the lock), and the batch compares the bytes before it takes the lock. Uploads are published in the executor, and hidden names are never served. On hsb1 staging and every library folder are on one file system, so publishing is always a link. The response names the file. Generated sounds and pictures are published the same way. The archive takes only a plain library name, refuses symlinks, takes the file away atomically before archiving it and never overwrites an archived file. Set export only adds regular files inside their folder. Tests: `tests/test_server_paths.py`, which runs the real routes (`server.create_app()`). CI installs aiohttp, so the server tests run there (they were skipped before).

## Archive System

### How It Works

1. The parent picks „Archivieren (Dateien aufheben)“ in a word's ⋯ menu in the editor (FUNK-72)
2. Its sound files move: `/data/sounds/{file}` → `/data/archive/sounds/{file}`, unless something else still uses a file (then it stays)
3. Its picture moves the same way: `/data/images/{file}` → `/data/archive/images/{file}`
4. The entry is removed from the letter's entries list
5. Files are preserved forever in archive (never auto-deleted)
6. Dateien › Archiv plays and shows them; "Zurückholen" puts one back into the library (FUNK-134): under its own name, or under a free one if that is taken
   (a file, a running job). Published first, then taken out of the archive: whatever fails in between, the file is in one of the two places. Not while a set import
   (one that fails removes what it wrote, by name) or "Alle vorhandenen Töne angleichen" (writes over what it read, by name) is under way.
7. A plain name in the archive is the last file that had it in the library, so the one a set or a kept state means (a generated or uploaded file never gets a name that one of them refers to).
   When another file of that name is archived, the older one steps aside as `x~1.mp3` and comes back under that name.

### API

```
POST /api/archive    Body: {"type": "sound", "filename": "x.mp3"}   → 409 if a set or key map still uses it (FUNK-78)
GET  /api/archive    Returns: {"sounds": [...], "images": [...], "at": {"sounds": {name: Unix time}, "images": {…}}}, the newest first
POST /api/archive/restore  Body: {"type": "sound", "filename": "x.mp3"}   → {"file": "x-2.mp3", "renamed": true} (FUNK-134)
GET  /archive/{sounds|images}/{filename}   the archived file
GET  /api/files/usage Returns: {"sounds": {name: [use]}, "images": {name: [use]}}
```

---

## Web UI

**URL**: http://hsb1.lan:8081

### Tabs

| Tab | Purpose |
|-----|---------|
| Buchstaben | Letter tiles (A–Z, plus Ä Ö Ü ß for German): picture, words, how many have a picture / sound / voice, presses today; filter "Mit Lücken" / "Heute gespielt"; click opens the entry editor (FUNK-72); progress bar at the bottom edge (stronger the more it was played) and "gelernt" badge (FUNK-40) |
| Zahlen | Digit tiles 0–9 like the letter tiles (background, word, tracks, plays today); a click opens the entry editor in number mode (FUNK-76) |
| Quiz | Start/stop a quiz, its settings, the last sessions (FUNK-39) |
| Übersicht | What the child played: tiles, 30-day chart, keyboard heat map, top keys, play sessions, CSV export (FUNK-42) |
| Sets | Set cards (FUNK-81): Aktiv badge, counts, "Aktivieren", a ⋯ menu with Duplizieren / Umbenennen / Exportieren (ZIP) / Löschen (not the last set); "So spielt dieses Set": the track order of the active set with up/down and on/off, numbered by play position; Neues Set and ZIP import in the bar |
| Tastatur | Key map on the drawn keyboard, keyboard profiles, virtual QWERTZ keyboard for testing |
| Einstellungen | Six cards (FUNK-82, FUNK-85): Tastatur (language, device with refresh, debounce, battery warning), Ton (volume, limit for the keys, random sounds, loudness normalization with target and normalize-all), Sprachen & Stimmen (voice and model per language), Pixoo-Anzeige (mode, IP), KI-Anweisungen (sound/picture prompts, suggestion model and prompt), Fortschritt (mastery, reset). For fields handled by `autoSave`: the page sends only the fields edited on it (`_setDirty`; edits are tracked, not guessed from values), one write at a time, never before the settings were loaded; what a failed save carried stays an edit and is sent again with the next one or by „Nochmal speichern“. Loading is retried until it works (FUNK-108). Another open page reads them again on the SSE event `settings` (FUNK-120) |
| (Buchstaben, Zahlen, Sets, Dateien, Quiz, Tastatur) | A page whose data is not there says „Lade …“ or „Nicht geladen“ with the reason, tries again by itself and makes no claim about the content (FUNK-109): `pageNeed()` says what a page needs (library, quiz, keyboard), `pageWait()` whether it is missing. These loads, and those of files, costs, voices and diagnostics, check deadline, HTTP status and shape (`_getJson(url, check)`, `_okSet`, `_okQuiz`, `_okDrawing`, `_okCosts`), so an error answer never becomes data. Costs are loaded again on a live update or with „Nochmal versuchen“ |
| Dateien | Töne and Bilder: what uses each file (click opens it), filters Alle, Benutzt and Unbenutzt, search, upload; archive only unused files (FUNK-78) |
| KI & Dienste | AI accounts, balances, reach estimates, costs and AI log |

### Quiz (FUNK-39)

The box plays a word (the entry's DE track) or a sound (FX), or either at random ("Gemischt"). The child presses the matching letter.
- **Right:** the "right" jingle, then the letter's entry (its tracks in the set's order); the Pixoo shows the letter in green.
- **Wrong:** a soft "wrong" tone and the question again. With "Buchstabe nach einem Fehlversuch" (`hint_letter`, on by default, FUNK-112) the Pixoo shows the sought letter (light blue) instead of "?", so a child who cannot hear it out yet finds the key by its shape. While the question is played again the right letter already counts and every other key is ignored, so hitting all keys does not use up the second try. After `MAX_TRIES` (2) wrong tries the letter is revealed (orange on the Pixoo) and played; then the quiz moves on. First tries ("beim ersten Mal", "gelernt") are never helped ones.
- **The question stays on the display (FUNK-112):** the scene goes idle a while after a message (`idle_timeout_ms`, 15 s by default), so an open question is shown again on every repeat, reminder and wrong try, and every `SHOW_AGAIN_SECONDS` (8) otherwise. Showings are numbered; only the latest is renewed, and only while the question is open (`Quiz._open`).
- **Questions:** a random letter of the active set with an enabled entry that has a word or sound file. Each letter comes once, in random order, before any comes again, and so does each word of a letter (`Quiz._still_to_come`, FUNK-122): over several quizzes, in memory only, counted when the question ended. A new round never starts with the letter that came last if there is another one to ask. Optionally from a chosen subset; only letters of the keyboard language (Ä Ö Ü ß on German keyboards). The Pixoo shows "?", with the entry's picture as a hint if „Bild auf dem Pixoo“ is on (`hint_image`).
- **Settings** (`settings["quiz"]`): question type, number of questions (5/10/20/endless), letters, hint picture, hint letter, and a reminder that repeats the question after 10/20/30 s without an answer (at most twice per question; a hard time limit would only punish toddlers).
- **End:** after its questions, on Stop, or after 5 minutes without a key press. A finished session with at least one answer is recorded in `settings["quiz_history"]` (last 20): counts, letters that needed retries ("schwer"), how it ended.
- **Keys while a quiz runs:** letter keys and key-map letter actions answer, Enter (and the "replay" function) repeats the question, Space stops the sound, and the volume keys and functions work. Every other key stays silent, so nothing plays over the question; so does a `stand_in` press (the scissors key without an assignment is no answer "X", FUNK-107). The key-map function `quiz` ("Quiz starten/stoppen") starts the quiz with the saved settings, or stops it. Test-keyboard presses answer like real ones, but only real ones count for the progress (FUNK-40).

- **Page (new design, FUNK-92):**
  - A status card: Bereit/Läuft, "Frage n von N" with a progress bar, the counts and the sought letter, start/repeat/stop, the last result, and how it works.
  - Settings and letters cards as on Einstellungen. Letters without a word or sound are dashed, named, and linked to Buchstaben.
  - "Schwere (n)" on the letters card selects the letters whose last question was not right at the first try (progress: asked, streak 0) and that can be asked now (FUNK-122). It only sets the letter selection. While the page is open, the letters that can be asked follow the words (`letter` event → `_quizSoon`), and the button reads them again first.
  - The history as rows with a score bar and the hard letters as chips.

The game logic is `quiz.py`, a pure state machine tested in `tests/test_quiz.py`. Playback, display, SSE (`quiz` event with a growing `rev`), history and timers are injected by `server.py`. Every phase change bumps a token, and playback-end and timer callbacks only act on the token they were made for, so a late callback never touches a newer question. For that, `play_sound_sequence` takes `on_done`, called once however the sequence ended, and stops by generation: a sequence that was cut short never plays its next track. The jingles are synthesized WAVs (`quiz.jingle_wav`), written to the temp dir at start, so the quiz needs no sound files.

API: `GET /api/quiz`, `PUT /api/quiz/config` (what is sent changes; with `change: [names]` only those), `POST /api/quiz/start` (optional `{"config": …}`, saved), `POST /api/quiz/stop`, `POST /api/quiz/repeat`. Pixoo reward animations are FUNK-41; it hooks into `_quiz_show`.

### Progress per letter (FUNK-40)

What is counted, per letter and digit:
- **Presses:** the key pressed outside the quiz. A key-map key counts for the letter it plays.
- **Quiz:** questions about the letter that ended, right on any try, right on the first try, and the streak of first-try answers in a row. A question that was revealed after the last wrong try breaks the streak; a question the quiz was stopped in does not count.

Only the real keyboard counts: the test keys on the parent page (`/api/test`, `/api/press`, test answers in a quiz) do not.

A letter is **gelernt** while its streak is at least the setting (1–10, default 3). A lucky guess does not make it, and a letter the child no longer knows loses the badge again.

The cards show this:
- the tint goes from faint to vivid orange on a log scale, against the most pressed key;
- a line says "12× gedrückt · heute 3× · Quiz 4/5";
- the tooltip adds the last 7 days, first tries, the streak and the last day.

Settings → Fortschritt sets the threshold and resets everything after a confirmation. The threshold stays after a reset.

`progress.py` holds the counters: pure, with its own lock, tested in `tests/test_progress.py`. A `stand_in` press (FUNK-106: the scissors key plays X) is no press of that letter (FUNK-107); counts from before 2026-11-29 include such presses. They are stored in `settings["progress"]`: totals per letter, plus per-day counts (`p`/`a`/`r`/`f`, zeros left out) for the last 30 days. The days run on the container's clock (CET on hsb1).

`server.py` exports them into settings at most every 10 s while keys are pressed, and at once on a parent change. Export and write run under the settings write lock, and the exported copy is never changed in place, so another save never writes half an update. A restart loses at most the last 10 s of presses. SSE sends a `progress` event (the snapshot, with `boot` and `rev`) at most once a second.

API: `GET /api/progress`, `PUT /api/progress/config` (`{"mastery": n}`), `POST /api/progress/reset`.

### Übersicht: play sessions and the dashboard (FUNK-42)

**Play sessions:** every key from the real keyboard (letters, other keys, quiz answers; never test keys) keeps a play session going. 5 minutes (`progress.SESSION_GAP`) without one end it, and a clock set back starts a new one. Each session stores the local day it started, start and end (Unix seconds of the first and last key), all keys, letter/digit presses and quiz answers. Play time is first to last key of each session, booked on the day it started; the keys themselves are also counted per calendar day (`key_days`, 30 days), so a session over midnight makes both days "played". Sessions live in `settings["progress"]["sessions"]` for 90 days, at most 1000, in the order they happened (after a clock set back, the last one is still the running one); they are saved like the other counts, and a reset clears them too. In memory each session also has an `id`, unique for the run, which the tab uses as its key. At every day change, also while nobody plays, the progress loop drops what is past the kept days and bumps `rev` (`Progress.roll_day`), so open pages take the new day, also after the date was set back. Stored times outside 2000–2100 are dropped on load. An older build ignores the key, so a rollback to it drops the sessions at its first save; the other counts stay.

**Was the word heard (FUNK-141):** the next key stops what plays, and with the noise first a child that presses on never hears the word (on 2026-12-01: 40 of 97 words heard to the end). For each word with a spoken track that a counted press plays (letters, digits, ENTER, arrows, favorites; not test keys, not a `stand_in`, not the quiz), the playback thread reports whether the first spoken track ended (`play_sound_sequence(voice=, on_voice=)`) or was cut off before that by a newer sound or a stop. Not counted: a word without a spoken track, one whose spoken track failed or was muted (by the volume it was started with; by the volume at the press if it had not started), and one no player could be started for. A noise that failed changes nothing: the word is what counts. `handle_key` marks the thread while it does what a counted press does (`_counted_press`, `_word_counter`). Counts per day (`n` played, `h` heard), 30 days, since the first one after a reset, in `settings["heard"]`: a key of its own, saved, loaded and reset with the progress. An older build keeps that key untouched and does not count.

**The tab** shows, for Heute / 7 Tage / 30 Tage:
- six tiles: key presses (letters and digits), play time and sessions, quiz right on the first try, letters learned, days played, the most-pressed key;
- "Wort gehört" (FUNK-141), once a word was counted in the period: the share of words heard to the end, and since when they are counted if that is later than the period. Below 60 % (from 10 words on) it says why; if the active set plays the noise before the voice, a button opens the play order in Sets with the focus on it. Nothing is changed by itself. While the button has the focus, the hint stays;
- a bar chart of the last 30 days (key presses, play time or quiz), the chosen period in colour; hover or tap a bar for the day;
- the 40 counted keys on a QWERTZ keyboard, more orange the more they were pressed, a green dot on learned ones; tap a key for its numbers, the words of the active set it plays and a button that opens them in the editor (FUNK-140);
- the top 10 keys (or all 40) with quiz answers, and the last 6 sessions ("läuft" while one runs: the server sends the seconds since the last key, and the page counts on with its own monotonic clock, so a wrong phone clock does not matter);
- under the top keys, up to three letters where a new word brings the most variety (FUNK-140, `dashFew()`, worked out on the page): pressed at least 5 times, and at least 5 presses per word that is on and twice the set's average (all letter presses by all words that are on); a letter that plays nothing comes first. The counts belong to the key, whatever set was active then. Each opens the editor. While the focus is in the list, its letters and their order stay and only the numbers follow; a button that went while the editor was open gives the focus to the next one, or to the table's button;
- two CSV downloads: every kept session, and every key's totals. Semicolons, decimal commas, UTF-8 with BOM, local time, so Excel and Numbers open them directly.

The tab fetches `GET /api/dashboard` (`Progress.dashboard()`: days, periods with per-letter counts, recent sessions, learned letters, `idle`, `boot`/`rev`). While it is open, SSE `progress` events (also the one at midnight) trigger a fetch. Only one request runs at a time; changes meanwhile ask for exactly one more, and only while the tab is open. A response is installed only if newer by `boot`/`rev`/`today`, as in FUNK-40.

API: `GET /api/dashboard`, `GET /api/progress/sessions.csv`, `GET /api/progress/letters.csv`.

- **The day chart is one control (FUNK-136):** `role="slider"`, one tab stop (arrows, Page keys, Home, End, Escape); mouse and finger choose the nearest day by position, a finger can slide
  (`touch-action: pan-y`: up and down scrolls the page, which takes the choice back), a tap on the chosen day goes back to the range.

### UI libraries (FUNK-69)

Tailwind 2.2.19, DaisyUI 4.12.24 and Alpine 3.17.5 are vendored under `static/vendor/ui/<name>-<version>/` with their licenses. Before, they came from jsDelivr on every page load (DaisyUI and Alpine unpinned), so the page broke without internet and changed with upstream releases. Each file has a `.gz` sibling that aiohttp serves when the browser accepts gzip (the CSS shrinks from ~2.9 MB to ~0.2–0.3 MB). `tests/test_vendor_ui.py` pins the sha256 of every file, checks the `.gz` siblings and licenses, and fails if `index.html` loads a script or stylesheet from another host. To update a library, follow the steps in that test's docstring.

### App shell and design system (FUNK-72)

The page has one design system: CSS tokens (`--ui-*`) and `ui-` classes in the `<style>` block, the "Design system (FUNK-72)" part. DaisyUI's theme variables are mapped onto the same tokens (`html[data-theme]`), so tabs that still use DaisyUI classes match the new look. Icons are fixed SVG strings in `FK_UI.ic` (outside the Alpine component, never reactive), shown with `x-html`.

- From 1024 px: a sidebar with the navigation in groups (Inhalte, Lernen, Gerät, Medien & KI), the active set, and a device card (keyboard state and exclusive grab, battery, MQTT, volume, "Alles stoppen"; the card's title opens the keyboard diagnosis). The top bar shows the page's title and the last key with its word, live (`rawkey` / `keypress`).
- Below 1024 px: a top bar (brand, keyboard state, stop) and a bottom navigation with five places; "Mehr" opens the rest.
- `go(tab)` switches tabs and loads what a tab needs (quiz, dashboard, AI log).
- Text and targets (FUNK-98):
  - Secondary text uses `--ui-tx2` / `--ui-tx3`, never a low opacity. `--ui-tx3` measures 5.66:1 on the cards; Tailwind's `opacity-30/40` gave about 2–3:1.
  - Anything tappable outside a sentence is at least 24 px high on phones. Inline links inside a sentence are exempt, as WCAG allows.
  - The footer's version (the shared INSPR adapter's copy button) only gets padding; its renderer stays untouched.
  - Faint text is `ui-faint` / `ui-muted` (`--ui-tx3` / `--ui-tx2`), never `opacity-30/40/50` (FUNK-99; a lab contrast scan of every page found the last ones). Empty letter tiles keep their letter at ≥ 3:1 (`.92`) and carry a dashed border plus "Noch keine Wörter" as the non-color cue. The progress tint is a 6 px bar at the tile's bottom edge, not a wash over the tile: a wash lowered everything on it (the most-played B to 2.04:1). The Übersicht heat keys take black or white ink, whichever contrasts more with the key's fill (FUNK-100: they cross at about 4.6:1, so one always passes).

### Phone layout (FUNK-68)

The page fits a 360 px screen: nothing is wider than the viewport (checked headless at 360, 390 and 768 px on every tab and with the editors open). Since FUNK-72 the sections are in a sidebar on wide screens and in a bottom bar on phones (Buchstaben, Zahlen, Übersicht, KI, Mehr); see § App shell. (The `.fk-navbar`, `.fk-tabs` and `.kbd.fk-wide-only` rules left in the stylesheet belong to the old tab bar and its keyboard hints; no element uses them.) The drawn keyboard scrolls inside its own box. Don't hide overflow on `html`/`body`: it would clip content instead of fixing it.

**Tastatur page (FUNK-133).** Order of the page: picture, panel of the chosen key, legend and lists; from 1316 px the panel stands beside the picture. A chosen key and its panel come
into view (`kbReveal`: tap, "Bearbeiten", suggestion; a press in learn mode, unless it is a test key, a quiz runs or a field has the focus); nothing moves when both are. The picture is at least 560 px wide and scrolls sideways
on a phone: `kbEdges` says on which side it goes on (faded edge and a line). The test keys (`.fk-testkb`) are a grid of eleven to a row that fits 320 px.

### Real-Time Updates (SSE)

The UI uses Server-Sent Events (`/api/events`) for instant updates:

| Event | Data | Trigger |
|-------|------|---------|
| `rawkey` | `{key, raw, timestamp}` | Every keypress (even unmapped) |
| `keypress` | `{letter, word, sound, image}` | Mapped letter press |
| `connection` | Full keyboard status (see `/api/status`) | Keyboard connect/disconnect (toast) |
| `volume` | `{volume}` | Volume change via +/- keys |
| `status` | Full status object | Initial connection; exclusive/grab or battery changes |
| `quiz` | Quiz snapshot (`boot`, `rev`, phase, question, …) | Every quiz state change (FUNK-39) |
| `quiz_config` | `{origin}` | The quiz settings were saved; an open quiz page of another origin reads them (FUNK-126) |
| `sets` | `{set_id, origin}` | A set was added, renamed, deleted, imported or brought back, or its order changed; pages of another origin read the sets again (FUNK-126) |
| `progress` | Progress snapshot (see `/api/progress`) | Counts or play sessions changed, at most once a second (FUNK-40/42); the Übersicht tab then fetches `/api/dashboard` |
| `gen_update` | A generation job (`id`, `kind`, `status`, `filename`, `started`, `finished`, `error`, `error_code`, `error_detail`) | Every job state change; the entry editor routes its own jobs by id (FUNK-72) |
| `letter` | `{set_id, letter, entry_id?}` | A letter was saved, or a finished file was put on an entry; the Buchstaben grid reloads the active set (FUNK-72) |
| `fill_update` | The fill run (`id`, `set_id`, `status`, `total`, `done`, `skipped`, `failed`, `failed_words`, `current`, `stopping`, `error`, `seq`) | Every step of "Fehlende Stimmen erzeugen" (FUNK-75) |
| `ai_accounts` | `{rev, boot_id, origin}` | Account state changed. Reload `/api/ai-accounts` |
| `ai_test_step` | `{origin, id, progress_id, step}` | Progress of an explicit account test |
| `ping` | `{}` | Right before the first `status` of a connection (so a page that has the status knows whether this server pings), then every 15 s (`SSE_PING_SECONDS`, FUNK-142) |

**The page's connection (FUNK-142):** a connection can die without a goodbye (laptop asleep, phone on another Wi-Fi), and a browser has six per server for all its tabs together: the seventh tab stayed blank. `_esLook` runs every second, when the page is shown or hidden, and when it comes back from the back/forward cache. A page that is looked at connects again after 45 s without a `ping` (only if this connection had one: an older server sends none), after a try that takes 20 s (or opens without a first `status`), 3 s after the browser gave up, and when it is shown again. Before that it sends six short requests (2.5 s at most), because the browser's idle connections are probably dead as well and the first real requests would wait for them. A page that is hidden (from that moment: a tab the browser freezes could not close it later) or was opened in the background holds none and does not ask for the status. Every new connection reads what may have been missed (`es.onopen`; what fails is tried again, after 2 s up to every 30 s, as long as that connection is the one that counts), so an event a page needs must also be readable there. Nothing edited is lost, and a keyboard that came or went meanwhile is not told as news.

`/api/status` keyboard fields: `connected`, `exclusive`, `grabbed`, `nodes[{path,name,grabbed}]`,
`device_name`, `device_path`, `battery_level`, `battery_low`, `battery_low_threshold`,
`keyboard_env_pinned`, `searching`, `last_key*`, `last_seen_at`, `last_battery_level`,
`settling`, `gen`, `seq`, `boot`. Each is one consistent snapshot. `seq` rises with every snapshot within one
server process (`boot`): the page (`kbApply`) drops an older one, and one of another process that was asked for before the current process was accepted. After two
failed polls without any accepted snapshot the page shows "Kein Status". `settling` is true
from a (re)start until the first look for the device is done (at most 5 s); only a settled change shows a toast.
`gen` is the listener run: `POST /api/reconnect` returns the snapshot after the restart, and a settled `connected`
of that run or a later one is the result of the search.
`last_seen_at` and `last_battery_level` outlive a disconnect and a restart of funkeykid, and are not on MQTT. The progress loop
(`_keyboard_seen_tick`, never the thread that reads the keys) keeps them in `settings.keyboard_seen` (`device`, `at`, `battery`; one keyboard, the
one seen last): after a disconnect, with a new level, and every 15 minutes while connected, at most once a minute (FUNK-123). Another device's
or malformed values count as unknown. While the keyboard is away the page shows the last level, as a warning at or below the threshold. A sleeping keyboard is normal (FUNK-101): the page shows a gray dot with "Tastatur getrennt" and how to
wake it, and a neutral toast. Amber and pulsing only while "Neu verbinden" looks for it (8 s, then it says whether
it was found); red only when the listener itself does not run.

Fallback: 10s polling for robustness.

### Entry editor (FUNK-72)

Clicking a letter opens the editor: the letter's words on the left (picture, word, what is missing as dots), one word in focus on the right. Shift+←/→ switches letters, ↑/↓ words, Space plays the word, Esc closes.

- **Entry ids.** Every letter entry has an `id` (10 hex chars), unique within its letter. The server gives missing or repeated ids at startup, on reads and on every write (`_ensure_entry_ids`). The editor makes its own for new words. Jobs and the editor find an entry by id, never by word or position.
- **Saves by itself, one entry at a time.** The editor never writes a whole letter. Every change is a small write to one entry, found by id:
  - `PATCH /api/sets/{id}/letters/{L}/entries/{entry_id}`: field-level, validated; files must exist in the library;
  - `POST …/entries`: with the editor's id and position; a repeat returns the existing entry;
  - `DELETE …/entries/id/{entry_id}`;
  - `POST …/entries/{entry_id}/archive`: files nothing else uses go to the archive, then the entry goes, all or nothing.

  Two pages editing different words or fields never overwrite each other. Text is sent 500 ms after the last key.
- **One queue.** One queue (`_edOps`) runs every write and every load in order. A failed write is retried; after 4 failures the queue pauses ("Nicht gespeichert · Erneut", and it retries by itself every 15 s) rather than skipping ahead. Each opening of the editor has a token, so a load for an earlier opening is never shown. A refused write (400) shows its reason, and the letter is reloaded from the server. Leaving the page with writes still pending asks first.
- **Nothing half-saved.** Every entry write snapshots the letter and restores it if `save_settings()` fails (500). An archive also brings its files back. So a retry really saves.
- **Changes from elsewhere.** `letter` events carry the writing page's id (`X-FK-Client`). A page ignores its own and reloads the open letter on others' changes when nothing of its own is pending.
- **Undo.** Discrete steps (switch on/off, choose / take / remove a file, add, remove a word) show "Rückgängig" in the toast. An undo step knows its set, letter and entry, so it also works after closing the editor or switching letters. It writes with `"restore": true`: file names must still be plain library names but need not exist, and text may be as long as a set import allows.
- **Picture.** Shown from `/thumbs/{160|480}/{name}` (both sources through `_safe_file`), cached in `ai-generated/thumbs/`, rebuilt when the picture is newer, and served with `Cache-Control: no-cache` (revalidated, so a replaced picture shows at once). The sources:
  - the AI original, scaled down (JPEG);
  - a library picture (PNG): a small one, like the 64 × 64, scaled up by whole pixels; a larger one, like an uploaded photo, scaled down.

  A library picture more than 60 s newer than its original (a set import replaced it) wins. "So sieht es auf dem Pixoo aus" shows the real 64 × 64 file.
- **So hört es dein Kind.** It plays the tracks the set has switched on, in the set's order, with their volume (capped at 100 % in the browser). Each track shows its real waveform (decoded in the browser).
- **Generation.** A slot (picture or a track) never points at a file that does not exist yet. That was the broken picture while generating, and a failed job left the entry pointing at nothing. A job carries a target `{set_id, letter, entry_id}`. When it is done, the server puts its file on that entry on the event loop, only if the slot is still empty (`_finalize_job`); `gen_update` says `applied`. Explicit choices detach a running job (`POST /api/jobs/{id}/detach`), so it then only fills the library. The states:
  - **run:** the current file stays visible and playable.
  - **done, slot was empty:** the file is on the entry, even if no page was open.
  - **done, slot filled:** "current vs new". The parent compares and takes, discards (the file stays in the library) or runs it again.
  - **error:** the reason, inline.

  Workers store their result; the job becomes `done` only on the event loop (`_finalize_job`), so a parent's explicit choice detaches it until the very end. Choosing a file for a slot (PATCH or media without `if_empty`) detaches running jobs for that slot on the server, from any page.

  Removing or archiving an entry detaches every job aimed at it, running or waiting for review (`_drop_jobs_for_entry`, FUNK-79), so no page keeps a "Prüfen" for a word that is gone.

  A finished job whose file did not go on (`applied: false`) waits for review. Every page (and a reloaded one) shows it as "current vs new". Taking, discarding or "Nochmal" detaches it (= reviewed), and the other pages drop it too.

  After a reconnect the page reads `/api/jobs` and catches up on ended jobs. The response carries `X-FK-Boot` (one id per server process): when it changed, jobs the page knew as running and the server no longer lists were lost, and they show "Unterbrochen …" with a retry.
- **Errors in plain words.** `_provider_error()` turns a failed ElevenLabs/OpenRouter call into a German sentence: 401 key, 402 paid plan or credit, 403, 429, 5xx, no connection. Provider error text is no longer shown or logged, including for 400/422. The app uses its own German messages and classifies failures by HTTP status and structured provider codes.
- **Activity.** A button bottom right lists every AI job of the server (running, to check, failed) with "Prüfen" / "Öffnen". `/api/jobs` keeps the newest 300 finished jobs (`GEN_JOBS_KEEP`).
- **Also:** suggest a word (accept → start the picture and enabled tracks in parallel, skipping any action blocked by its readiness check and EN tracks when the suggestion has no English word · reject → never suggested again), the suggestion prompt, rejected words, library picker with search and preview, upload, archive (files to the archive), remove.

### Zahlen in the entry editor (FUNK-76)

The Zahlen tab uses the same editor as Buchstaben: `openEditor(digit)`. A key `0`–`9` puts it in number mode (`edNum()`): a strip of 0–9 (Shift+←/→), no word list, no on/off switch and no archive, and a **Hintergründe** card instead of the single picture.

- **The digit as one entry.** `GET /api/sets/{id}/numbers/{digit}` returns `{entries: [{id: "number", word, _imageDesc, tracks, enabled: true, image: ""}], backgrounds, track_order}`; `_imageDesc` is the number's `image_subject`. The editor's URLs switch on the key (`_edUrl`), so its queue, undo, slots, compare and library work unchanged.
- **Field-level writes.** `PATCH …/numbers/{digit}/entries/number` takes `word`, `_imageDesc`, `tracks` with the entries' rules (`_entry_patch`: files must exist, `restore` for undo). It refuses `image` and `enabled`, and creates the digit on its first write. Choosing a file detaches running jobs for that slot. A failed save puts the digit back (`_number_save_or_restore`) and answers 500.
- **Backgrounds by name.** `POST …/backgrounds` `{image, enabled?, index?, restore?}` adds one (already there → `existed: true`; at most `NUMBER_BG_MAX`). `PATCH …/backgrounds/{image}` `{enabled}` switches one, and `DELETE …/backgrounds/{image}` takes one off; the file stays, and the answer says where it was, for undo. Each is a small write in the editor's queue, with undo. Every add, switch and removal carries an `op` id. The server remembers its first answer (`_bg_ops`), so a retry gets the same answer and never re-applies an old choice over a newer one. An add answers with a `token`, the identity of that insertion (`_bg_tokens`, in memory; a generated background gets one too, and the whole-digit PUT forgets them). Undo of an add sends `if_token`, so it takes off only that insertion, never one another page made after removing it. Undo of a removal restores the index and on/off state the server reported, and may go beyond the limit. A switch answers `{changed, was, token}` (the background's identity, assigned on first use) and writes nothing if nothing changes. Its undo sends `if_enabled` and `if_token`, so it only switches back if it is still the same background (not one removed and added again) and still as this page left it. Undoing a switch keeps the identity, so the add's undo after it still works. An undo runs only if its write really changed something.
- **Jobs.** A target `{set_id, letter: <digit>, entry_id: "number"}` works like an entry's (`_slot_entry`). A track fills only an empty slot, otherwise "current vs new". A picture job's target kind becomes `BG`: when done, `_finalize_job` adds the background (never twice). A digit with `NUMBER_BG_MAX` backgrounds takes no new KI job, and a picture that lands on a full digit waits for review instead. Its "Hinzufügen" keeps the offer until the add succeeded; only then is the job detached (FUNK-79). The KI-Hintergrund prompt is the counting picture the old editor used ("exactly N <Bild-Motiv>").
- **The whole-digit PUT** (`PUT /api/sets/{id}/numbers/{digit}`) stays for `scripts/seed_numbers*.py` and `regen_number_images.py`; the page no longer uses it.

### Dateien (FUNK-78)

`GET /api/files/usage` (`_file_usage`) walks every set and key map. Per sound and per picture it lists what uses it, at most `FILE_USES_MAX` (50):
- a letter's entry: `IMG`, `FX`, `DE`, `EN`, or the legacy `sound` as FX;
- a digit: `FX`, `DE`, `EN`, the legacy `sound` as DE, or `BG` for each background, switched on or off;
- a key of a key map: `KEY`.

The Dateien tab shows these uses as chips. A click opens the word or digit in the editor. A word chip opens that exact entry (`ed.want`): if it was deleted meanwhile, the editor closes again with "„…“ gibt es nicht mehr" and the usage reloads; it never lands on another word. A key chip runs in the keyboard queue (`kbQueue`). It first reloads the current key map and profile (`_reload()` now returns whether it succeeded). Only if the key belongs to that active profile does it open the key in the Tastatur tab (`kbSelectId`). A key of another profile only says which profile it belongs to: the page never switches profiles there. Filters: Alle, Benutzt, Unbenutzt. The list shows 200 at a time. The usage is reloaded on entering the tab, on `letter` events, on reconnect and every 10 s while the tab is visible, because key-map writes, imports and scripts send no event. Only the answer to the newest request is installed.

Only unused files offer "Archivieren", with a two-step confirm. `POST /api/archive` refuses a name that `_referenced_names()` still finds anywhere in the sets or key maps: 409, naming the first uses. So an entry, digit or key can no longer end up pointing at a missing file. The entry editor's own archive (FUNK-72) is unchanged: it archives only files nothing else uses.

### AI accounts in KI & Dienste (FUNK-152)

- **Vault.** `/data/.vault/ai-accounts.json` (v2, directory 0700, file 0600) stores host keys by environment variable name. Added API keys and optional OpenRouter management keys are encrypted individually with AES-256-GCM using a key derived by HKDF-SHA256 from `FUNKEYKID_VAULT_KEY` (32 bytes encoded as Base64). A missing or wrong master locks the vault. Available host keys keep working. See the threat model in the `aiaccounts.py` docstring.
- **Accounts.** `GET /api/ai-accounts` returns the cached state. Use `doc_rev` for vault changes and refresh, and `rev` for activation and tests (see [API Reference](#api-reference)). Switching affects new jobs. Queued jobs keep their account IDs.
- **Readiness.** The entry editor blocks all actions for a provider if the API key is invalid or a fresh measurement shows zero OpenRouter balance including active grants or exhausted ElevenLabs quota without usage-based billing. OpenRouter requires at least 1 USD for pictures. An earlier refusal for falling below that minimum stands while that measurement is still fresh, even if a later refresh fails; a paid call makes it stale, and the block then lifts. Stale balances and reach estimates never block. Keyboard FX and the set-wide voice fill skip readiness checks (the editor's „Alle erzeugen“ checks them). Each item fails if the provider refuses it. Bulk generation stops on the error kinds listed in `FILL_STOP_KINDS`.
- **One-click test.** `POST /api/ai-accounts/{id}/refresh` is free. “Echt testen” (`POST /api/ai-accounts/{id}/test`) also requests a short OpenRouter reply (about 0.00002 USD, no image) or ElevenLabs “Hallo.” and a 0.5 s sound (about 9–16 credits).
- **Reach.** `aireach.py` uses the balance, applicable key limits and the nonzero average of at least three measured calls per action in the current and previous UTC months combined. Otherwise it uses list-price estimates. A whole word counts one suggestion, one picture, two translations, one sound and the active set's enabled voices. The tighter provider budget determines the count.

### AI costs per call and per month (FUNK-52)

- **What is counted** (`_cost_record`, paid calls except account tests)
  - OpenRouter states each call's charge in its response (`usage.cost`, always included; read by `_or_cost`). It is recorded for every image, word suggestion (each attempt) and translation, even when the answer is unusable, because the call was paid anyway.
  - ElevenLabs documents no per-call cost in its API reference (only the account's monthly counter). So `_tts_bytes` (job, voice test, bulk fill) counts the characters, and the sound worker counts sounds and requested seconds.
  - ElevenLabs is counted as soon as its answer's headers arrive (it has charged by then), before the body, which can break off. A refused request (HTTP error) is not counted.
  - Billing units: the `character-cost` header when ElevenLabs sends a number (its SDK examples read it; the unit is not documented), else characters, with Flash models at half (documented). The voice and sound estimates are separate; a sound estimate appears only when every sound in the period has a stated figure.
- **Ledger:**
  - `DATA_DIR/ai-costs.json`, per UTC day (OpenRouter's periods are UTC) → provider → purpose → `n`, `usd`, `chars`, `seconds`. It keeps the current and the previous month.
  - Updated in memory under a lock (`_costs_rev` counts changes). The AI log's writer thread saves it atomically after every queue item while it has unsaved changes, so a dropped `_COSTS_SAVE` marker (full queue) loses nothing. SIGTERM and exit save it after draining the log.
  - Read at start (`_costs_load`); unknown or broken parts are dropped, and an unreadable file is kept as `.broken`.
  - `tracking_since` (FUNK-97): when counting began (epoch, UTC), never pruned.
    - Set and saved on the first start of a version that has it; a FUNK-52 file without it gets the start of its earliest day. A restart never moves it forward.
    - The summary's `coverage` says per period whether it was counted fully, partially or not at all. The page shows a period counted not at all as "–" with "nicht erfasst" (never $0), and a partial one with "ab …" (local time, like the "gezählt seit …" line).
- **API:**
  - `GET /api/ai-costs`: today, this month and last month, OpenRouter by purpose and ElevenLabs characters/sounds, plus `over_cap`.
  - `PUT /api/ai-costs/config`: `daily_cap_usd` (a warning, not a block) and `elevenlabs_usd_per_1k_chars` (an optional estimate, the standard per-character price). Values must be over 0 and at most 10,000; `null` removes one. Stored in `settings["ai_costs"]`; not writable through `PUT /api/settings`. If the save fails, memory follows what `settings.json` holds (a save can fail after the file was replaced), and the 500 carries the current summary.
- **Page:**
  - The "Kosten" card on KI & Dienste, with both settings.
  - Each log row shows the known cost in USD, characters or credits. Account test results appear in the log and on account cards. They do not enter the ledger or the averages.
  - Over the daily limit, a red line on the card and a "!" on KI & Dienste (sidebar and phone bar).
  - On phones (≤ 560 px) the table fits without sideways scrolling; the call counts go under the amounts.
  - Every recorded call broadcasts `ai_costs` (some paid calls write no log line); the page reloads 1 s after the last one, on SSE reconnect, when it becomes visible again, and at the next UTC midnight.
- **Tests:** `tests/conftest.py` points the AI log and the ledger at a temporary folder for every test, so tests that mock the providers never write a real installation's history.

### KI & Dienste: spending by period and a log that survives restarts (FUNK-90)

- **OpenRouter** (`_openrouter_view`, from `GET /api/v1/key`, falling back to `GET /api/v1/auth/key` on 404):
  - `usage` is the key's **all-time** spend. A key `limit` applies per `limit_reset` period (daily / weekly / monthly in UTC, the week Monday–Sunday) or for ever (`null`), and `limit_remaining` belongs to that period.
  - The account card shows balance from `/credits` separately from the key limit. A missing limit is unknown, an explicit null means unlimited. If the balance or remaining limit is unknown the reach is at most an upper bound. Pictures need at least 1 USD in the account.
- **AI log:**
  - Kept in `DATA_DIR/ai-log.jsonl`: one JSON object per line, the newest `AI_LOG_MAX` (200), read at start (`_ai_log_load`).
  - Appended under a lock, because worker threads log too. The file is rewritten to the newest entries at 2 × 200 lines.
  - Broken lines are skipped; a write error is printed and never fails the request.
  - Successful entries keep prompts and short answers. The app checks provider output against the exact credentials it holds. API, SSE and MQTT checks add best-effort protection. This excludes user content, request echoes, coincidental matches and data predating a key, apart from the log migration. Errors keep a classification and a local explanation. Startup rewrites changed logs and discards historical error text even when the vault is locked.
  - Writes run on one writer thread behind a bounded queue, never on the request path. Compaction starts from the writer's own copy of what is on disk, and a missing final newline is repaired before the next append.
- **Stopping (SIGTERM):** the container runs `python3 server.py` as PID 1 without an init, so before FUNK-90 it ignored docker stop's SIGTERM and was SIGKILLed 10 s later (measured: 10.1 s, exit 137).
  - `_watch_sigterm` handles SIGTERM as an event-loop callback: it writes the queued log entries (at most 2 s) and ends with `os._exit(143)`.
  - Measured in a container: stop in about 0 s, exit 143, the entries on disk.
- **Page:** status and actions in German (Fehler, Verworfen, Gesendet; Wortvorschlag, Bild, Stimme …), the date for entries before today, and "Heute N Einträge, davon M Fehler".
- **Rollback:** the file is new data, so the release follows DEPLOY.md's migrating-release steps. Releases before it ignore the file, as proven in the lab.

### Versionen: release history (FUNK-88)

- **Module:** `releasehistory.py` ports hausnetz's `internal/releasehistory` at tag `v261128145301.0.0` (itself a port of Aeon `afb08c06`; UI after Hausvogt `4c23de53`). The schema is `inspr.release-history.v1`, written like Go's `encoding/json`, so the files are byte-compatible with the other INSPR products.
- **Building the history** (`build`): annotated `v<version>` tags (funkeykid's earlier `"<v> (stable #N): …"` messages and the INSPR `"funkeykid v<v> · <scheme> · <channel> · release_sequence <n> · <headline>"` both parse), `version.json` at each tag, the first-parent `version.json` history for source commits, and the commits between releases.
  - Commits are classified by their conventional prefix and grouped as features, fixes or other; a ticket's frozen group decides for unprefixed commits.
  - At most 300 commits per release.
- **Frozen notes:** `freeze` (at reservation) and `notes_from_snapshot` (strict reading) handle `release-notes/<v>.json`. Releases after `LAST_UNCAPTURED` (`261128154900.0.0`) must have one.
- **Checks:** `validate` (schema) and `validate_sources` (offline: matches `version.json` and every capture; a test runs it on the committed files).
- **API:** `GET /api/releases` (the history plus `current` and `live_since` = process start), `/api/releases/pending`, `/api/releases/{version}`. Responses are Go-style JSON, `Cache-Control: no-store`, and `503` if the file is missing or invalid.
- **Page:** Versionen is in the navigation and the footer, with hash links `#/releases/<version>`.
  - Releases are grouped by day, with the badges "Läuft hier", "Neu" and "Noch nicht veröffentlicht".
  - The detail shows highlights from the frozen pills and benefits in DE or EN (falling back to the other language, marked), tickets, code changes by group, and evidence.
  - "Neu seit deinem letzten Besuch" is kept in `localStorage` (`funkeykid.releases.lastSeen`, never lowered by a rollback; nothing on the first visit).
  - Compare and weekly views from hausnetz are not ported yet.

### Redo old voices; a new voice starts with one word (FUNK-87)

- **Modes:** a fill run has `mode`: `missing` (FUNK-75) or `redo`. `_fill_items(set, kind, mode)` covers the words by letter, then the digits.
- **Redo selection:** redo takes every DE voice whose file the current voice did not make (`_made_by`: the voice record matches voice, model and language; no record = an older voice). Switched-off tracks are skipped.
- **The swap:** each redo job's target carries `replace: <old file>`. `_finalize_job` swaps only while the slot still holds that file; otherwise the new file goes to the library. Old files are never deleted.
- **First word:** a voice not yet approved (`voice_languages[lang].approved == {voice_id, model}`, or the run's own `approved_profile`) makes one word with `hold`. `_finalize_job` keeps it off the word (`held_target`), and the run waits in `phase: "sample"` with `sample {word, file, voice_name, …}`.
  - POST /api/fill/continue `{run_id, job_id}` (`job_id` = `run.sample.job_id`, the sample the page played): approves the voice, puts the sample on its word (`_fill_apply_held`, same checks) and goes on.
  - POST /api/fill/stop: ends it; the sample stays in the library.
  - Another voice chosen meanwhile, or 30 min without an answer: the run stops.
  - The page that started the run plays the sample once; others offer "Anhören".
- **Approval in Einstellungen:** POST /api/voice-languages/{code}/approve `{voice_id, model}`, only for the voice set now. The card offers "Freigeben" after a test of exactly that voice.
- **Editor:** "Alle erzeugen" makes only the first word while the voice is not approved.
- **Count:** GET /api/voices/outdated?set_id= counts what a redo would make (count, numbers, chars, by_voice). It drives the "Stimmen neu erzeugen" button.
- **Not a native voice (FUNK-89):** the voice's own language is stored with the choice (`voice_languages[lang].voice_language`, from the library or account voice; the defaults Rachel/Adam are English, `KNOWN_VOICE_LANGS`). The view reports `native` (true / false / null if unknown). The voice card and the ask banner of "Fehlende Stimmen" / "Stimmen neu erzeugen" warn; the banner's main button becomes "Stimme wählen" (opens the picker) and the run is still possible as "Trotzdem erzeugen". The picker warns after choosing a voice of another language.

### Voices per language (FUNK-85)

`settings.voice_languages` is the one source for every spoken track. It maps a language code to its label, ElevenLabs `voice_id` and name, and `model`. The track kind is the code in capitals (de → DE).
- **Requests:** `_voice_profile(lang)` / `_profile_for_kind(kind)` feed `_tts_request`, which sends the voice, the model and `language_code`. Models in `TTS_MODELS_WITH_LANGUAGE` take the code; `eleven_multilingual_v2` does not, it guesses the language from the text. The default model is `eleven_v4`.
- **Why:** the old default German voice was Rachel (American English) on multilingual v2, so one-word texts ("Ball", "Bär") came out English.
- **Every path:** the editor, fill runs and the old number endpoint all use the profile.
- **Old settings:** `tts_voices` and `numbers_tts` are only copies, kept so an older version speaks with the same voice after a rollback. `numbers_tts` is no longer writable through PUT /api/settings.
- **Record:** `_voice_meta_record` writes which voice, model and language made each generated file to `ai-generated/voice_meta.json` (GET /api/voices/meta).
- **Picker:** GET /api/voices?source=library|mine proxies ElevenLabs' shared library (filtered by language, gender, age, search) or the account's voices. It needs the key permission "Voices: Read" and is cached for 10 minutes. Previews are ElevenLabs' own clips, so listening is free.
- **Test:** POST /api/voices/test speaks "Bär. Eis. Ball. Bagger." (per language) in the saved or a candidate voice. The result is cached per voice, model and language under `ai-generated/voice-tests/`.

### Suggestions belong to their letter (FUNK-84)

`api_suggest_word` checks every answer with `_fits_letter`: the word starts with the letter (Ä is not A), and for ß it contains ß.
- For Ä/Ö/Ü the prompt states that the umlaut is its own letter.
- A wrong or excluded word is retried with a precise correction ("NICHT „Uhr“: es beginnt mit U, nicht mit Ü.").
- After 3 attempts the parent gets an honest error, never a wrong word.
- The editor's suggestion card shows the whole word (wrapping), its sound idea, and the buttons on their own line.

### Sound-effect instructions in English (FUNK-83)

ElevenLabs' sound-effect model only understands English. No guessing at the language: every sound instruction is rewritten to short, concrete English right before it is sent (`_to_english`, OpenRouter `TRANSLATE_MODEL`, "unchanged if already English").
- The rewrite is cached per text (`_en_cache`), so regenerating costs nothing extra.
- The default instruction "Clear, distinct {word} sound effect" gets the English word too.
- The job records `prompt_sent`; the AI log shows `translate` when the text changed.
- The entry keeps its own text. Voices (TTS) are never touched.
- Without an OpenRouter key the instruction is sent as it is. With a key, a failed rewrite stops the job before ElevenLabs (nothing paid) with OpenRouter's own reason (`_to_english_ex` keeps the exception; `_provider_error`: credit, key, connection), prefixed "Übersetzung ins Englische: ".

Suggestions: `api_suggest_word` always appends a fixed rule after the (editable, often German) prompt: `word_en`, `sound_description` and `image_description` in English. Both descriptions then go through the same rewrite, in an executor; if that fails, they are kept.

### Dialogs (FUNK-80)

The page uses no `prompt()`/`confirm()`. `ask({title, text, input, value, max, ok, danger})` opens the app's own dialog and resolves `true` (or the trimmed name for an input) or `null`.
- It is used by: archive in the editor; Sets new / duplicate / rename / delete; Tastatur duplicate / rename / delete; Fortschritt zurücksetzen; Lautheit normalisieren.
- Focus goes to the name field, or to "Abbrechen" for destructive questions (a red button), and returns afterwards. Enter confirms, Esc cancels.
- Keys typed in the dialog never reach the page's own key handling. While a dialog is open, every other part of the page is `inert` (no Tab, no click), and `onKeyGlobal` gives Escape to the dialog first. Focus returns to where it was, or to `returnTo` if that place is hidden by then (archive: "Mehr Aktionen").
- A second `ask` cancels the first.
- A dialog never runs inside a queue: callers ask first, then queue the work (FUNK-63). The editor's archive checks after the answer that the same opening (token) and word are still there.
- **Layers (FUNK-94):** the root `x-effect` keeps one rule for modal layers. The topmost of the confirm dialog (`.ui-dlg-scrim`), the voice picker (`.ui-vp-scrim`) and the set import (`.ui-imp-scrim`) is the only live direct child of the app root; everything else is `inert`, including a covered import. Under the voice picker and the import, the toast stays readable. Escape follows the same order (`onKeyGlobal`), and focus moves to the next layer when one closes.
- **Set importieren** is a root-level sheet (not inside the Sets tab), so a preview that arrives after the parent left Sets is still seen. A click outside does nothing, because closing cancels the staged import. A commit error is shown inside the sheet (`role="alert"`).

### Fehlende Stimmen erzeugen (FUNK-75)

The Buchstaben tab shows "Fehlende Stimmen erzeugen" with a count when words of the active set have no German voice and the set plays DE. A confirmation shows the ElevenLabs characters it will use, compared with what is left, and roughly how long it takes. Then `POST /api/sets/{id}/fill-voices` (`{kind: "DE"}`) starts one run on the server.

- **One run at a time, word by word.** A second start gets 409 and the running state. The run goes through the letters in order, on the event loop (`_fill_worker`). Each word is an ordinary DE job (`/api/generate/track`'s TTS path, with the spoken text if one is set, else the word). It carries a target, so `_finalize_job` fills the slot only if it is still empty. Its job is marked `batch: <run id>`.
- **Checked again before each word, and when its voice is done.** If the entry is gone, its slot is filled, its track is switched off for that word, or another job is filling it (`_slot_job`), the word counts as skipped. A batch job also stores its `text`. `_finalize_job` puts the file on the entry only if the word still wants that same text. If the word was renamed or got a new spoken text, switched off or filled meanwhile, the file only goes to the library (target cleared, no review offer), and the word counts as skipped.
- **One paid job per slot.** `/api/generate/track` with a target returns a job already running for that slot with the same text (any of them; `existing: true`) instead of starting a second one. When the parent clicked "Erzeugen" for a word the run is just making, the page treats that job as its own click: it plays once when it lands, like any other. Another text gets its own job. The page starts a run through the editor's write queue, so a word renamed a moment ago is saved before the run reads it.
- **Errors.** An error classified as `key_invalid`, `payment`, `permission`, `quota` or `account_gone` stops the run with the parent-facing reason. So does a voice that could not be saved on its word (`save_settings()` failed; the job has `save_failed`, and its file waits for review in the editor). The next run ("Weiter") attaches that file to its word if the word still wants the same text (`_fill_saved_result`, `_fill_attach`), so the same voice is never paid for twice. An exception that escapes a worker still ends its job as failed, so no slot stays "busy" for ever. An error classified as `rate_limit` is retried after 10 s and again after 30 s. Three failures in a row stop the run. Any other failure is counted, the word is listed, and the run goes on.
- **Progress.** Every step goes out as `fill_update`. `GET /api/fill` serves the current or last run, so a reloaded or second page shows the banner too. Every state, and every response, carries one `seq` across runs and restarts (wall-clock ms, then +1). A page never installs an older one, such as a late GET from before a run ended. Its states: running (with "Anhalten"), done, stopped or error (with "Weiter"). `POST /api/fill/stop` ends the run after the word it is on.
- **Restarts.** The run lives in memory like the jobs. After a restart it is gone: a newer `seq` with no run, where the page knew one running, shows "Unterbrochen …". "Weiter" starts a new run, which only makes what is still missing.
- **Quiet.** Batch jobs never autoplay in the editor and get no toast each. The library refreshes once, when the run ends, with one summary toast.

### Settings Auto-Save

All settings changes are auto-saved with 300ms debounce. No manual save button needed. Toast notification "Gespeichert ✓" confirms each save.

Volume changes from the physical keyboard (+/- keys) are also persisted to settings.json.

**Crash-safe writes (FUNK-67).** `save_settings()` serializes everything first and then calls `atomicwrite.replace()`, tested in `tests/test_atomicwrite.py`:
1. it writes `.fk-<target tag>-<random>.tmp` beside the file, with the old file's owner and mode, and fsyncs it;
2. it renames the temp file over `settings.json` and fsyncs the directory.

A crash or power cut then leaves the old file or the new one, never a truncated one. A single-file bind mount cannot be renamed over (Linux answers `EBUSY`). In that case the file is rewritten in place with one write and fsync, and the process stays in that mode. The log says once which mode is in use: `[settings] settings.json is written atomically (temp file + rename)` or `… in place: …`. Temp files a crash left behind are removed at startup. The atomic mode needs the whole data folder mounted as `/data`, which hsb1 has done since FUNK-67 / OPS-701 (see DEPLOY.md).

**A failed save changes nothing (FUNK-111).** Tested in `tests/test_server_saving.py`:
- `save_settings()` puts the file back as it was if the write fails, also after the rename or halfway through an in-place write. If that is impossible it raises `_SaveUncertain`: the file may hold the new settings.
- Requests change settings only inside `with _saving(...)`. It names the keys the body sets (`"keymaps"`, or `(dict, key)`). The body replaces these values and never changes one in place. If the save fails, the old values are put back and the `_save_errors` middleware answers 500 with the reason in German. After `_SaveUncertain` the change stands, and the answer says so. `after=` runs when the change stands: announcements and runtime state go there.
- Key presses use `_keep()`: volume, next set and favorites always take effect. If they cannot be saved, the next save that works remembers them.
- The entry editor and the generation jobs have their own undo in memory (FUNK-72, FUNK-75).
- On the page, a set action says success only after a confirmed answer. Then the sets are read again. `setPick` is the set picked in the navigation; `activeSetId` is the one the device confirmed.

### Footer

Shows the version, build SHA (first 7 chars) and GitHub repo link.

- **Version display:** INSPR-CalVer3 (FUNK-60). One thin ES-module adapter at the end of `index.html` calls the shared `renderVersion` and `attachVersionInteraction` from `static/vendor/inspr-versioning/`. Pretty is the default, with SemVer selectable. The brand colour is resolved from the theme's primary colour.
- **Interaction:** the tooltip and accessible name carry the exact canonical version and the UTC time. A click or tap copies the canonical version (no `v`, `.0.0` kept).
- **Legacy and unknown schemes** render plain.
- **No runtime fetch:** the bundle is never fetched from inspr.at at runtime. Its bytes are pinned in `versioning_bundle.py` and verified by pytest and the Docker build.
- **`/api/version`** returns `version`, `version_scheme`, `release_channel`, `release_sequence`, `build`, `repo` and `build_time`.

---

## Deployment

### Quick Hotfix (no CI)

```bash
# Python files (requires restart)
scp server.py mba@hsb1.lan:/tmp/fk.py
ssh mba@hsb1.lan "docker cp /tmp/fk.py funkeykid:/app/server.py && docker restart funkeykid"

# Static files (no restart — aiohttp serves from disk)
scp static/index.html mba@hsb1.lan:/tmp/fk.html
ssh mba@hsb1.lan "docker cp /tmp/fk.html funkeykid:/app/static/index.html"
```

**Important**: Hotfixed files are lost at the next recreate: a roll, a nixcfg switch that changes the spec, or the Saturday `compose-hsb1-update.timer`. Always commit, push and release.

### Full CI Deployment (release → locked roll)

A push to `main` only publishes `:<commit-sha>`. hsb1 runs `:latest`, which moves only with a release:
1. Run `scripts/reserve_version.py` and merge through a PR.
2. Tag `v<version>`. CI publishes `:<version>`, the release manifest, then `:latest`.
3. Roll only funkeykid on hsb1, under the stack lock, with a dry run first.
4. If the release changed `scene/funkeykid.js`: deploy the scene too. It is a separate file on hsb1 that the roll does not touch, so `/api/version` can be right while the display runs the old scene. Then check its checksum and the display (DEPLOY.md § The Pixoo scene).

The exact commands are in DEPLOY.md § Versioning and § "Normal: Release → CI → locked roll on hsb1". Never run compose from `~/docker`; hsb1's compose file is rendered from nixcfg.

### After Container Recreate

The Dockerfile includes bluez + Pillow. After image pull, these are baked in. Manual `apt-get install` only needed when hotfixing the running container (which uses the old image).

### Pixoo scene (FUNK-102)

`scene/funkeykid.js` on pixoo-189, run by pixdcon2-edge:
- Subscribes to `home/hsb1/funkeykid/display`, and to the retained `home/hsb1/funkeykid/keyboard-info` for the start screen (PIXD-122)
- Loads pictures from `images/` next to itself (funkeykid's `images/` directory, mounted read-only)
- Renders: bg image + letter (top-left, big font) + word (bottom-center on 50% darkened strip)
- Bottom 8px of bg image darkened by halving RGB values → readable text on any background
- Text as the fonts can draw it (PIXD-126): NFC first, then the base letter for anything without a glyph
- Idle: shows the last bg image after `idle_timeout_ms` (device setting, 15 s by default; 10 s if it is not set)
- Hot-reloads on file change (ScenesWatcher)

Its `name` stays `funkeykid`, because the device's saved settings hang on it. It may import only Node built-ins and pixdcon's two documented modules (`tests/test_scene.py` checks both). Deployment: DEPLOY.md § The Pixoo scene.

**Tests.** The scene runs in pixdcon, so its pixels are checked in the pinned pixdcon2 image (`scene/PIXDCON2_IMAGE`, by digest):

```bash
python3 scripts/scene_goldens.py            # CI job "scene"; needs docker and Pillow
python3 scripts/scene_goldens.py --update   # after an intended change: write the frames, look at them, commit
```

`scene/golden/fixtures/` holds one scenario per picture (pixdcon's scenario format: frozen time, MQTT messages, optional `elapsedMs`) and `scene/golden/frames/` its picture. `scene/golden/cases.json` holds contract cases that must look exactly like an existing golden or another case (unsafe outranks waking, decomposed umlauts, malformed messages, invalid volume totals …). `scene/test/*.test.mjs` covers what no still picture shows: heartbeat expiry, wake-up, frame rates, slow pictures, two displays, destroy; it runs with `node --test` in the same image and the same CI job. `scene/golden/images/` has only what the scenarios show. Runtime behaviour around a scene (loading, MQTT ownership, render loop) is pixdcon's and tested there.

**home scene** (`scenes/pixoo/home.js`) on pixoo-159:
- Subscribes to `home/hsb1/funkeykid/keyboard-info` (retained)
- Header indicator at x=30,33,36 y=3: 3 green dots (connected), 2 gray dots (disconnected)

(The home scene belongs to pixdcon; change it through a PIXD ticket.)

To update images, put them only into `~/docker/mounts/funkeykid/images/`; pixdcon sees the same directory through its mount. Then restart the instance that drives pixoo-189 (`docker restart pixdcon2-edge`), because pixdcon caches images per process.

---

## Favorites (v2.2+, words since FUNK-117)

- **Tab key**: The word heard last becomes a favorite, or is none any more. After something that is no word (number, key sound, random sound) it changes nothing and says so (FUNK-116)
- **Shift + 1…0**: Plays the active set's favorite 1…10; its word is the place from then on
- A favorite is a word of a set: `settings["favorites"]` is a list of `{set, letter, id, entry_index}`. `id` is the entry's id, so it stays its word through edits. `entry_index` (its place among the enabled words when it was marked) is only for releases before FUNK-117, which know a favorite by letter and that number; they run on the same list
- Up to 10 of a set. One whose word is gone stays in the list and takes no place (undo or an earlier state may bring the word back; no new set gets the id of a deleted one that a favorite still names); a word that is off keeps its place and is silent. Of more than 100 in all, the oldest whose words are gone are dropped
- `_migrate_favorites()` at start: those without an id become the words they point to now in the active set; saved with the next save
- The list is replaced, never changed in place: by a key under `_settings_write_lock` (`_keep`), by a page in `_saving("favorites")`. Tab and Shift + digit take that lock before `_place_lock`, so they never act on a page's write that is then taken back; the word editor's writes change an entry list within it, too (`_entries_saving`). Every change raises `_fav_rev` and sends the SSE event `favorites` with `{boot, rev, favorites}`; `GET /api/favorites` and the answer of the PUT carry the same, and a page keeps the newest
- The Letters page shows them above the letters, with their keys (`favRows`: the page finds each word in its own copy of the set); the star in the word editor marks a word. Both write through the editor's queue (`favSet`), so a word just added exists by then
- Each page change has its own id (`op`; the server remembers the last 300 since its start): a retry answers the same and changes nothing more, and only a change that did something offers an undo. An undo names that id (`undo`): a removal is put back where it was (`_fav_order` keeps the places of those taken away; also as an eleventh, once), a mark is taken away only while it is still the one that change made. After a restart of the server there is nothing to undo

---

## Position Memory (v2.2+)

Switching letters does NOT reset the cycle position. Example:
- Press W → Wasser (idx 0)
- Press W → Wal (idx 1)
- Press A → Affe
- Press W → Wal (idx 1, the word you left off at); W again → Wind (idx 2)

Implemented via the `letter_place` dict (letter → the word played last) — never reset on letter change; a set switch drops it (`_new_place`).

The place is a word, not a number (FUNK-116): its entry id, and the index it had. So a word that is added, removed or switched off meanwhile moves no place; if the word itself is gone, the next press plays its neighbour. A press reads the active set once and takes its words, numbers and track order from that one: the set may be switched, deleted or edited meanwhile. All of it (with the numbers' pictures and what was heard last) belongs to one set and changes under `_place_lock`, which is never held while something is saved.

---

## "Nochmal" (Enter, function `replay`)

Plays again what was heard last and moves no place (FUNK-116): a word (also one played with the arrows or as a favorite), a number with the same picture, a key's own sound with its picture, or a random sound. `_heard` says what it was; `_again()` finds it in the active set under `_place_lock`, so a switch right after Enter never makes it another set's. A word that is gone or switched off since is not played, and after a set switch there is nothing to repeat. What a quiz plays does not count; while a quiz runs, the key repeats the question.

---

## Arrow Key Navigation (v2.6+)

Four arrow keys provide sequential navigation through all sounds:

| Key | Action | Wraps? |
|-----|--------|--------|
| RIGHT | Next word of the set (A1→A2→...→A4→B1→B2→...) | Yes, Z last → A first |
| LEFT | Previous word of the set | Yes, A first → Z last |
| DOWN | Jump to next letter's first entry (A→B→C→...→Z→A) | Yes |
| UP | Jump to previous letter's first entry (Z→Y→...→A→Z) | Yes |

- They go on from the word played last, however it was played, also after a restart (the place is kept in `/data/place.json`, FUNK-139); after a set switch, or with no kept place, RIGHT and DOWN begin at the first word, LEFT at the last word and UP at the last letter (FUNK-116)
- Arrow keys bypass debounce for responsive rapid navigation
- All four directions wrap around — a child can hold RIGHT forever

---

## Blacklist (v2.3+)

Rejected AI word suggestions are blacklisted per letter:
- Persisted in `settings.json` under `blacklist: {U: ["Uhu", "Unke"]}`
- The page sends one word (`{"add": word}` or `{"remove": word}`), so two open pages do not lose each other's; the whole list (`{"words": [...]}`) is still accepted (FUNK-124)
- Excluded words sent in AI prompt as system message with explicit "NICHT X" lines
- **Server-side validation**: Even if the AI returns a blacklisted word, the server rejects it and auto-retries (up to 3 attempts, increasing temperature)
- Editable in the letter edit modal (collapsed at bottom)

---

## KI-Log (v2.3.5+)

The log in the "KI & Dienste" tab shows the AI requests and their answers (a translation that leaves the text unchanged writes no entry; its cost is still counted):
- The newest 200 entries (`AI_LOG_MAX`), kept in `/data/ai-log.jsonl` across restarts (FUNK-90)
- Real-time updates via SSE `ai_log` event
- Each entry: action, model, prompt (truncated), response, status badge
- Expandable details per entry

---

## Configurable AI Models & Prompts (v2.3.4+)

Under Einstellungen → KI-Anweisungen:
- **Geräusch**: template with the `{word}` placeholder
- **Bild**: template with the `{description}` placeholder
- **Modell für Wort-Vorschläge**: dropdown with free/cheap/frontier models
- **Wort-Vorschlag**: template with the `{letter}` and `{excluded}` placeholders

---

## Async AI Generation (v2.2+)

Sound and image generation runs in background threads:
- API returns job ID immediately
- SSE `gen_update` events notify UI on status changes (queued → generating → done/error)
- The activity button (bottom right) shows running, finished and failed jobs (FUNK-72)
- File lists auto-refresh on completion
- Every job thread runs through `_job_run` (FUNK-146): whatever escapes a worker ends its job as failed („Ist abgebrochen …“) unless it already has a result, and every job's end is handed on exactly once (`_ended`, set by `_job_finished`). The fill run goes through it too. An image job whose preparation fails (model setting, folders) ends before anything is sent („Konnte nicht vorbereitet werden …“). A stored result stays done even if its own log line fails afterwards.

---

## MQTT Topics

All topics use prefix from `settings.mqtt.topic_prefix` (default `home/hsb1/funkeykid`).

| Topic | Direction | Retained | Payload |
|-------|-----------|----------|---------|
| `…/display` | publish | no | `{letter, word, image, color, timestamp}` |
| `…/keyboard-info` | publish | **yes** (qos 1) | `{online, connected, exclusive, battery_level, battery_low, device_name, heartbeat_s, timestamp}` |
| `…/debug` | publish | no | `{timestamp, level, message}` |

**Consumers:**
- `…/display` → `scene/funkeykid.js` (Pixoo64 letter rendering)
- `…/keyboard-info` → pixdcon `home.js` scene (keyboard status dots in header) and the funkeykid scene's start screen (FUNK-58 contract, rendered since PIXD-122)

**keyboard-info contract (v3.2.0)**, also in the `display.py` docstring:
- Re-published on every change and as a **heartbeat every 10 s** (`heartbeat_s`). Treat 3 missed beats as offline.
- **MQTT last-will**: if funkeykid dies or loses the network, the broker replaces the retained message with `online: false` and everything else false/null. A clean stop publishes the same. The next (re)connect publishes `online: true` again.
- `exclusive: false` while `connected: true` means a grab failed and keys can reach the host: show it as a warning.
- `battery_low` is computed by funkeykid from `settings.battery_low_threshold`, so consumers don't need a threshold of their own.

---

## Known Gotchas

1. **Audio null sink**: mba (uid 1000) PipeWire has null sink. ALWAYS use kiosk (uid 1001)
2. **Docker /dev/input**: keep it a bind mount (`/dev/input:/dev/input`), which makes BT devices connecting after container start visible within ~1 s. "Neu verbinden" restarts the listener.
3. **pixdcon image cache**: `loadPixooImage` caches per process. Restart the driving instance (`docker restart pixdcon2-edge`) for new images
4. **Umlaut filenames**: NEVER use ä/ö/ü/ß in filenames → use ae/oe/ue/ss
5. **Hotfix volatility**: `docker cp` changes are lost at the next recreate. Always commit, push and release
6. **Startup sounds**: 3s grace period prevents stale BT events at container restart
7. **Small AI models**: Ignore exclusion lists — use system message + server-side validation + auto-retry

---

## API Reference

**Refusals (FUNK-131).** The page shows the `error` of a 4xx/5xx answer as it is, so it is a German sentence for the parent: what is wrong or
what to do, without names of fields. Raise `_Refused("…")` (or the module's own error); never a plain `ValueError`, its text could be Python's own.
What no page sends is `_BadRequest("…")` / `_bad_request("…")`: the parent reads "Ungültige Anfrage. Bitte die Seite neu laden.", the English `detail`
is for whoever wrote the request. The page never compares with a sentence: what it must recognize has an `error_code` (`entry_gone`, `job_gone`,
`voice_unapproved`). `tests/test_server_refusals.py` collects all of them and fails on an English one; the release history's interface is the one exception.

| Method | Endpoint | Purpose |
|--------|----------|---------|
| GET | `/api/version` | Version + build + repo |
| GET | `/api/events` | SSE stream |
| GET | `/api/status` | Keyboard + system status |
| GET | `/api/diagnostics` | BT + device diagnostics |
| POST | `/api/reconnect` | Restart keyboard listener |
| GET/PUT | `/api/settings` | Global settings. PUT changes only the fields it is sent (`SETTING_CHECKS`), all of them or, with 400, none; `ai_prompts` is merged field by field, and a blank prompt means the default. The answer has the stored values (FUNK-108); the SSE event `settings` {origin} tells the other pages (FUNK-120) |
| GET/POST | `/api/sets` | List/create sets |
| GET/PUT/DELETE | `/api/sets/{id}` | Set CRUD |
| POST | `/api/sets/{id}/activate` | Switch active set |
| GET/PUT | `/api/sets/{id}/letters/{L}` | Letter entries |
| POST | `/api/sets/{id}/letters/{L}/entries` | Add entry |
| DELETE | `/api/sets/{id}/letters/{L}/entries/{i}` | Delete entry |
| POST | `/api/test/{letter}` | Simulate keypress |
| GET | `/api/keymap` | Key map of the active profile + functions + unassigned presses (FUNK-62) |
| PUT/DELETE | `/api/keymap/{id}` | Assign an action to a key id / back to built-in |
| POST | `/api/press/{id}` | Press a key by id like the keyboard (`?dry=1`: resolve only) |
| GET | `/api/keyboards` | Keyboard profiles (summary + silhouette) and the active one (FUNK-63) |
| GET | `/api/keyboards/{id}` | One profile with the absolute key layout |
| POST | `/api/keyboards/{id}/activate` | Make a profile active (its key map drives the keyboard) |
| POST | `/api/keyboards/{id}/duplicate` | Custom copy of a profile and its key map (`{"name"}` optional; `"activate_if_active": true` makes the copy active if the source still is) |
| PUT/DELETE | `/api/keyboards/{id}` | Rename / delete a custom profile |
| PUT | `/api/keyboards/{id}/keys/{slot}` | Edit a custom key: `label`, `name`, `shift`, `altgr`, `fn`, `icon`, `code`, `w` |
| GET | `/api/keyboards/{id}/export` | Profile + key map as a JSON file (FUNK-64) |
| POST | `/api/keyboards/import` | `{"bundle", "name"?}`: new custom profile from an export, never activated |
| GET | `/api/set-backups` | Kept sets that differ from now: `{rows: [{id, at, why, set, name, letters, words, deleted, changes}], kept, unread, damaged}` (FUNK-114) |
| POST | `/api/set-backups/{state}/restore` | `{set}`: add that set from a kept state → `{id, name, missing}` (FUNK-114) |
| GET | `/api/sets/{id}/export` | The set as a ZIP: `funkeykid-set.json` + `sounds/…` + `images/…` (FUNK-43) |
| POST | `/api/sets/import/preview` | Multipart `file`: check a set ZIP, return a token, the counts and each file's status |
| POST | `/api/sets/import/commit` | `{"token", "name"?, "resolutions"?, "activate"?}`: import as a new set |
| POST | `/api/sets/import/cancel` | `{"token"}`: drop a preview |
| GET/PUT | `/api/language` | Language (`de`, `us`), `family` (`pc`, `mac`), `numpad`; what "Standard" means |
| POST | `/api/suggest-word` | AI word suggestion |
| POST | `/api/generate/sound` | Generate sound (ElevenLabs) |
| POST | `/api/generate/image` | Generate image (Gemini) |
| POST | `/api/archive` | Archive a file |
| GET | `/api/archive` | List archived files |
| POST | `/api/archive/restore` | Put an archived file back into the library |
| GET | `/api/files/usage` | What uses each sound and picture: letter entries, digits, key maps (FUNK-78) |
| GET/PUT | `/api/blacklist/{letter}` | Get blacklisted words / reject (`add`) or allow (`remove`) one |
| GET | `/api/jobs` | List generation jobs |
| GET | `/api/integrations/status` | Refresh the active accounts for older clients (free) |
| GET/POST | `/api/ai-accounts` | Read the cached snapshot or check and store a new account. Send the applicable revision in `rev`. Vault edits require `boot_id` and, for single-account changes, `generation`. Add, replace and test require an operation ID. Tests also require the boot ID from the snapshot. |
| POST | `/api/ai-accounts/names` | Name imported host accounts once |
| PATCH/DELETE | `/api/ai-accounts/{id}` | Rename an account or move an inactive vault account to the seven-day trash |
| PUT | `/api/ai-accounts/{id}/key` | Replace the API key or set or remove the management key |
| POST | `/api/ai-accounts/{id}/activate`, `/restore`, `/refresh`, `/test` | Switch, restore, read free metadata or explicitly run the paid mini test once per operation within this server run |
| GET | `/api/ai-accounts/{id}/receipts/{op}` | Read a test receipt from the current server run. Never dispatches a provider request. |
| GET | `/api/ai-log` | AI request/response log (newest 200, kept across restarts) |
| GET | `/api/favorites` | `{boot, rev, favorites: [{set, letter, id}]}` |
| PUT | `/api/sets/{id}/favorites` | `{letter, id, on, op?, undo?}`: a word becomes a favorite of its set, or is none any more → `{changed, boot, rev, favorites}` |
| GET | `/api/sounds` | List sounds |
| POST | `/api/sounds/upload` | Upload a sound (staged, normalized, published under a free name; FUNK-73) |
| GET | `/api/images` | List images |
| POST | `/api/images/upload` | Upload a picture (staged, published under a free name; FUNK-73) |
| GET | `/ai/{path}` | Serve ai-generated files |
| GET | `/sounds/{file}` | Serve sound file |
| GET | `/images/{file}` | Serve image file |

---

## Settings Format

```json
{
  "language": "de",
  "keyboard_layout": "de",
  "keyboard_family": "pc",
  "keyboard_numpad": false,
  "keyboard_profile": "acme-bk03",
  "keyboard_device": "ACME BK03",
  "volume": 100,
  "random_sounds_enabled": false,
  "display_mode": "mqtt",
  "pixoo_ip": "192.168.1.189",
  "debounce_seconds": 0.8,
  "mqtt": { "host": "localhost", "port": 1883, "user": "smarthome" },
  "active_set": "v2-komplett",
  "sets": {
    "v2-komplett": {
      "name": "v2.0 Komplett",
      "description": "96 Einträge, 3-5 Wörter pro Buchstabe",
      "letters": {
        "A": { "entries": [
          { "word": "Affe", "sound": "a_affe.mp3", "image": "a_affe.png", "enabled": true },
          { "word": "Apfel", "sound": "a_apfel.mp3", "image": "a_apfel.png", "enabled": true }
        ]}
      }
    }
  }
}
```

The entries above are the legacy shape that the shipped default `settings.json` still has. When the settings load, every entry gets an `id` (FUNK-72) and a `tracks` dict (`_normalize_tracks`: a letter's legacy `sound` becomes `tracks.FX`, a digit's `tracks.DE`, each `{file, enabled, prompt, volume}`); a save writes that shape back. See § Multi-track audio model.

### Key Concepts

- **Sets**: Named collections, switchable from navbar dropdown
- **Entries**: Per-letter, each with own word + image + tracks + enabled flag
- **Cycling**: Same key pressed consecutively cycles through enabled entries
- **Auto-save**: Every change persisted immediately
- **Migration**: Old flat `letters` format auto-migrated to `sets` on load; single `sound` field migrated to `tracks` dict on v3 startup (see below)

---

## Multi-track audio model (v3.0.0)

Each entry carries a `tracks` dict keyed by kind. Kinds are defined in
`TRACK_KINDS = ("FX", "DE", "EN")` in `server.py`:

| Kind | Label     | Generator                           |
|------|-----------|-------------------------------------|
| FX   | Effekt    | ElevenLabs `sound-generation`       |
| DE   | Deutsch   | ElevenLabs `text-to-speech` (DE voice) |
| EN   | Englisch  | ElevenLabs `text-to-speech` (EN voice) |

**Entry shape (letter or number):**

```json
{
  "word": "Ameise",
  "image": "a_ameise.png",
  "enabled": true,
  "tracks": {
    "FX": {"file": "a_ameise.mp3",    "enabled": true, "prompt": "Ant crawling on dry leaves", "volume": 100},
    "DE": {"file": "a_ameise_de.mp3", "enabled": true, "prompt": "Ameise",                     "volume": 100},
    "EN": {"file": "a_ameise_en.mp3", "enabled": true, "prompt": "Ant",                        "volume": 120}
  },
  "_imageDesc": "Friendly cartoon ant"
}
```

**Set-level playback control:**

```json
{
  "name": "v2.0 Komplett",
  "track_order": [
    {"kind": "FX", "enabled": true},
    {"kind": "DE", "enabled": true},
    {"kind": "EN", "enabled": false}
  ],
  "letters": { ... },
  "numbers": { ... }
}
```

`track_order` controls playback order *and* per-kind global enable.

**Playback pipeline** (`play_sound_sequence` in `server.py`):

1. On keypress, `_collect_playable_files(entry)` iterates the active set's `track_order`, picks tracks that are present + enabled at both the set level and the track level, returns a list of `(path, volume_pct)` tuples.
2. A daemon thread runs `paplay` serially per file with a small gap (default 120 ms).
3. Per-track volume multiplies the global volume (`pa_vol = global * track / 100 * 65536`).
4. `stop_all_sounds()` and every new sequence raise the generation (`_play_gen`, FUNK-39); a sequence plays on only while its own is current, so the next keypress ends it mid-sequence.

**Migration (one-shot on startup)** — `_migrate_to_tracks_v2()`:

- Letter entries: legacy `sound` → `tracks.FX.file`; `_soundDesc` → `tracks.FX.prompt`; legacy keys stripped.
- Number entries: legacy `sound` → `tracks.DE.file` (number sounds historically were German TTS phrases).
- Each set gets `track_order` seeded with `[FX✓, DE✓, EN✗]` if missing.
- `settings.tts_voices` seeded with `{de: <default-voice>, en: <default-voice>}`.
- Idempotent: the marker check is "already has `tracks` dict and no `sound` field".

**API routing:**

- `POST /api/generate/track` — unified dispatcher, body `{kind, word, slug_prefix, prompt?}` → returns `{ok, job_id, filename}`. FX routes to SFX worker, DE/EN to TTS worker with the language's voice profile (FUNK-85).
- `GET /api/voice-languages` / `PATCH /api/voice-languages/{code}` `{voice_id?, voice_name?, model?}` — languages, their voices and models (FUNK-85). Voice selections must also include the picker’s `boot_id`, `account_id` and `generation`. A stale selection returns 409.
- `GET /api/voices?source=library|mine&lang=&gender=&age=&search=` — voices and the active account binding for the picker (needs "Voices: Read").
- `POST /api/voices/test` `{lang, voice_id?, voice_name?, model?, boot_id?, account_id?, generation?}` (with voice_id, send all three binding fields from the voice list) → `{url}` — the test words in that voice, cached; `GET /api/voices/test-audio/{name}`.
- `GET /api/voices/meta` — which voice, model and language made each generated file.
- `POST /api/sets/{id}/fill-voices` `{kind, mode: missing|redo}`; `POST /api/fill/continue` `{run_id, job_id}` (`job_id` = `run.sample.job_id`) — first word approved, the run goes on (FUNK-87).
- `POST /api/voice-languages/{code}/approve` `{voice_id, model}`; `GET /api/voices/outdated?set_id=` — redo count.
- `GET /api/releases` · `/api/releases/pending` · `/api/releases/{version}` — the release history (FUNK-88), read-only.
- `GET /api/ai-log` — the newest 200 AI requests, kept across restarts (FUNK-90).
- `GET /api/ai-costs` · `PUT /api/ai-costs/config` — what the AI calls cost; the optional daily limit and ElevenLabs rate (FUNK-52).
- `GET /api/sets/:id/letters/:L` — always returns normalized entries; additionally synthesizes a legacy `sound` alias from the first track with a file for back-compat.
- `PUT /api/sets/:id/letters/:L` — accepts either legacy or new shape; always persists new shape.
- `PUT /api/sets/:id` — accepts `track_order`.

---

## Loudness normalization (v3.1.0, FUNK-1)

Every sound landing in `/data/sounds` now passes through `ffmpeg loudnorm` so FX, TTS and parent recordings match in perceived loudness.

**Pipeline** — `normalize_mp3(in_path, out_path)` in `server.py`:

```
ffmpeg -y -i in.mp3 \
       -af loudnorm=I=-16:LRA=11:TP=-1.5 \
       -ar 44100 -b:a 128k -loglevel error \
       out.mp3
```

Single-pass (not two-pass): accuracy is fine for toy-fidelity, finishes in ~1 s per clip. Falls back to `shutil.copy2` when ffmpeg is absent or normalization is disabled. A timeout or failed encode stops generated audio jobs. Uploads retain the original file.

**Wiring:**

- SFX + TTS workers (`_gen_sound_worker`, `_gen_tts_worker`) store their output with `_store_generated_sound`: the raw file is staged in `/data/.staging`, normalized there (`_normalize_staged`), published to `/data/sounds`, and the raw file is linked into `/data/ai-generated/sounds` (best effort; FUNK-73).
- Upload endpoint (`POST /api/sounds/upload`): staged and normalized the same way, then published under a free name. A recording (m4a, aac, webm, opus) is first turned into an mp3 by `_convert_to_mp3` (FUNK-149) and published with `.mp3`. ffmpeg reads it with the demuxer of its ending (`FFMPEG_DEMUXER`, never one guessed from the content), stops at the first broken frame (`-xerror`) and at most about 2 minutes are written (`-t`, `-fs`); a longer one is refused (413), one without sound too (415), and two conversions run at a time (`_convert_slots`, else 503).
- ffmpeg runs through `_run_ffmpeg`, which keeps only the first 4 KB of its error output; `normalize_mp3` also reads with the demuxer of the file's ending.
- `gen_jobs[job_id].normalized` boolean reflects whether the normalization actually ran (vs. fallback copy).

**Settings:**

- `settings.audio_normalize` — bool, default `true` on first run.
- `settings.audio_normalize_lufs` — float, default `-16`. UI slider range `-30 … -10` step `0.5`.

**Batch endpoint** — `POST /api/sounds/normalize-all`:

- Iterates `/data/sounds/*.mp3` in a daemon thread.
- First time a file is processed, the raw clip is backed up to `ai-generated/sounds/<name>_original.mp3` (copied in `/data/.staging`, checked byte for byte, hard-linked into place) and a `<name>_normalized.marker` file is written. Subsequent runs skip files with a marker (idempotent). A sound without a complete backup, or one that changed meanwhile, stays as it is (FUNK-145).
- Streams `normalize_progress` SSE events (`{file, index, total, status: start|done|skipped|error, error?}`) and a final `{status: complete, total, done, skipped, failed, errors}` (`errors`: the first three reasons, German).
- The **„Alle vorhandenen Töne angleichen“** button in Einstellungen › Ton triggers this; the page shows live progress from the SSE stream and names the first reason in its end message.

---

## Pixoo integration — volume VU-meter overlay (v3.0.0, FUNK-2)

`display.publish_volume(volume)` now publishes an enriched payload:

```json
{
  "letter": "80%",
  "word": "lautstaerke",
  "color": "#FFCC00",
  "bar": true,
  "percent": 80,
  "bars_total": 10,
  "bars_filled": 8,
  "timestamp": 1741180000
}
```

Rendering lives in **`scene/funkeykid.js`** (see § Pixoo scene):

- `bar:true` payloads touch only the overlay state (`_volumeBar`, `_volumeBarAt`) so the letter-render path isn't polluted with "80 %" text once the overlay expires.
- Overlay TTL **1.5 s**; a real letter/image payload cancels it instantly.
- Renders a **vertical tapered VU-meter**: 10 segments, narrow-green at the bottom → wide-red at the top, with simple 3-row 3D shading (lighter top row, darker bottom row), neutral-gray "VOLUME" label above, `NN%` in neutral gray below.
- Takes priority over the idle branch so volume changes show even on an otherwise-idle canvas.
- Never over the not-exclusive warning (FUNK-103): while keys also reach the computer, the start screen's warning shows whatever the volume does. Offline and searching give way to the overlay for its 1.5 s.
