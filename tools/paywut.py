#!/usr/bin/env python3
"""PayWut (paywut.com) store scanner with memory.

  python3 tools/paywut.py new    # only products listed since the last check (a few minutes)
  python3 tools/paywut.py full   # every in-stock product, real stock + UPC (about an hour)

Memory lives in paywut/known.csv (one row per product ever seen). Commit and push it
after every run, or the next chat will not know what was already seen.
Spreadsheets go to paywut/out/ (not committed): products with 200+ units, ready for
Tidy Sheets (UPC, Title, Unit Price = our cost, Units Available).
"""
import csv, json, os, random, re, subprocess, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

STORE = "https://paywut.com"
SECTION = "template--20167338754285__main"   # light product page (~80KB) with stock + UPC
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KNOWN = os.path.join(ROOT, "paywut", "known.csv")
OUT = os.path.join(ROOT, "paywut", "out")
MIN_UNITS = 200
FIELDS = ["handle", "title", "first_seen", "published_at", "price", "stock", "pack", "units",
          "upc", "pack_note", "checked_at", "og_stock", "og_units"]
# og_stock / og_units = the original full scan of Nov 26, 2026 (blank = listed after that; 0 = sold out then)
TODAY = datetime.now(timezone.utc).strftime("%Y-%m-%d")


# PayWut blocks (403) after a few hundred quick page loads and unblocks a few minutes later.
# On a block, every thread pauses together (cooldown), then pages are loaded a bit slower.
PACE = {"delay": 1.0, "blocked_until": 0.0, "cooldown": 240}
LOCK = threading.Lock()


def get(url, tries=8):
    """Fetch with curl (goes through the session proxy). Pauses on 403/429, retries 5xx."""
    for t in range(tries):
        wait = PACE["blocked_until"] - time.time()
        if wait > 0:
            time.sleep(wait)
        r = subprocess.run(["curl", "-s", "-A", "Mozilla/5.0", "-w", "\n%{http_code}", url],
                           capture_output=True, text=True, errors="ignore")
        body, _, code = r.stdout.rpartition("\n")
        if code == "200":
            return body
        if code == "404":
            return None
        if code in ("403", "429"):
            with LOCK:
                if PACE["blocked_until"] < time.time():      # first thread to see this block
                    PACE["blocked_until"] = time.time() + PACE["cooldown"]
                    PACE["delay"] = min(PACE["delay"] * 1.3, 4.0)
                    PACE["cooldown"] = min(PACE["cooldown"] + 60, 600)
                    print(f"  PayWut blocked us ({code}); pausing {PACE['blocked_until'] - time.time():.0f}s, "
                          f"then {PACE['delay']:.1f}s between pages", file=sys.stderr)
        else:
            print(f"  {code} on {url[:120]} - retrying", file=sys.stderr)
            time.sleep(5 * (t + 1))
    return None


def all_products():
    ps, page = [], 1
    while True:
        body = get(f"{STORE}/products.json?limit=250&page={page}")
        if body is None:
            sys.exit(f"Could not download products.json page {page}; stopping so memory is not damaged.")
        batch = json.loads(body)["products"]
        if not batch:
            return ps
        ps += batch
        print(f"list page {page}: {len(ps)} products", file=sys.stderr)
        page += 1
        time.sleep(1)


# ---- multi-pack rule: multiply only separate retail items (6-pack x 50 = 300 units);
# a single package with a count inside (TENA 14 pack) is 1; counts over 24 are bulk = 1.
PACKW = r'(?:PACK|PK|PCS|PC|PIECES?|PAIRS?|BOTTLES|CANS|ROLLS|BOXES|BAGS|TUBES|JARS|SETS)'
CONTAINER = r'(?:bottles?|cans?|jars?|tubes?|boxes|bags|rolls|pieces|pcs|covers|baskets|faucets|screens|cards|pads|packs|packages|units|sets|filters|bulbs|valves|kits|containers|mugs|cups|frames|books|blades|tires)'
ONEPACK = r'\b(underwear|briefs?|diapers?|pull-?ups|incontinence|liners?|panty|wipes?|tablets?|capsules?|softgels?|caplets?|gummies|lozenges|tissues?|napkins?|paper towels?|trash bags?|garbage bags?|zipper bags?|sandwich bags?|plates|disposable cups|labels|stickers|envelopes|tea bags|k-?cups?|pods|socks|refills?)\b'


def classify(title, desc):
    t, dl = title.upper(), desc.lower()
    m = (re.search(r'\(\s*(\d+)\s*-?\s*' + PACKW + r'\b', t) or re.search(r'\bSET OF (\d+)\b', t)
         or re.search(r'\b(\d+)\s*-?\s*(?:PACK|PK)\b', t) or re.search(r'\((\d+)\s+BOTTLES\)', t))
    if not m:
        q = re.search(r'quantity:\s*(\d+)\s*' + CONTAINER + r'\b', dl)
        if q and 1 < int(q.group(1)) <= 24:
            return int(q.group(1)), "separate items (description: " + q.group(0) + ")"
        return 1, "single"
    n = int(m.group(1))
    if n < 2:
        return 1, "single"
    if n > 24:
        return 1, f"bulk count of {n} in one package"
    each = re.search(r'\b(\d+)\s*(?:PACK|PK)\s*(?:,|OF)\s*\d+', t) and re.search(r'\bEACH\b|\bOF \d+', t)
    q = (re.search(r'quantity:\s*' + str(n) + r'\s*' + CONTAINER + r'\b', dl)
         or re.search(r'size:\s*' + str(n) + r'\s*' + CONTAINER + r'\b', dl))
    per = re.search(r'\beach\b|\bper (?:bottle|can|jar|tube|roll|bag|box|pack)\b|\(each\)', dl + " " + t.lower())
    unit_size = (re.search(r'size:\s*[\d.]+\s*(?:fl\.?\s*oz|oz|ml|l|g|lbs?|gal|gallons?|liters?|quarts?|qts?)\b', dl)
                 or re.search(r'\b[\d.]+\s*(?:u\.?\s?s\.?\s*)?(?:fl\.?\s*oz|oz|ml|lbs?|gal\.?|gallons?|quarts?|qts?|liters?)\b', t.lower()))
    if each or q or per:
        return n, f"separate items ({n} in the pack)"
    if re.search(ONEPACK, t.lower()) or ("PAIR" in m.group(0) and "EACH" not in t):
        return 1, f"one package of {n} (not multiplied)"
    if unit_size:
        return n, f"separate items ({n} x size)"
    return 1, f"CHECK PACK: maybe {n} separate items"


def page_info(p):
    """Real stock + UPC from the product page. No Add to cart and no stock count = sold out."""
    time.sleep(random.uniform(0.6, 1.4) * PACE["delay"])
    s = get(f"{STORE}/products/{p['handle']}?section_id={SECTION}")
    if s is None:
        return None
    m = re.search(r'data-max="(\d+)"', s) or re.search(r'([\d,]+)\s+Remaining', s)
    stock = int(m.group(1).replace(",", "")) if m else (1 if re.search(r'add to cart', s, re.I) else 0)
    g = re.search(r'"gtin\d*"\s*:\s*"(\d{8,14})"', s)
    desc = re.sub(r"<[^>]+>", " ", p.get("body_html") or "")
    pack, note = classify(p["title"], desc)
    return {"stock": stock, "upc": g.group(1) if g else "", "pack": pack, "units": stock * pack,
            "pack_note": note}


def load_known():
    if not os.path.exists(KNOWN):
        return {}
    with open(KNOWN, newline="", encoding="utf-8") as f:
        return {r["handle"]: r for r in csv.DictReader(f)}


def save_known(known):
    os.makedirs(os.path.dirname(KNOWN), exist_ok=True)
    with open(KNOWN, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, FIELDS)
        w.writeheader()
        for h in sorted(known):
            w.writerow({k: known[h].get(k, "") for k in FIELDS})


def write_xlsx(rows, name):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    os.makedirs(OUT, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "200+ units"
    head = ["UPC", "Title", "Unit Price", "Units Available", "Units Last Check", "Units Nov 26",
            "Stock (listings)", "Pack", "Pack note", "Listed", "Link"]
    ws.append(head)
    check = wb.create_sheet("Check pack")
    check.append(head)
    for r in sorted(rows, key=lambda r: -int(r["units"])):
        num = lambda v: int(v) if str(v).strip() not in ("", "None") else "new"
        line = [r["upc"], r["title"], float(r["price"]), int(r["units"]), num(r.get("prev_units", "")),
                num(r.get("og_units", "")), int(r["stock"]), int(r["pack"]), r["pack_note"],
                r["published_at"][:10], f"{STORE}/products/{r['handle']}"]
        (check if r["pack_note"].startswith("CHECK") else ws).append(line)
    for sh in (ws, check):
        for c in sh[1]:
            c.font = Font(bold=True)
        for col, wdt in zip("ABCDEFGHIJK", (15, 70, 11, 15, 16, 13, 15, 7, 34, 11, 50)):
            sh.column_dimensions[col].width = wdt
        for c in sh["A"][1:]:
            c.number_format = "@"
    path = os.path.join(OUT, name)
    wb.save(path)
    return path


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "new"
    if mode not in ("new", "full"):
        sys.exit(__doc__)
    known = load_known()
    first_run = not known
    ps = all_products()
    instock = [p for p in ps if any(v.get("available") for v in p["variants"])]
    new = [p for p in ps if p["handle"] not in known]
    todo = instock if mode == "full" else [p for p in instock if p["handle"] not in known]
    print(f"{len(ps)} products, {len(new)} not seen before, checking {len(todo)} pages", file=sys.stderr)

    if first_run and mode == "new":
        print("No memory yet: saving today's product list as the starting point. Nothing to compare.")
        todo = []
    # progress is saved every 50 pages, so a stopped run picks up where it left off (same day)
    progress = os.path.join(OUT, f"progress-{mode}-{TODAY}.json")
    results = json.load(open(progress)) if os.path.exists(progress) else {}
    if results:
        print(f"Resuming: {len(results)} pages already checked today", file=sys.stderr)
    todo = [p for p in todo if p["handle"] not in results]
    os.makedirs(OUT, exist_ok=True)
    start = time.time()
    with ThreadPoolExecutor(2) as ex:
        for i, (p, info) in enumerate(zip(todo, ex.map(page_info, todo)), 1):
            if info:
                results[p["handle"]] = info
            if i % 50 == 0 or i == len(todo):
                json.dump(results, open(progress, "w"))
                left = (time.time() - start) / i * (len(todo) - i) / 60
                print(f"  {i}/{len(todo)} pages, about {left:.0f} min left", file=sys.stderr, flush=True)

    prev = {h: known[h].get("units", "") if h in known else "" for h in results}
    prev_stock = {h: known[h].get("stock", "") if h in known else "" for h in results}
    for p in ps:
        r = known.setdefault(p["handle"], {"handle": p["handle"], "first_seen": TODAY})
        r.update(title=p["title"], published_at=p["published_at"], price=p["variants"][0]["price"])
        if p["handle"] in results:
            r.update(results[p["handle"]], checked_at=TODAY)
    save_known(known)

    for h in results:
        known[h]["prev_units"] = prev[h]          # shown in the spreadsheet, not saved
        known[h]["prev_stock"] = prev_stock[h]
    hits = [known[h] for h in results if int(known[h]["units"]) >= MIN_UNITS]
    label = "Whole Store" if mode == "full" else "New"
    print(f"\nChecked {len(results)} product pages. {len(new)} new listings since last time.")
    print(f"{len(hits)} with {MIN_UNITS}+ units.")
    for r in sorted(hits, key=lambda r: -int(r["units"]))[:40]:
        print(f"  {int(r['units']):>6}  ${r['price']:>8}  {r['upc'] or 'no UPC':>14}  {r['title'][:70]}")
    if mode == "full":
        was = lambda r: int(r["prev_units"]) if r["prev_units"] not in ("", "None") else None
        fresh = [r for r in hits if was(r) is None]
        stock_was = lambda r: int(r["prev_stock"]) if r["prev_stock"] not in ("", "None") else None
        # a restock = more listings left than last time; a bigger unit count with the same stock
        # only means the pack was counted differently (pack rules improved)
        up = [r for r in hits if stock_was(r) is not None and int(r["stock"]) > stock_was(r)]
        recount = [r for r in hits if was(r) is not None and was(r) < MIN_UNITS and r not in up]
        print(f"Compared with the last check: {len(fresh)} brand-new listings at {MIN_UNITS}+, "
              f"{len(up)} restocked (more stock than before).")
        for r in sorted(fresh + up, key=lambda r: -int(r["units"]))[:30]:
            print(f"  {r['prev_units'] or 'new':>6} -> {int(r['units']):>6}  {r['title'][:70]}")
        if recount:
            print(f"{len(recount)} reached {MIN_UNITS}+ only because the pack is now counted as separate items "
                  "(same stock):")
            for r in recount:
                print(f"  {r['prev_units']:>6} -> {int(r['units']):>6}  {r['pack_note']}  {r['title'][:60]}")
    if hits:
        print("File:", write_xlsx(hits, f"PayWut {label} 200+ ({TODAY}).xlsx"))
    small = sorted((known[h] for h in results if int(known[h]["units"]) < MIN_UNITS),
                   key=lambda r: -int(r["units"]))[:10]
    if small and mode == "new":
        print("Biggest new ones under 200:")
        for r in small:
            print(f"  {int(r['units']):>6}  {r['title'][:70]}")
    print("\nRemember: commit and push paywut/known.csv so the next chat knows what was seen.")


if __name__ == "__main__":
    main()
