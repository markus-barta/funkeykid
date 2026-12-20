"""Public account projections. Inputs are typed measurements, never provider responses."""
import math
from decimal import Decimal

# OpenRouter's image balance check, observed 19 December 2026.
IMAGE_MIN = 1
ACTIONS = {"openrouter": ("image", "suggest", "translate"), "elevenlabs": ("tts", "sfx")}
# Estimates for the default models and typical prompts, a six-letter word
# and a three-second sound (20 credits/s).
PRICES = {"image": .134, "suggest": .002, "translate": .00004, "tts": 6, "sfx": 60}


def unit_costs(days, log, flash=False):
    items = {}
    for provider, kinds in ACTIONS.items():
        for kind in kinds:
            values = []
            for day in days:
                row = day.get(provider, {}).get(kind, {})
                field = "usd" if provider == "openrouter" else "units"
                count = row.get("units_n" if kind == "sfx" else "n", 0)
                if count and field in row:
                    values.append((row[field], count))
            basis = "ledger"
            if not values and provider == "openrouter":
                basis = "log"
                values = [(e["cost_usd"], 1) for e in log
                          if e.get("action") == kind and e.get("cost_usd") is not None]
            sample = sum(n for _, n in values)
            unit = sum(v for v, _ in values) / sample if sample else 0
            if not unit or not math.isfinite(unit):
                basis, sample = "list", 0
                unit = 3 if kind == "tts" and flash else PRICES[kind]
            items[kind] = dict(kind=kind, unit=unit, sample=sample, basis=basis)
    return items


def _min(*values):
    return min((v for v in values if v is not None), default=None)


def _count(amount, unit):
    if amount is None:
        return None
    # Avoid losing the last item at a decimal boundary (e.g. 0.3 / 0.1).
    return max(0, math.floor(Decimal(str(amount)) / Decimal(str(unit))))


def _images(balance, cap, unit):
    count = None
    if balance is not None:
        count = 0 if balance < IMAGE_MIN else 1 + _count(Decimal(str(balance)) - IMAGE_MIN, unit)
    return _min(count, _count(cap, unit))


def _action(n, issue, unknown, low):
    if issue:
        return dict(ok=False, why=issue[0], text=issue[1], reach=0, upper=False, few=False)
    if unknown:
        return dict(ok=None, why="unknown", text=unknown, reach=n, upper=n is not None, few=False)
    return dict(ok=True, why="ready", text="Das ist möglich.", reach=n, upper=False, few=n <= low)


def account(row, units, voices):
    a = dict(row)
    data = a.pop("details")
    router = a["provider"] == "openrouter"
    a["identity"] = dict(data.get("identity", {}), management_key=a.pop("management_key"))
    a["balance"] = data.get("balance", {})
    a["limit"] = data.get("limit", {"state": "unknown"})
    a["quota"] = data.get("quota", {})
    issue = unknown = None
    if not a["available"]:
        issue = ("locked", "Dieser Schlüssel ist gerade nicht verfügbar.")
    elif data.get("denied") == 401:
        issue = ("key_rejected", "Der Anbieter hat den Schlüssel abgelehnt. Bitte prüfe ihn.")
    elif data.get("denied") == 402:
        issue = ("payment", "OpenRouter hat die Zahlung abgelehnt. Bitte prüfe das Guthaben." if router
                 else "ElevenLabs hat die Zahlung abgelehnt. Bitte prüfe den Tarif.")
    elif data.get("error"):
        if data.get("code") in (401, 402, 403):
            issue = ("rejected", data["error"])
        else:
            unknown = data["error"]
    elif not data:
        unknown = "Bitte rufe den aktuellen Stand ab."
    ready = {}
    if router:
        balance = a["balance"].get("usd")
        limit = a["limit"]
        cap = _min(limit.get("remaining"), limit.get("budget"))
        spend = a["spendable_usd"] = _min(balance, cap)
        if not issue and not unknown:
            if balance == 0:
                issue = ("no_balance", "Auf diesem Konto ist kein Guthaben. Bitte lade es bei OpenRouter auf.")
            elif cap == 0:
                issue = ("limit", "Das Limit dieses Schlüssels ist aufgebraucht.")
            elif balance is None:
                unknown = "Guthaben unbekannt. OpenRouter gibt es für diesen Schlüssel nicht an."
            elif limit["state"] != "unlimited" and limit.get("remaining") is None:
                unknown = "Wie viel der Schlüssel noch ausgeben darf, ist unbekannt."
        for kind in ACTIONS["openrouter"]:
            unit = units[kind]
            n = _images(balance, cap, unit) if kind == "image" else _count(spend, unit)
            problem = issue
            if problem and problem[0] == "no_balance":
                problem = ("no_balance", "Das Guthaben ist leer." + (" Bilder brauchen mindestens 1 USD." if kind == "image" else ""))
            if not problem and kind == "image" and balance is not None and balance < IMAGE_MIN:
                problem = ("minimum", "Für Bilder verlangt OpenRouter mindestens 1 USD Kontoguthaben.")
            if not problem and n == 0:
                problem = ("limit", "Das verfügbare Guthaben oder das Limit reicht dafür nicht mehr.")
            ready[kind] = _action(n, problem, unknown, 10 if kind == "image" else 0)
        words = _images(balance, cap, units["word_usd"])
        low = ready["image"]["few"]
    else:
        left = a["quota"].get("remaining")
        if not issue and left == 0:
            issue = ("empty", "Das Kontingent bei ElevenLabs ist aufgebraucht.")
        for kind in ACTIONS["elevenlabs"]:
            n = _count(left, units[kind])
            problem = issue
            if not problem and kind in data.get("failures", {}):
                problem = ("permission", data["failures"][kind])
            if not problem and n == 0:
                problem = ("empty", "Dafür reichen die übrigen Credits voraussichtlich nicht.")
            ready[kind] = _action(n, problem, unknown, 20)
        words = _count(left, units["word_credits"])
        low = left is not None and left < a["quota"]["limit"] * .05
    blocked = next((x for x in ready.values() if x["ok"] is False), None)
    if blocked:
        state, text, tone = blocked["why"], issue[1] if issue else blocked["text"], "err"
        if router or not ready["sfx"]["ok"] or voices:
            words = 0
    elif unknown:
        state, text, tone = "unknown", unknown, "idle"
    elif low:
        state, text, tone = "low", "Das Guthaben wird knapp." if router else "Die Credits werden knapp.", "warn"
    else:
        state, text, tone = "ok", "Das Konto ist bereit.", "ok"
    a.update(health=dict(state=state, tone=tone, text=text, checked_at=data.get("at")),
             ready=ready, words=words, upper=bool(unknown))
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
            trash.append({k: row[k] for k in ("id", "name", "provider", "expires")})
            continue
        a = account(row, units, voices)
        providers[p]["accounts"].append(a)
        if a["id"] == active[p]:
            selected[p] = a
            ready.update(a["ready"])
    for p, kinds in ACTIONS.items():
        for kind in kinds:
            ready.setdefault(kind, _action(0, ("missing", "Für diesen Dienst ist kein Konto aktiv."), None, 0))
            items[kind].update(n=ready[kind]["reach"], upper=ready[kind]["upper"], few=ready[kind]["few"])
    counts = {p: selected.get(p, {}).get("words", 0) for p in providers}
    n = _min(*counts.values())
    upper = any(a["upper"] for a in selected.values()) or None in counts.values()
    bundle = dict(n=n, upper=upper, usd=units["word_usd"], credits=units["word_credits"], voices=voices,
                  limiting=next((p for p, count in counts.items() if count == n), None) if n is not None else None)
    return dict(rev=store.rev, vault=dict(state="locked" if store.locked else "ok", can_store=not store.locked),
                import_pending=any(a["pending"] for group in providers.values() for a in group["accounts"]),
                providers=providers, ready=ready, reach=dict(items=list(items.values()), bundle=bundle),
                audit=store.switches(), trash=trash)
