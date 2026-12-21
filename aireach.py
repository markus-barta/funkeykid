"""Public account projections. Inputs are typed measurements, never provider responses."""
import math
from fractions import Fraction

# OpenRouter's image balance check, observed 19 December 2026.
IMAGE_MIN = 1
ACTIONS = {"openrouter": ("image", "suggest", "translate"), "elevenlabs": ("tts", "sfx")}
# Estimates for the default models and typical prompts, a six-letter word
# and a four-second sound (20 credits/s).
PRICES = {"image": .134, "suggest": .002, "translate": .00004, "tts": 6, "sfx": 80}


def unit_costs(days, flash=False):
    """Legacy totals mix estimates and unpriced calls. Only matched sums and counts are samples."""
    items = {}
    for provider, kinds in ACTIONS.items():
        for kind in kinds:
            sample = 0
            total = Fraction(0)
            for day in days:
                row = day.get(provider, {}).get(kind, {})
                count = row.get("measured_n", 0)
                if 0 < count <= row.get("n", 0) and "measured" in row:
                    sample += count
                    total += Fraction(str(row["measured"]))
            unit = total / sample if sample >= 3 else 0
            basis = "ledger"
            if not unit or not math.isfinite(unit):
                basis = "list"
                unit = Fraction(str(3 if kind == "tts" and flash else PRICES[kind]))
            items[kind] = dict(kind=kind, unit=unit, sample=sample, basis=basis)
    return items


def _min(*values):
    return min((v for v in values if v is not None), default=None)


def _count(amount, unit):
    if amount is None:
        return None
    # Avoid losing the last item at a decimal boundary (e.g. 0.3 / 0.1).
    return max(0, Fraction(str(amount)) // unit)


def _images(balance, cap, unit):
    count = None
    if balance is not None:
        count = 0 if balance < IMAGE_MIN else 1 + _count(Fraction(str(balance)) - IMAGE_MIN, unit)
    return _min(count, _count(cap, unit))


def _action(n, issue, unknown, low, *, upper=False, stale=False, error=None):
    if issue:
        ok, (why, text), n = False, issue, 0
    elif unknown or not n:
        ok, why, text = None, "unknown", unknown or "Die tatsächlichen Kosten können abweichen."
    else:
        ok, why, text = True, "ready", "Das ist möglich."
    return dict(ok=ok, why=why, text=text, reach=n, upper=upper, stale=stale,
                few=ok is True and n <= low, last_error=error)


def error_text(kind, action, host=False):
    if kind == "key_invalid":
        return ("Der Anbieter hat den Schlüssel abgelehnt. " +
                ("Bitte prüfe ihn am Host." if host else "Bitte ersetze ihn unter KI & Dienste."))
    if kind == "network":
        return "Die Verbindung zum Anbieter ist fehlgeschlagen."
    if kind == "invalid_response":
        return "Die Antwort des Anbieters war unbrauchbar."
    if kind == "quota":
        return "Das Kontingent ist aufgebraucht."
    if kind == "voice":
        return "Diese Stimme ist für das Konto nicht verfügbar. Bitte wähle eine andere Stimme."
    if kind == "permission":
        if action in ACTIONS["openrouter"]:
            return "OpenRouter hat die Anfrage abgelehnt. Prüfe die Berechtigungen und ob das Budget aufgebraucht ist."
        return "Dem Schlüssel fehlt die Berechtigung dafür."
    if kind == "payment" and action == "image":
        return "OpenRouter hat die Zahlung abgelehnt. Für Bilder braucht das Konto mindestens 1 USD Guthaben."
    if kind == "payment":
        return "Der Anbieter hat die Zahlung abgelehnt. Bitte prüfe Guthaben und Tarif."
    return "Der Anbieter konnte die Anfrage nicht ausführen."


def quota_exhausted(quota):
    return quota.get("remaining") == 0 and not quota.get("overage")


def account(row, units):
    a = dict(row)
    data = a.pop("details")
    errors = a.pop("last_errors")
    measured = a.pop("measured_usd")
    router = a["provider"] == "openrouter"
    a["identity"] = dict(data.get("identity", {}), management_key=a.pop("management_key"))
    a["usage"] = data.get("usage", {})
    a["balance"] = data.get("balance", {})
    a["limit"] = data.get("limit", {"state": "unknown"})
    a["quota"] = data.get("quota", {})
    issue = None
    stale = a["stale"]
    unknown = a["check_error"]
    if not a["available"]:
        unknown = "Dieser Schlüssel ist gerade nicht verfügbar."
    elif stale:
        unknown = unknown or "Der Stand ist veraltet. Das Guthaben wird geprüft."
    elif not data:
        unknown = unknown or "Bitte rufe den aktuellen Stand ab."
    if a["invalid"]:
        issue = ("key_rejected", error_text("key_invalid", None, a["source"] == "env"))

    if router:
        balance = a["balance"].get("usd")
        limit = a["limit"]
        cap = _min(limit.get("remaining"), limit.get("budget"), limit.get("usd"))
        upper = balance is None or (limit["state"] != "unlimited" and limit.get("remaining") is None)
        left = _min(balance, cap)
        a["spendable_usd"] = left if balance is not None else None
        a["ceiling_usd"] = cap
        if not issue and not stale and measured == 0:
            issue = ("no_balance", "Auf diesem Konto ist kein Guthaben. Bitte lade es bei OpenRouter auf.")
        if balance is None:
            unknown = unknown or "Guthaben unbekannt. Bitte rufe den Stand ab."
        elif upper:
            unknown = unknown or "Wie viel der Schlüssel noch ausgeben darf, ist unbekannt."
        elif cap == 0:
            unknown = unknown or "Das Limit dieses Schlüssels scheint aufgebraucht zu sein."
        words = _images(balance, cap, units["word_usd"])
    else:
        left = a["quota"].get("remaining")
        upper = left is None
        if left == 0 and a["quota"].get("overage"):
            unknown = unknown or "Das Monatskontingent ist verbraucht. Weitere Anfragen können zusätzlich kosten."
        if not issue and not stale and quota_exhausted(a["quota"]):
            issue = ("empty", "Das Kontingent bei ElevenLabs ist aufgebraucht.")
        words = _count(left, units["word_credits"])

    ready = {}
    for kind in ACTIONS[a["provider"]]:
        problem = issue
        if kind == "image":
            n = _images(balance, cap, units[kind])
            if not problem and not stale and measured is not None and measured < IMAGE_MIN:
                problem = ("minimum", "Für Bilder verlangt OpenRouter mindestens 1 USD Kontoguthaben.")
        else:
            n = _count(left, units[kind])
        error = errors.get(kind)
        if error:
            error = dict(error, text=error_text(error["kind"], kind, a["source"] == "env"))
        ready[kind] = _action(n, problem, unknown, 10 if kind == "image" else 0 if router else 20,
                              upper=upper, stale=stale, error=error)
    low = ready["image"]["few"] if router else left is not None and left < a["quota"]["limit"] * .05
    blocked = next((x for x in ready.values() if x["ok"] is False), None)
    if blocked:
        state, text, tone = blocked["why"], blocked["text"], "err"
        words = 0
    elif unknown or any(d["ok"] is None for d in ready.values()):
        note = unknown or next(d["text"] for d in ready.values() if d["ok"] is None)
        state, text, tone = "unknown", note, "idle"
    elif low:
        state, text, tone = "low", "Das Guthaben wird knapp." if router else "Die Credits werden knapp.", "warn"
    else:
        state, text, tone = "ok", "Das Konto ist bereit.", "ok"
    a.update(health=dict(state=state, tone=tone, text=text, checked_at=a["measured_at"]),
             ready=ready, words=words, upper=upper)
    return a


def snapshot(store, items, voices):
    units = {k: item["unit"] for k, item in items.items()}
    units["word_usd"] = units["image"] + units["suggest"] + 2 * units["translate"]
    units["word_credits"] = units["sfx"] + voices * units["tts"]
    active = store.bind()
    providers = {p: dict(active=ident, accounts=[]) for p, ident in active.items()}
    ready, trash, selected = {}, [], {}
    for row in store.rows():
        p = row["provider"]
        if row["expires"]:
            trash.append({k: row[k] for k in ("id", "name", "provider", "expires", "generation")})
            continue
        a = account(row, units)
        providers[p]["accounts"].append(a)
        if a["id"] == active[p]:
            selected[p] = a
            ready.update(a["ready"])
    for p, kinds in ACTIONS.items():
        for kind in kinds:
            ready.setdefault(kind, _action(None, None, "Für diesen Dienst ist kein Konto aktiv.", 0))
            items[kind].update(n=ready[kind]["reach"], stale=ready[kind].get("stale", False), upper=ready[kind]["upper"], few=ready[kind]["few"])
    counts = {p: selected.get(p, {}).get("words", 0) for p in providers}
    n = _min(*counts.values())
    upper = any(a["upper"] for a in selected.values()) or None in counts.values()
    bundle = dict(n=n, upper=upper, stale=any(a["stale"] for a in selected.values()), usd=float(units["word_usd"]), credits=float(units["word_credits"]), voices=voices,
                  limiting=next((p for p, count in counts.items() if count == n), None) if n is not None else None)
    for item in items.values():
        item["unit"] = float(item["unit"])
    return dict(rev=store.rev, doc_rev=store.doc_rev, boot_id=store.boot_id, vault=dict(state="locked" if store.locked else "ok", can_store=not store.locked),
                import_pending=any(a["pending"] for group in providers.values() for a in group["accounts"]),
                providers=providers, ready=ready, reach=dict(items=list(items.values()), bundle=bundle),
                audit=store.switches(), trash=trash)
