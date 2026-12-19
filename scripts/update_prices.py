#!/usr/bin/env python3
"""Daily Cardmarket price snapshot for Holo Binder.

Reads collection.json (pushed by the app), downloads Cardmarket's public
Pokémon price guide, and appends one row per tracked card to history.json.
Row format matches the app: [date, trend, avg, low, avg7, avg30, reverse_trend].

It also tracks the booster box of every set in the collection. The set's Cardmarket expansion is
found from the Cardmarket IDs of its cards, the boxes are looked up in Cardmarket's product list,
and their prices go into the same history under history["boxes"] (set -> box names and IDs).

To show what's left to complete a set, it also keeps history["setcards"] (set -> {card number ->
Cardmarket ID}, looked up once from TCGdex) and history["setprices"] (set -> {card number -> today's
price}) for every card in the sets you collect, including the ones you don't own yet.
"""
import concurrent.futures
import datetime
import json
import pathlib
import re
import sys
import urllib.parse
import urllib.request

GUIDE_URL = "https://downloads.s3.cardmarket.com/productCatalog/priceGuide/price_guide_6.json"
ROOT = pathlib.Path(__file__).resolve().parent.parent
COLLECTION = ROOT / "collection.json"
HISTORY = ROOT / "history.json"
KEEP_DAYS = 730
CATALOG = "https://downloads.s3.cardmarket.com/productCatalog/productList/products_%s_6.json"
BOX_CATEGORY = 53  # "Pokémon Display"
BOX_NAME = re.compile(r"Booster Box( \(\d+ Boosters?\))?$")
RECHECK_DAYS = 7
OTHER_LANGUAGE = re.compile(r"Chinese|S-Ch|T-Ch|Korean|Thai|Indonesian")  # boxes in a language the app does not track


def pick(guide, field):
    """Same rule as the app: use the normal price, fall back to the holo price."""
    value = guide.get(field)
    return value if value is not None else guide.get(field + "-holo")


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def fetch_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "holo-binder-price-bot"})
    with urllib.request.urlopen(req, timeout=180) as resp:
        return json.load(resp)


FOREIGN = re.compile(r"Chinese|S-Ch|T-Ch|Korean|Thai|Indonesian")
JAPANESE = re.compile(r"\bJP\b|Japanese")
_REMAP = None


def pid_remap():
    """{wrong Cardmarket id (as text): right id (int)} for Japanese cards that TCGdex links to a foreign-language expansion.

    Example: TCGdex's M6a (30th Celebration) cards point at the Simplified Chinese expansion, whose cards are
    priced differently from the Japanese ones. A foreign expansion is swapped for the Japanese sibling only when
    the sibling has "JP" sealed products and the same cards, in the same order, so a wrong guess is not possible.
    Fetched once per run; returns {} if Cardmarket's catalogs can't be read."""
    global _REMAP
    if _REMAP is not None:
        return _REMAP
    _REMAP = {}
    try:
        sealed = fetch_json(CATALOG % "nonsingles")["products"]
        singles = fetch_json(CATALOG % "singles")["products"]
    except Exception as e:
        print(f"Couldn't read the Cardmarket catalogs for the language check: {e}")
        return _REMAP
    tags = {}
    for p in sealed:
        t = tags.setdefault(p["idExpansion"], set())
        if FOREIGN.search(p["name"]):
            t.add("foreign")
        elif JAPANESE.search(p["name"]):
            t.add("jp")
    cards = {}
    for p in singles:
        cards.setdefault(p["idExpansion"], []).append(p)
    for v in cards.values():
        v.sort(key=lambda c: c["idProduct"])
    by_names = {}
    for e, v in cards.items():
        t = tags.get(e, set())
        if "jp" in t and "foreign" not in t:
            by_names.setdefault(tuple(c["name"] for c in v), []).append(e)
    for e, t in tags.items():
        if "foreign" not in t or "jp" in t or e not in cards:
            continue
        sibs = by_names.get(tuple(c["name"] for c in cards[e]), [])
        if len(sibs) == 1:
            _REMAP.update({str(b["idProduct"]): g["idProduct"] for b, g in zip(cards[e], cards[sibs[0]])})
            print(f"Language fix: expansion {e} (foreign) -> {sibs[0]} (Japanese), {len(cards[e])} cards")
    return _REMAP


def fix_pid(lang, pid):
    return pid_remap().get(str(pid), pid) if lang == "ja" and pid else pid


def set_keys(collection):
    """{"ja:M6": [cardmarket ids of its cards], ...} for every set that has a card in the collection."""
    sets = {}
    for key, card in collection.get("cards", {}).items():
        set_id = card.get("setId")
        if set_id and card.get("cm"):
            lang = key.split(":")[0]
            sets.setdefault(lang + ":" + set_id, []).append(fix_pid(lang, card["cm"]))
    return sets


def find_boxes(sets, boxes, date):
    """Fill in boxes[set_key] for sets we haven't looked up yet (or looked up a week ago without luck)."""
    todo = {}
    for key, ids in sets.items():
        old = boxes.get(key)
        stale = old and not old.get("products") and (
            old.get("cards") != len(ids) or _days_between(old.get("checked", date), date) >= RECHECK_DAYS)
        if not old or stale:
            todo[key] = ids
    if not todo:
        return
    singles = {p["idProduct"]: p["idExpansion"] for p in fetch_json(CATALOG % "singles")["products"]}
    sealed = fetch_json(CATALOG % "nonsingles")["products"]
    for key, ids in todo.items():
        counts = {}
        for pid in ids:
            exp = singles.get(pid)
            if exp:
                counts[exp] = counts.get(exp, 0) + 1
        expansion = max(counts, key=counts.get) if counts else None
        # Prices are per language because each language's cards belong to their own Cardmarket expansion
        # (e.g. "Black Bolt JP Booster Box"). A stray card (such as a promo) must not decide the expansion.
        if expansion and counts[expansion] < len(ids) / 2:
            print(f"{key}: no clear Cardmarket expansion ({counts}), skipped")
            expansion = None
        products = {
            str(p["idProduct"]): p["name"]
            for p in sealed
            if expansion and p["idExpansion"] == expansion and p["idCategory"] == BOX_CATEGORY
            and BOX_NAME.search(p["name"]) and "Jumbo" not in p["name"] and not OTHER_LANGUAGE.search(p["name"])
        }
        boxes[key] = {"expansion": expansion, "products": products, "checked": date, "cards": len(ids)}
        print(f"{key}: expansion {expansion}, boxes: {', '.join(products.values()) or 'none found'}")


TCGDEX = "https://api.tcgdex.net/v2/%s/%s"


def find_set_cards(sets, setcards, date):
    """Fill in setcards[set_key] = {localId: Cardmarket id} for sets we haven't looked up yet (retried weekly if empty)."""
    todo = [k for k in sets if k not in setcards or (not setcards[k].get("cards") and _days_between(setcards[k].get("checked", date), date) >= RECHECK_DAYS)]

    def card_id(lang, card):
        try:
            cm = (fetch_json(TCGDEX % (lang, "cards/" + urllib.parse.quote(card["id"]))).get("pricing") or {}).get("cardmarket") or {}
            return card["localId"], fix_pid(lang, cm.get("idProduct"))
        except Exception:
            return card["localId"], None

    for key in todo:
        lang, set_id = key.split(":", 1)
        try:
            cards = fetch_json(TCGDEX % (lang, "sets/" + urllib.parse.quote(set_id))).get("cards", [])
            with concurrent.futures.ThreadPoolExecutor(8) as pool:
                found = dict(pool.map(lambda c: card_id(lang, c), cards))
        except Exception as e:
            print(f"{key}: couldn't list cards ({e}), will retry")
            continue
        setcards[key] = {"cards": {n: pid for n, pid in found.items() if pid}, "total": len(cards), "checked": date}
        print(f"{key}: {len(setcards[key]['cards'])} of {len(cards)} cards have a Cardmarket price page")


def _days_between(a, b):
    return (datetime.date.fromisoformat(b) - datetime.date.fromisoformat(a)).days


def main(guide_source=GUIDE_URL):
    collection = load_json(COLLECTION, None)
    if not collection:
        print("No collection.json yet. Connect the app to this repo first.")
        return 0

    ids = {str(fix_pid(k.split(":")[0], c["cm"])) for k, c in collection.get("cards", {}).items() if c.get("cm")}
    if not ids:
        print("No tracked cards with a Cardmarket ID yet.")
        return 0
    sets = set_keys(collection)

    if guide_source.startswith("http"):
        req = urllib.request.Request(guide_source, headers={"User-Agent": "holo-binder-price-bot"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            guide = json.load(resp)
    else:
        guide = json.loads(pathlib.Path(guide_source).read_text(encoding="utf-8"))

    date = guide.get("createdAt", "")[:10]
    by_id = {str(g["idProduct"]): g for g in guide.get("priceGuides", [])}

    history = load_json(HISTORY, {"products": {}})
    products = history.setdefault("products", {})
    boxes = history.setdefault("boxes", {})
    try:
        find_boxes(sets, boxes, date)
    except Exception as e:  # box tracking must never stop the card prices
        print(f"Couldn't look up booster boxes: {e}")
    for key in list(boxes):
        if key not in sets:
            del boxes[key]
    setcards = history.setdefault("setcards", {})
    try:
        find_set_cards(sets, setcards, date)
    except Exception as e:  # never stop the card prices
        print(f"Couldn't look up set cards: {e}")
    for key in list(setcards):
        if key not in sets:
            del setcards[key]
    box_ids = {pid for entry in boxes.values() for pid in entry.get("products", {})}
    ids |= box_ids
    written = missing = 0
    for pid in sorted(ids):
        g = by_id.get(pid)
        if not g:
            missing += 1
            continue
        trend, avg, low = pick(g, "trend"), pick(g, "avg"), pick(g, "low")
        main_price = next((v for v in (trend, avg, low) if v is not None), None)
        if main_price is None:
            missing += 1
            continue
        rev = None
        if pid not in box_ids and (g.get("trend") is not None or g.get("avg") is not None or g.get("low") is not None):
            # With a normal price present, the "-holo" fields are the reverse holo price.
            rev = next((g.get(f + "-holo") for f in ("trend", "avg", "low") if g.get(f + "-holo")), None)
        row = [date, main_price, avg, low, pick(g, "avg7"), pick(g, "avg30"), rev]
        rows = products.setdefault(pid, [])
        if rows and rows[-1][0] == date:
            rows[-1] = row
        else:
            rows.append(row)
        del rows[:-KEEP_DAYS]
        written += 1

    setprices = history["setprices"] = {}
    for key, entry in setcards.items():
        prices = {}
        for number, pid in entry.get("cards", {}).items():
            g = by_id.get(str(pid))
            price = next((v for v in (pick(g, "trend"), pick(g, "avg"), pick(g, "low")) if v is not None), None) if g else None
            if price is not None:
                prices[number] = price
        setprices[key] = prices

    # Prices for cards TCGdex links to the wrong language, so the app can swap them in (see pid_remap)
    history["fix"] = {}
    for wrong, right in pid_remap().items():
        g = by_id.get(str(right))
        if g and (g.get("trend") is not None or g.get("avg") is not None or g.get("low") is not None):
            rev = next((g.get(f + "-holo") for f in ("trend", "avg", "low") if g.get(f + "-holo")), None)
            history["fix"][wrong] = [right, g.get("trend"), g.get("avg"), g.get("low"), g.get("avg1"), g.get("avg7"), g.get("avg30"), rev]
    history["updated"] = date
    history["source"] = "Cardmarket price guide"
    HISTORY.write_text(json.dumps(history, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    print(f"{date}: saved {written} cards, {missing} without a Cardmarket price.")
    try:  # the Discover tab's data; never stops the card prices
        import build_discover
        build_discover.main(guide_source)
    except Exception as e:
        print(f"Couldn't update the Discover data: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
