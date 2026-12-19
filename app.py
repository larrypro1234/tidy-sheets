#!/usr/bin/env python3
"""
Tidy Sheets - a simple app that runs on your computer.

Start it with:   python3 app.py
A page opens in your browser. Upload a vendor's inventory spreadsheet and it is
cleaned up, products under 300 in stock are rejected, each company's bans are
applied, new products are marked, and Scan on Keepa keeps only products on
Amazon at the price and ROI you want.

Your data (companies, bans, products seen, Keepa key and results) is saved in
~/TidySheetsData/tidy.db on this computer and is never uploaded to GitHub.

Updates: the app checks GitHub for a newer version when it starts (and every 30
minutes while open) and shows an Update now bar. Bump VERSION when publishing a change.
"""

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = 49
UPDATE_URL = "https://raw.githubusercontent.com/larrypro1234/tidy-sheets/main/app.py"
DATA_DIR = Path.home() / "TidySheetsData"
DB_PATH = DATA_DIR / "tidy.db"
PORTS = range(8790, 8810)


# ============================================================== STORAGE
# Every saved thing is one JSON document at a path, e.g. "vendors/baz", "bans/baz",
# "vendors/baz/seen/0", "vendors/baz/amazon/0", "settings/keepa".

DB_LOCK = threading.Lock()


def db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.execute("CREATE TABLE IF NOT EXISTS docs (path TEXT PRIMARY KEY, json TEXT NOT NULL)")
    # Every product every company offered: one row per UPC, company, upload day and file (re-uploading that file that day replaces it).
    con.execute("CREATE TABLE IF NOT EXISTS offers (upc TEXT NOT NULL, upc_raw TEXT, vendor TEXT NOT NULL, vendor_name TEXT, "
                "day TEXT NOT NULL, file TEXT NOT NULL, cost REAL, qty REAL, item TEXT, description TEXT, PRIMARY KEY (upc, vendor, day, file))")
    return con


def doc_get(path):
    with DB_LOCK, db() as con:
        row = con.execute("SELECT json FROM docs WHERE path = ?", (path,)).fetchone()
    return json.loads(row[0]) if row else None


def doc_set(path, data):
    with DB_LOCK, db() as con:
        if data is None:
            con.execute("DELETE FROM docs WHERE path = ?", (path,))
        else:
            con.execute("INSERT OR REPLACE INTO docs (path, json) VALUES (?, ?)", (path, json.dumps(data)))


def collection(path):
    """Documents directly inside a collection: "vendors" lists "vendors/baz" but not "vendors/baz/seen/0"."""
    depth = path.count("/") + 1
    with DB_LOCK, db() as con:
        rows = con.execute("SELECT path, json FROM docs WHERE path LIKE ? ESCAPE '\\'",
                           (path.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%",)).fetchall()
    return [{"id": p.rsplit("/", 1)[1], "data": json.loads(j)} for p, j in rows if p.count("/") == depth]


def offers_save(b):
    """Record one uploaded file's products. Rows from the same file and day are replaced, so picking a different company fixes it."""
    rows = [(r["upc"], r.get("upc_raw"), b["vendor"], b.get("vendor_name"), b["day"], b.get("file") or "", r.get("cost"), r.get("qty"),
             r.get("item"), r.get("description")) for r in b.get("rows", []) if r.get("upc")]
    with DB_LOCK, db() as con:
        con.execute("DELETE FROM offers WHERE file = ? AND day = ?", (b.get("file") or "", b["day"]))
        con.executemany("INSERT OR REPLACE INTO offers VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)


def offers_move(b):
    """Move one uploaded file's History rows (file + day) to another company, when it was saved under the wrong one."""
    with DB_LOCK, db() as con:
        n = con.execute("UPDATE offers SET vendor = ?, vendor_name = ? WHERE file = ? AND day = ?",
                        (b["vendor"], b.get("vendor_name"), b.get("file") or "", b["day"])).rowcount
    return n


def offers_recent(days):
    """The latest offer of each product from each company in the last `days` days (for Price watch)."""
    cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - max(1, int(days)) * 86400))
    with DB_LOCK, db() as con:
        rows = con.execute("SELECT upc, upc_raw, vendor, vendor_name, day, file, cost, qty, item, description FROM offers "
                           "WHERE day >= ? ORDER BY day DESC", (cutoff,)).fetchall()
    keys = ["upc", "upc_raw", "vendor", "vendor_name", "day", "file", "cost", "qty", "item", "description"]
    seen, out = set(), []
    for r in rows:
        if (r[2], r[0]) in seen:
            continue
        seen.add((r[2], r[0]))
        out.append(dict(zip(keys, r)))
    return out


def offers_find(q):
    """Look up by UPC (any format, or part of one) or by words in the product name."""
    q = (q or "").strip()
    digits = re.sub(r"\D", "", q)
    if len(digits) >= 6 and len(digits) >= len(q.replace(" ", "")) - 2:
        upc = digits.lstrip("0")
        where, args = "upc = ? OR upc LIKE ?", [upc, f"%{upc}%"]
    else:
        words = [w for w in re.split(r"\s+", q) if w][:6]
        if not words:
            return []
        where, args = " AND ".join("description LIKE ?" for _ in words), [f"%{w}%" for w in words]
    with DB_LOCK, db() as con:
        rows = con.execute(f"SELECT upc, upc_raw, vendor, vendor_name, day, file, cost, qty, item, description FROM offers "
                           f"WHERE {where} ORDER BY day DESC, vendor_name LIMIT 300", args).fetchall()
    keys = ["upc", "upc_raw", "vendor", "vendor_name", "day", "file", "cost", "qty", "item", "description"]
    return [dict(zip(keys, r)) for r in rows]


def doc_count():
    with DB_LOCK, db() as con:
        return con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]


# ============================================================== IMPORT FROM THE CHROME EXTENSION
# The earlier Chrome extension kept the same documents in Chrome's extension storage (a LevelDB folder).
# On first run we read that folder directly, so the Keepa key, bans, seen products and Keepa results carry over.

def _varint(b, pos):
    result = shift = 0
    while True:
        byte = b[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def _snappy(b):
    _, pos = _varint(b, 0)
    out = bytearray()
    while pos < len(b):
        tag = b[pos]
        pos += 1
        kind = tag & 3
        if kind == 0:
            ln = tag >> 2
            if ln >= 60:
                nb = ln - 59
                ln = int.from_bytes(b[pos:pos + nb], "little")
                pos += nb
            ln += 1
            out += b[pos:pos + ln]
            pos += ln
            continue
        if kind == 1:
            ln, off = ((tag >> 2) & 7) + 4, ((tag >> 5) << 8) | b[pos]
            pos += 1
        elif kind == 2:
            ln, off = (tag >> 2) + 1, int.from_bytes(b[pos:pos + 2], "little")
            pos += 2
        else:
            ln, off = (tag >> 2) + 1, int.from_bytes(b[pos:pos + 4], "little")
            pos += 4
        for _ in range(ln):
            out.append(out[-off])
    return bytes(out)


def _block_entries(data):
    """Key/value pairs of one LevelDB table block (keys are prefix-compressed)."""
    restarts = int.from_bytes(data[-4:], "little")
    end = len(data) - 4 - 4 * restarts
    pos, key = 0, b""
    while pos < end:
        shared, pos = _varint(data, pos)
        unshared, pos = _varint(data, pos)
        vlen, pos = _varint(data, pos)
        key = key[:shared] + data[pos:pos + unshared]
        pos += unshared
        yield key, data[pos:pos + vlen]
        pos += vlen


def _read_table(raw):
    def block(handle):
        off, pos = _varint(handle, 0)
        size, _ = _varint(handle, pos)
        data = raw[off:off + size]
        return _snappy(data) if raw[off + size] == 1 else data

    footer = raw[-48:]
    _, pos = _varint(footer, 0)
    _, pos = _varint(footer, pos)  # skip the metaindex handle
    index = footer[pos:]
    for _, handle in _block_entries(block(index)):
        for ikey, value in _block_entries(block(handle)):
            tag = int.from_bytes(ikey[-8:], "little")
            yield tag >> 8, ikey[:-8], (value if tag & 0xFF == 1 else None)


def _read_log(raw):
    records, rec, pos = [], b"", 0
    while pos + 7 <= len(raw):
        left = 32768 - pos % 32768
        if left < 7:
            pos += left
            continue
        ln, kind = int.from_bytes(raw[pos + 4:pos + 6], "little"), raw[pos + 6]
        payload = raw[pos + 7:pos + 7 + ln]
        pos += 7 + ln
        if kind == 1:
            records.append(payload)
        elif kind == 2:
            rec = payload
        elif kind == 3:
            rec += payload
        elif kind == 4:
            records.append(rec + payload)
        elif kind == 0:
            break
    for r in records:
        seq, count, p = int.from_bytes(r[:8], "little"), int.from_bytes(r[8:12], "little"), 12
        for i in range(count):
            kind = r[p]
            klen, p = _varint(r, p + 1)
            key = r[p:p + klen]
            p += klen
            value = None
            if kind == 1:
                vlen, p = _varint(r, p)
                value = r[p:p + vlen]
                p += vlen
            yield seq + i, key, value


def read_leveldb(folder):
    """Newest value of every key in a LevelDB folder (best effort)."""
    newest = {}
    for f in sorted(folder.iterdir()):
        try:
            raw = f.read_bytes()
            rows = _read_table(raw) if f.suffix in (".ldb", ".sst") else _read_log(raw) if f.suffix == ".log" else []
            for seq, key, value in rows:
                if key not in newest or seq >= newest[key][0]:
                    newest[key] = (seq, value)
        except Exception:
            continue
    return {k.decode("utf-8", "replace"): v for k, (s, v) in newest.items() if v is not None}


def import_from_chrome():
    """Copy the Chrome extension's saved data into the app, once. Returns a short summary or ''."""
    base = Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
    best = None
    for folder in base.glob("*/Local Extension Settings/*"):
        try:
            data = read_leveldb(folder)
        except Exception:
            continue
        if not any(k.startswith(("vendors/", "bans/")) for k in data):
            continue
        stamp = max((f.stat().st_mtime for f in folder.iterdir()), default=0)
        if not best or stamp > best[0]:
            best = (stamp, data)
    if not best:
        return ""
    docs = 0
    found = {"key": False, "companies": 0, "bans": 0, "results": 0}
    for key, value in best[1].items():
        if not re.match(r"^(vendors|bans|settings)/", key):
            continue
        try:
            data = json.loads(value.decode("utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        doc_set(key, data)
        docs += 1
        if key == "settings/keepa":
            found["key"] = bool(data.get("key"))
        elif re.match(r"^vendors/[^/]+$", key):
            found["companies"] += 1
        elif key.startswith("bans/"):
            found["bans"] += len(data.get("words") or [])
        elif "/amazon/" in key:
            found["results"] += len(data.get("codes") or {})
    if not docs:
        return ""
    parts = [f"{found['companies']} {'company' if found['companies'] == 1 else 'companies'}", f"{found['bans']} bans",
             f"{found['results']:,} Keepa results"] + (["your Keepa key"] if found["key"] else [])
    return "Brought over from the Chrome extension: " + ", ".join(parts) + "."


# ============================================================== KEEPA

CATALOG_SITE_RE = r"^https://[a-z0-9-]+\.netlify\.app/[\w./-]*$"


def catalog_post(url, payload):
    """Send to the catalog: the sheet's Apps Script web app, or the catalog site's own Tidy Sheets address (https on netlify.app).
    Both speak the same JSON: add a product, {"action": "upcs"} and {"action": "costs", "rows": [...]}."""
    site = bool(re.match(CATALOG_SITE_RE, url or ""))
    if not site and not re.match(r"^https://script\.google\.com/macros/s/[\w-]+/exec$", url or ""):
        return {"ok": False, "error": "That isn't a Google Apps Script web app link (it should end in /exec) or your catalog site's Tidy Sheets address."}
    who = "Your catalog site" if site else "Google"
    headers = {"Content-Type": "application/json"}
    if site and (payload.get("key") or payload.get("secret")):
        headers["Authorization"] = "Bearer " + (payload.get("key") or payload.get("secret"))
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:  # Google answers with a redirect to the result, which urllib follows
            text = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if site:
            try:
                return json.loads(e.read().decode("utf-8", "replace"))
            except Exception:
                return {"ok": False, "error": f"{who} answered {e.code}."}
        return {"ok": False, "error": f"Google answered {e.code}. Check the web app link and that access is set to Anyone."}
    except Exception as e:
        return {"ok": False, "error": f"Couldn't reach {who} ({e})."}
    try:
        return json.loads(text)
    except Exception:
        return {"ok": False, "error": f"{who} sent back a page instead of an answer." + ("" if site else " Check that the web app's access is set to Anyone.")}



CATALOG_DAYS = 30
SYNC_LOCK = threading.Lock()


def catalog_sync():
    """Fill Our cost, Vendor, Vendor stock and Last checked in the catalog sheet from the offers Tidy Sheets has seen.
    For each catalog UPC: the cheapest offer of the last CATALOG_DAYS days (newest on a tie). The catalog price (COST) is never touched."""
    c = doc_get("settings/catalog") or {}
    if not c.get("url") or not c.get("secret"):
        return {"ok": False, "error": "not_connected"}
    # Only the catalog site gets our cost / vendor / stock. Never write them into the Google Sheet (the user doesn't want them there).
    if not re.match(CATALOG_SITE_RE, c["url"]):
        return {"ok": False, "error": "sheet"}
    with SYNC_LOCK:
        # "key" (not "secret") so a catalog script from before this feature refuses it instead of adding an empty row.
        r = catalog_post(c["url"], {"key": c["secret"], "action": "upcs"})
        if not r.get("ok") or "upcs" not in r:
            # A sheet script from before this feature checks d.secret, so it answers "Wrong secret" to our "key".
            old = "wrong secret" in str(r.get("error", "")).lower() and not re.match(CATALOG_SITE_RE, c["url"])
            res = {"ok": False, "error": "old_script" if old else "error", "detail": str(r.get("error", "") or "The catalog didn't send its list of UPCs.")}
            doc_set("catalog/sync", {**res, "at": time.strftime("%Y-%m-%d %H:%M")})
            return res
        upcs = {str(u).lstrip("0") for u in r["upcs"] if u}
        cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - CATALOG_DAYS * 86400))
        with DB_LOCK, db() as con:
            rows = con.execute("SELECT upc, vendor_name, vendor, day, cost, qty FROM offers WHERE day >= ? AND cost IS NOT NULL AND cost > 0",
                               (cutoff,)).fetchall()
        best = {}
        for upc, vname, vkey, day, cost, qty in rows:
            u = str(upc).lstrip("0")
            if u not in upcs or (qty is not None and qty <= 0):
                continue
            b = best.get(u)
            if b is None or cost < b["cost"] - 1e-9 or (abs(cost - b["cost"]) < 1e-9 and day > b["checked"]):
                best[u] = {"upc": u, "cost": round(cost, 2), "vendor": vname or vkey, "stock": int(qty) if qty is not None else "", "checked": day}
        out = catalog_post(c["url"], {"key": c["secret"], "action": "costs", "rows": list(best.values())}) if best else {"ok": True, "updated": 0}
        res = {"ok": bool(out.get("ok")), "catalog": len(upcs), "found": len(best), "updated": out.get("updated", 0),
               "error": "" if out.get("ok") else str(out.get("error", ""))}
        # Amazon categories (from Keepa) for the site to turn into its own categories where a product has none.
        cats = doc_get("catalog/categories") or {}
        crow = [{"upc": u, "amazon_category": cats[u]} for u in sorted(upcs) if cats.get(u)]
        if crow:
            co = catalog_post(c["url"], {"key": c["secret"], "action": "categories", "rows": crow})
            res["categorized"] = co.get("updated", 0) if co.get("ok") else 0
            res["cat_error"] = "" if co.get("ok") else str(co.get("error", ""))
        res["need_category"] = sorted(u for u in upcs if u not in cats)
        doc_set("catalog/sync", {**res, "at": time.strftime("%Y-%m-%d %H:%M")})
        return res


def catalog_categories(rows):
    """Save Amazon categories found on Keepa ({upc, category}; "" = not on Amazon, so it isn't looked up again) and send them to the site."""
    cats = doc_get("catalog/categories") or {}
    for r in rows or []:
        u = re.sub(r"\D", "", str(r.get("upc", ""))).lstrip("0")
        if u:
            cats[u] = str(r.get("category") or "")[:300]
    doc_set("catalog/categories", cats)
    c = doc_get("settings/catalog") or {}
    send = [{"upc": re.sub(r"\D", "", str(r.get("upc", ""))).lstrip("0"), "amazon_category": str(r.get("category"))[:300]} for r in rows or [] if r.get("category")]
    if not send or not re.match(CATALOG_SITE_RE, c.get("url") or "") or not c.get("secret"):
        return {"ok": True, "saved": len(rows or []), "updated": 0}
    out = catalog_post(c["url"], {"key": c["secret"], "action": "categories", "rows": send})
    return {"ok": True, "saved": len(rows or []), "updated": out.get("updated", 0) if out.get("ok") else 0,
            "error": "" if out.get("ok") else str(out.get("error", ""))}

DOWNLOADS = Path.home() / "Downloads"
SHEET_TYPES = {".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".ods", ".pdf"}


def recent_downloads(days=7, limit=8):
    """Spreadsheets and PDF price lists saved to Downloads in the last week, newest first."""
    try:
        files = [f for f in DOWNLOADS.iterdir()
                 if f.is_file() and f.suffix.lower() in SHEET_TYPES and not f.name.startswith(("~$", "."))]
    except PermissionError:
        return {"error": "no_access", "files": [], "python": os.path.realpath(sys.executable)}
    except FileNotFoundError:
        return {"files": []}
    since = time.time() - days * 86400
    files = sorted((f for f in files if f.stat().st_mtime >= since), key=lambda f: f.stat().st_mtime, reverse=True)[:limit]
    return {"files": [{"name": f.name, "size": f.stat().st_size, "mtime": f.stat().st_mtime} for f in files]}


def download_bytes(name):
    """One spreadsheet or PDF straight from Downloads (no folders, only those types)."""
    f = DOWNLOADS / name
    if "/" in name or "\\" in name or name.startswith(".") or f.suffix.lower() not in SHEET_TYPES or not f.is_file():
        return None
    return f.read_bytes()


def keepa_fetch(url):
    """Call the Keepa API for the page. Only api.keepa.com is allowed."""
    if not url.startswith("https://api.keepa.com/"):
        return {"status": 400, "body": json.dumps({"error": {"message": "Only Keepa can be called"}})}
    req = urllib.request.Request(url, headers={"User-Agent": "TidySheets/%d" % VERSION, "Accept-Encoding": "gzip"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            status, raw, enc = r.status, r.read(), r.headers.get("Content-Encoding")
    except urllib.error.HTTPError as e:
        status, raw, enc = e.code, e.read(), e.headers.get("Content-Encoding")
    except Exception as e:
        return {"status": 0, "body": json.dumps({"error": {"message": str(e)}})}
    if enc == "gzip":
        import gzip
        raw = gzip.decompress(raw)
    return {"status": status, "body": raw.decode("utf-8", "replace")}


# ============================================================== UPDATES

def fetch_latest():
    """Return the newest app.py from GitHub if it's a higher version that compiles, else None."""
    try:
        text = subprocess.run(["curl", "-fsSL", "--max-time", "10", f"{UPDATE_URL}?t={int(time.time())}"],
                              capture_output=True, text=True, check=True).stdout
        m = re.search(r"^VERSION = (\d+)", text, re.M)
        if not m or int(m.group(1)) <= VERSION:
            return None
        compile(text, "app.py", "exec")
        return text
    except Exception:
        return None


def install_and_restart(text, open_browser=True):
    me = Path(__file__).resolve()
    tmp = me.with_name("app.py.new")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, me)
    os.execv(sys.executable, [sys.executable, str(me)] + ([] if open_browser else ["--no-open"]))


STATE = {"update_available": "", "imported": ""}
UPDATE_CHECK = {"last": time.time(), "busy": False}


def check_for_update():
    UPDATE_CHECK.update(last=time.time(), busy=True)
    try:
        text = fetch_latest()
        if text:
            STATE["update_available"] = re.search(r"^VERSION = (\d+)", text, re.M).group(1)
    finally:
        UPDATE_CHECK["busy"] = False


def maybe_check_for_update():
    """Look for a new version at most every 5 minutes while the page is open."""
    if not UPDATE_CHECK["busy"] and not STATE["update_available"] and time.time() - UPDATE_CHECK["last"] > 5 * 60:
        threading.Thread(target=check_for_update, daemon=True).start()


def watch_for_updates():
    while True:
        time.sleep(30 * 60)
        check_for_update()


# ============================================================== SERVER

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, body, ctype="application/json"):
        body = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/":
            self.send(PAGE.replace("__VERSION__", str(VERSION)), "text/html; charset=utf-8")
        elif url.path == "/api/doc":
            self.send(json.dumps({"data": doc_get(q.get("path", ""))}))
        elif url.path == "/api/col":
            self.send(json.dumps({"docs": collection(q.get("path", ""))}))
        elif url.path == "/api/offers":
            self.send(json.dumps({"rows": offers_find(q.get("q", ""))}))
        elif url.path == "/api/offers/recent":
            self.send(json.dumps({"rows": offers_recent(q.get("days", "60"))}))
        elif url.path == "/api/downloads":
            self.send(json.dumps(recent_downloads()))
        elif url.path == "/api/download":
            data = download_bytes(q.get("name", ""))
            if data is None:
                return self.send_error(404)
            self.send(data, "application/octet-stream")
        elif url.path == "/api/status":
            maybe_check_for_update()
            status = {"app": "tidy-sheets", "version": VERSION, "update_available": STATE["update_available"],
                      "imported": STATE["imported"]}
            STATE["imported"] = ""
            self.send(json.dumps(status))
        else:
            self.send_error(404)

    def do_POST(self):
        url = urlparse(self.path)
        if url.path == "/api/doc":
            b = self.body()
            doc_set(b["path"], b.get("data"))
            self.send('{"ok":true}')
        elif url.path == "/api/offers":
            self.send(json.dumps({"saved": offers_save(self.body())}))
        elif url.path == "/api/offers/move":
            self.send(json.dumps({"moved": offers_move(self.body())}))
        elif url.path == "/api/catalog/categories":
            self.send(json.dumps(catalog_categories(self.body().get("rows"))))
        elif url.path == "/api/catalog/sync":
            self.send(json.dumps(catalog_sync()))
        elif url.path == "/api/catalog":
            b = self.body()
            self.send(json.dumps(catalog_post(b.get("url", ""), b.get("payload") or {})))
        elif url.path == "/api/keepa":
            self.send(json.dumps(keepa_fetch(self.body().get("url", ""))))
        elif url.path == "/update":
            self.send('{"ok":true}')

            def update():
                time.sleep(0.5)
                text = fetch_latest()
                if text:
                    install_and_restart(text, open_browser=False)
            threading.Thread(target=update, daemon=True).start()
        elif url.path == "/quit":
            self.send('{"ok":true}')
            threading.Thread(target=self.server.shutdown, daemon=True).start()
        else:
            self.send_error(404)


def already_running():
    """If Tidy Sheets is already open, return its address so a second double-click just shows it."""
    for port in PORTS:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=0.5) as r:
                if json.loads(r.read()).get("app") == "tidy-sheets":
                    return f"http://localhost:{port}"
        except Exception:
            continue
    return None


def main():
    text = fetch_latest()
    if text:
        print("Installing a newer version of the app...")
        install_and_restart(text, open_browser="--no-open" not in sys.argv)
    running = already_running()
    if running:
        print(f"Tidy Sheets is already open at {running}")
        if "--no-open" not in sys.argv:
            webbrowser.open(running)
        return
    if doc_count() == 0:
        try:
            STATE["imported"] = import_from_chrome()
        except Exception:
            STATE["imported"] = ""
    threading.Thread(target=watch_for_updates, daemon=True).start()
    for port in PORTS:
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    url = f"http://localhost:{port}"
    print(f"\nTidy Sheets is running at {url}")
    if recent_downloads().get("error") == "no_access":
        print(f"\nmacOS is blocking the Downloads folder, so new downloads won't pop up in Tidy Sheets.\n"
              f"Fix: System Settings > Privacy & Security > Full Disk Access > turn on Terminal and this python:\n"
              f"  {os.path.realpath(sys.executable)}\nThen quit Terminal (Cmd+Q) and start Tidy Sheets again.")
    print("Keep this Terminal window open. Press Control + C here to quit.\n")
    if "--no-open" not in sys.argv:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    server.serve_forever()
    print("App turned off.")


# ============================================================== PAGE

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
</head>
<body>
<title>Tidy Sheets</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,800&family=IBM+Plex+Sans:wght@400;500;600&family=IBM+Plex+Mono:wght@400;500&display=swap">
<style>
html, body { margin: 0; }
/* Layout: one upload button, then the tidied sheet. Nothing else. */
:root {
  --bg: #F3F6F7; --surface: #FFFFFF; --sunk: #EAEFF1; --ink: #17222B; --muted: #5A6772; --line: #D8E0E4;
  --accent: #1B58C9; --accent-ink: #FFFFFF; --bad: #B3261E; --good: #13795B;
  --font-display: "Bricolage Grotesque", "Segoe UI", system-ui, sans-serif;
  --font-body: "IBM Plex Sans", "Segoe UI", system-ui, sans-serif;
  --font-data: "IBM Plex Mono", ui-monospace, "SFMono-Regular", Menlo, monospace;
  --r: 8px;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) { --bg: #0F1519; --surface: #172026; --sunk: #1D282F; --ink: #E4EBEF; --muted: #93A2AD; --line: #2A3740; --accent: #79A4FF; --accent-ink: #0B1622; --bad: #FF8A80; --good: #5FD3A9; color-scheme: dark; }
}
:root[data-theme="dark"] { --bg: #0F1519; --surface: #172026; --sunk: #1D282F; --ink: #E4EBEF; --muted: #93A2AD; --line: #2A3740; --accent: #79A4FF; --accent-ink: #0B1622; --bad: #FF8A80; --good: #5FD3A9; color-scheme: dark; }
* { box-sizing: border-box; }
[hidden] { display: none !important; }
.wrap > * { min-width: 0; }
body { background: var(--bg); color: var(--ink); font-family: var(--font-body); font-size: 14px; line-height: 1.5; }
.wrap { max-width: 1200px; margin: 0 auto; padding-left: max(16px, env(safe-area-inset-left, 0px)); padding-right: max(16px, env(safe-area-inset-right, 0px)); padding-block: 24px 48px; display: grid; gap: 16px; }
.top { display: flex; flex-wrap: wrap; align-items: center; gap: 12px 20px; }
.brand { display: flex; align-items: center; gap: 10px; flex: 1 1 auto; }
.brand h1 { font-family: var(--font-display); font-size: 26px; font-weight: 800; letter-spacing: -0.02em; margin: 0; }
.logo { width: 30px; height: 30px; display: grid; grid-template-columns: repeat(3, 1fr); gap: 2px; padding: 3px; background: var(--ink); border-radius: 6px; }
.logo i { background: var(--bg); border-radius: 1px; }
.btn { display: inline-flex; align-items: center; gap: 8px; background: var(--accent); color: var(--accent-ink); border: none; border-radius: var(--r); padding: 10px 18px; cursor: pointer; font: inherit; font-weight: 600; font-size: 15px; }
.btn:hover { filter: brightness(1.08); }
.btn svg { width: 18px; height: 18px; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.drop { border: 2px dashed var(--line); border-radius: 12px; background: var(--surface); padding: 56px 16px; display: grid; justify-items: center; gap: 12px; text-align: center; }
.drop.over, .drop:hover { border-color: var(--accent); }
.drop p { margin: 0; color: var(--muted); }
.err { color: var(--bad); font-weight: 500; }
.info { color: var(--muted); font-family: var(--font-data); font-size: 12.5px; overflow-wrap: anywhere; }
.info b { color: var(--ink); font-weight: 500; }
.info .ok { color: var(--good); font-weight: 500; }
.info .rej { color: var(--bad); font-weight: 500; }
td .ok, .amz .ok { color: var(--good); }
.ver { font-family: var(--font-data); font-size: 13px; font-weight: 500; color: var(--muted); letter-spacing: 0; vertical-align: middle; }
td .rej { color: var(--bad); }
.info { display: grid; gap: 10px; font-family: var(--font-body); font-size: 14px; color: var(--ink); }
.info .note { font-size: 15px; }
.views { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.vtab { border: 1px solid var(--line); background: var(--surface); border-radius: 999px; padding: 5px 14px; cursor: pointer; font: inherit; font-weight: 500; color: var(--ink); }
.vtab span { font-family: var(--font-data); font-size: 12px; color: var(--muted); margin-left: 4px; }
.vtab[aria-pressed="true"] { background: var(--ink); color: var(--bg); border-color: var(--ink); }
.vtab[aria-pressed="true"] span { color: inherit; opacity: .75; }
.fname { color: var(--muted); font-family: var(--font-data); font-size: 12px; overflow-wrap: anywhere; }
.pill { display: inline-block; font-family: var(--font-data); font-size: 10.5px; font-weight: 500; letter-spacing: .06em; padding: 1px 6px; border-radius: 4px; color: var(--good); background: color-mix(in srgb, var(--good) 15%, transparent); }
.pill.bad { color: var(--bad); background: color-mix(in srgb, var(--bad) 12%, transparent); letter-spacing: 0; }
.pill.asst { color: #fff; background: var(--bad); letter-spacing: .04em; font-weight: 600; cursor: help; }
.bans { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 10px; background: var(--surface); border: 1px solid var(--line); border-radius: var(--r); padding: 10px 12px; }
.bans label { font-weight: 600; }
.bans input { flex: 1 1 180px; min-width: 0; max-width: 280px; border: 1px solid var(--line); border-radius: var(--r); padding: 6px 10px; background: var(--bg); font: inherit; color: var(--ink); }
.btn.sm { padding: 6px 14px; font-size: 14px; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; flex: 1 1 100%; }
.chips:empty { display: none; }
.chips .ban { display: inline-flex; align-items: center; gap: 4px; border: 1px solid color-mix(in srgb, var(--bad) 40%, var(--line)); color: var(--bad); background: color-mix(in srgb, var(--bad) 8%, transparent); border-radius: 999px; padding: 2px 4px 2px 10px; font-size: 13px; font-weight: 500; }
.chips .ban button { border: none; background: none; color: inherit; cursor: pointer; font-size: 15px; line-height: 1; padding: 2px 6px; border-radius: 999px; }
.chips .ban button:hover { background: color-mix(in srgb, var(--bad) 15%, transparent); }
.vbar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.vbar label { font-weight: 600; color: var(--muted); }
.vbar select, .vbar input { border: 1px solid var(--line); border-radius: var(--r); padding: 8px 10px; background: var(--surface); font: inherit; font-size: 15px; font-weight: 600; color: var(--ink); min-width: 0; max-width: 100%; }
.vbar input { font-weight: 400; width: 180px; }
.vbar form { display: flex; flex-wrap: wrap; gap: 6px; }
.btn.ghost { background: transparent; color: var(--ink); border: 1px solid var(--line); }
.amz { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; background: var(--surface); border: 1px solid var(--line); border-radius: var(--r); padding: 10px 12px; }
.amz .status { color: var(--muted); font-size: 13.5px; }
.amz form { display: flex; gap: 6px; flex-wrap: wrap; }
.amz form input { border: 1px solid var(--line); border-radius: var(--r); padding: 6px 10px; background: var(--bg); font: inherit; color: var(--ink); width: 240px; max-width: 100%; }
.btn[disabled] { opacity: .5; cursor: default; }
td a { color: var(--accent); }
.banner-upd, .banner-imp { display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center; justify-content: space-between; border-radius: var(--r); padding: 10px 14px; }
.banner-upd { background: color-mix(in srgb, var(--accent) 12%, var(--surface)); border: 1px solid var(--accent); }
.banner-imp { background: color-mix(in srgb, var(--good) 10%, var(--surface)); border: 1px solid color-mix(in srgb, var(--good) 40%, var(--line)); }
.rowbtn { border: 1px solid var(--line); background: var(--surface); color: var(--ink); border-radius: 6px; padding: 2px 8px; font: inherit; font-size: 12px; font-weight: 500; cursor: pointer; white-space: nowrap; }
.rowbtn.rej { color: var(--bad); border-color: color-mix(in srgb, var(--bad) 35%, var(--line)); }
.rowbtn:hover { background: var(--sunk); }
.hist { background: var(--surface); border: 1px solid var(--line); border-radius: var(--r); padding: 12px; display: grid; gap: 10px; }
.hist form { display: flex; flex-wrap: wrap; gap: 8px 10px; align-items: center; }
.hist label { font-weight: 600; }
.hist input { flex: 1 1 220px; min-width: 0; max-width: 360px; border: 1px solid var(--line); border-radius: var(--r); padding: 7px 10px; background: var(--bg); font: inherit; color: var(--ink); }
.hist .note { margin: 0; color: var(--muted); }
.hist .tbl { overflow: auto; max-height: 50vh; border: 1px solid var(--line); border-radius: var(--r); }
.pill.dup { color: var(--muted); background: var(--sunk); letter-spacing: 0; cursor: help; }
.steps-list { margin: 0; padding-left: 20px; display: grid; gap: 4px; max-width: 75ch; }
.row-gap { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
#catScript { width: 100%; min-height: 120px; font-family: var(--font-data); font-size: 12px; border: 1px solid var(--line); border-radius: var(--r); padding: 8px; background: var(--bg); color: var(--ink); }
#catUrl { flex: 1 1 320px; min-width: 0; border: 1px solid var(--line); border-radius: var(--r); padding: 7px 10px; background: var(--bg); font: inherit; color: var(--ink); }
.dlg-back { position: fixed; inset: 0; background: rgba(10, 16, 20, .45); display: grid; place-items: center; z-index: 20; padding: 16px; }
.dlg { background: var(--surface); color: var(--ink); border-radius: 12px; padding: 18px; width: min(460px, 100%); display: grid; gap: 10px; box-shadow: 0 10px 40px rgba(0, 0, 0, .25); }
.dlg-head { display: flex; gap: 12px; align-items: center; }
.dlg-head img { width: 72px; height: 72px; object-fit: contain; border: 1px solid var(--line); border-radius: 8px; background: #fff; flex: none; }
.dlg label { display: grid; grid-template-columns: 70px 1fr; align-items: center; gap: 10px; font-weight: 600; }
.dlg input { border: 1px solid var(--line); border-radius: var(--r); padding: 7px 10px; background: var(--bg); font: inherit; font-weight: 400; color: var(--ink); min-width: 0; }
.rowbtn.post { color: var(--accent); border-color: color-mix(in srgb, var(--accent) 40%, var(--line)); margin-left: 4px; }
.pill.posted { margin-left: 4px; letter-spacing: 0; }
.banner-dl { display: flex; flex-wrap: wrap; gap: 8px 12px; align-items: center; border-radius: var(--r); padding: 10px 14px; background: color-mix(in srgb, var(--accent) 10%, var(--surface)); border: 1px solid color-mix(in srgb, var(--accent) 45%, var(--line)); }
.banner-dl .fn { font-family: var(--font-data); font-size: 13px; overflow-wrap: anywhere; }
.banner-dl .grow { flex: 1 1 auto; }
td .sub { display: block; font-size: 11px; color: var(--muted); white-space: nowrap; }
td .packbtn { background: none; border: none; padding: 0; margin-left: auto; font: inherit; font-size: 11px; color: var(--accent); cursor: pointer; text-decoration: underline dotted; }
td .warn { color: var(--bad); font-weight: 600; }
.offer-sw { display: inline-flex; align-items: center; gap: 6px; font-size: 13.5px; font-weight: 500; cursor: pointer; }
.offer-sw input { accent-color: var(--accent); width: auto; margin: 0; }
td.ph { width: 1%; padding: 4px 6px; }
td.ph img { width: 56px; height: 56px; object-fit: contain; background: #fff; border: 1px solid var(--line); border-radius: 6px; display: block; transition: transform .15s; }
td.ph img:hover { transform: scale(3); transform-origin: left center; position: relative; z-index: 5; box-shadow: 0 6px 24px rgba(0, 0, 0, .25); }
@media (prefers-reduced-motion: reduce) { td.ph img { transition: none; } }
.link { background: none; border: none; padding: 0; margin-left: 6px; color: var(--accent); font: inherit; text-decoration: underline; cursor: pointer; }
.tabs { display: flex; gap: 4px; overflow-x: auto; }
.tab { border: 1px solid var(--line); border-bottom: none; background: var(--sunk); padding: 6px 12px; border-radius: 6px 6px 0 0; cursor: pointer; font-family: var(--font-data); font-size: 12.5px; white-space: nowrap; color: var(--ink); }
.tab[aria-selected="true"] { background: var(--surface); font-weight: 500; }
.sheet { background: var(--surface); border: 1px solid var(--line); border-radius: var(--r); overflow: auto; max-height: 75vh; }
table { border-collapse: separate; border-spacing: 0; width: 100%; font-size: 13px; }
th, td { border-bottom: 1px solid var(--line); border-right: 1px solid var(--line); padding: 6px 10px; text-align: left; vertical-align: top; }
thead th { position: sticky; top: 0; background: var(--sunk); font-weight: 600; white-space: nowrap; z-index: 1; }
tfoot td { font-weight: 600; background: var(--sunk); }
td { font-variant-numeric: tabular-nums; max-width: 320px; overflow-wrap: anywhere; }
td.n { text-align: right; font-family: var(--font-data); font-size: 12.5px; white-space: nowrap; }
td.w { min-width: 240px; }
td.nw { white-space: nowrap; }
td.d { font-family: var(--font-data); font-size: 12.5px; white-space: nowrap; }
.more { padding: 12px; text-align: center; color: var(--muted); font-size: 12.5px; }
#busy { position: fixed; left: 50%; bottom: 20px; transform: translateX(-50%); z-index: 50; background: var(--ink); color: var(--bg); padding: 8px 14px; border-radius: var(--r); font-size: 14px; box-shadow: 0 4px 16px rgba(0,0,0,.2); max-width: calc(100vw - 32px); }
</style>

<div class="wrap">
  <header class="top">
    <div class="brand"><div class="logo" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i></div><h1>Tidy Sheets <span class="ver" id="ver"></span></h1></div>
    <div class="vbar" id="vendorBar" hidden>
      <label for="vendorSel">Company</label>
      <select id="vendorSel"></select>
      <form id="newVendor" hidden><input id="newName" placeholder="Company name" aria-label="Company name" autocomplete="off"><button class="btn sm" id="newSave" type="submit">Save company</button><button class="btn sm ghost" id="newCancel" type="button">Cancel</button></form>
    </div>
    <button class="btn ghost sm" id="histBtn" type="button" aria-expanded="false">History</button>
    <button class="btn ghost sm" id="watchBtn" type="button" aria-expanded="false" title="Re-check products that didn't pass and see which ones make money now">Price watch</button>
    <button class="btn ghost sm" id="quit" type="button">Quit app</button>
    <label class="btn" for="file" id="topBtn" hidden>
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 16V4M6 10l6-6 6 6M4 20h16"/></svg>
      Upload another
    </label>
  </header>
  <div class="banner-upd" id="update" hidden><b>A new version of Tidy Sheets is ready.</b><button class="btn sm" id="updbtn" type="button">Update now</button></div>
  <div class="banner-imp" id="imported" hidden></div>
  <div class="banner-dl" id="dlBar" hidden></div>
  <div class="banner-dl" id="catSync" role="status" hidden></div>
  <section class="hist" id="catSetup" hidden>
    <b>Connect your public catalog (one time)</b>
    <ol class="steps-list">
      <li>Open your catalog sheet and click <b>Extensions → Apps Script</b>.</li>
      <li>Delete everything in the code box, then click <b>Copy script</b> below and paste it in. Click the <b>save</b> icon.</li>
      <li>Click <b>Deploy → New deployment</b>. Click the gear next to "Select type" and pick <b>Web app</b>. Set <b>Execute as: Me</b> and <b>Who has access: Anyone</b>. Click <b>Deploy</b>.</li>
      <li>Google asks for permission: click <b>Authorize access</b>, pick your account, then <b>Advanced → Go to … (unsafe)</b> → <b>Allow</b>. It's your own script.</li>
      <li>Copy the <b>Web app URL</b> (it ends in /exec), paste it here and click <b>Save</b>.</li>
    </ol>
    <div class="row-gap"><button class="btn sm" id="catCopy" type="button">Copy script</button><span class="note" id="catCopyNote"></span></div>
    <textarea id="catScript" readonly hidden aria-label="Catalog script"></textarea>
    <form id="catForm" class="row-gap"><input id="catUrl" placeholder="https://script.google.com/macros/s/…/exec" aria-label="Web app URL" autocomplete="off"><button class="btn sm" type="submit">Save</button><button class="btn sm ghost" id="catClose" type="button">Close</button><button class="btn sm ghost" id="catSyncNow" type="button" title="Fill in Our cost, Vendor, Vendor stock and Last checked for every catalog product now">Update catalog costs now</button></form>
    <p class="note" id="catNote"></p>
  </section>
  <div class="dlg-back" id="postDlg" hidden>
    <form class="dlg" id="postForm">
      <div class="dlg-head"><img id="pImg" alt="" hidden><div><b id="pTitle"></b><div class="note" id="pInfo"></div></div></div>
      <label>Brand <input id="pBrand" autocomplete="off"></label>
      <label>Price <input id="pPrice" inputmode="decimal" placeholder="e.g. 7.50" autocomplete="off" required></label>
      <label>MOQ <input id="pMoq" inputmode="numeric" placeholder="e.g. 500" autocomplete="off"></label>
      <label>EXP <input id="pExp" value="NA" autocomplete="off"></label>
      <label>UPC <input id="pUpc" readonly></label>
      <p class="note" id="pStatus" role="status"></p>
      <div class="row-gap"><button class="btn sm" id="pGo" type="submit">Post to catalog</button><button class="btn sm ghost" id="pCancel" type="button">Cancel</button><button class="link" id="pSetup" type="button">Catalog settings</button></div>
    </form>
  </div>
  <section class="hist" id="historyPanel" hidden>
    <form id="histForm">
      <label for="histQ">Look up a UPC or product</label>
      <input id="histQ" placeholder="e.g. 071444299565 or play-doh" autocomplete="off">
      <button class="btn sm" type="submit">Search</button>
      <button class="btn sm ghost" id="histClose" type="button">Close</button>
    </form>
    <div id="histOut"><p class="note">Every product in every file you upload is recorded here: which company offered it, when, our cost and qty.</p></div>
  </section>
  <section class="hist" id="watchPanel" hidden>
    <form id="watchForm">
      <label for="watchDays">Price watch: re-check products that didn't pass, offered in the last</label>
      <input id="watchDays" type="number" min="1" max="365" value="60" style="width:70px"> days
      <button class="btn sm" type="submit" id="watchGo">Check now</button>
      <button class="btn sm ghost" id="watchClose" type="button">Close</button>
    </form>
    <div id="watchOut"><p class="note">Looks at every company's offers (from History), finds the products whose Amazon price was too low or ROI too short, checks them again on Keepa and lists the ones that pass now. Products you rejected by hand or banned are skipped. About 1 Keepa token per product.</p></div>
  </section>
  <div id="busy" role="status" hidden></div>
  <input type="file" id="file" accept=".xlsx,.xlsm,.xls,.ods,.csv,.tsv,.txt,.numbers,.pdf" hidden>

  <label class="drop" id="drop" for="file">
    <span class="btn">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 16V4M6 10l6-6 6 6M4 20h16"/></svg>
      Upload spreadsheet
    </span>
    <p id="dropText">Excel, CSV, ODS or a PDF price list. You'll get it back cleaned up and sorted, and any product with less than 300 in stock is rejected. Products you haven't seen before from that vendor are marked new.</p>
  </label>

  <div class="info" id="info" hidden></div>
  <form class="bans" id="bans" hidden>
    <label for="banIn" id="banLbl">Ban a word or brand</label>
    <input id="banIn" placeholder="e.g. balloon or PartyLite" autocomplete="off">
    <button class="btn sm" type="submit">Ban</button>
    <div class="chips" id="chips"></div>
  </form>
  <div class="amz" id="amz" hidden>
    <b>Amazon check</b>
    <button class="btn sm" id="scanBtn" type="button">Scan on Keepa</button>
    <label class="offer-sw" for="offerSw" title="Ignore the file's prices and show the most you can pay per unit for your ROI target"><input type="checkbox" id="offerSw"> Offer mode</label>
    <label class="offer-sw" for="offerRoi" title="The ROI to aim for when Offer mode works out the most you can pay">at <input type="number" id="offerRoi" min="0" max="1000" step="5" style="width:58px"> % ROI</label>
    <label class="offer-sw" for="takeAllSw" title="The supplier sells the whole lot: check every line on Amazon (no 300-unit minimum) and add up the most you can pay for all of it"><input type="checkbox" id="takeAllSw"> Take-all lot</label>
    <button class="btn sm ghost" id="refreshBtn" type="button" hidden title="Check today's Amazon price again for the products in Kept">Refresh prices</button>
    <button class="btn sm ghost" id="stopBtn" type="button" hidden>Stop</button>
    <span id="amzStatus" class="status" role="status"></span>
    <form id="keyForm" hidden><input id="keyIn" type="password" placeholder="Keepa API key" aria-label="Keepa API key" autocomplete="off"><button class="btn sm" type="submit">Save key</button></form>
    <button class="link" id="keyChange" type="button" hidden>Change Keepa key</button>
  </div>
  <div id="result" hidden>
    <div class="tabs" id="tabs" role="tablist"></div>
    <div class="sheet" id="sheet"></div>
  </div>
</div>

<script src="https://cdnjs.cloudflare.com/ajax/libs/xlsx/0.18.5/xlsx.full.min.js"></script>
<script>
const $ = s => document.querySelector(s);
const esc = s => String(s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const letter = i => { let s = ""; i++; while (i > 0) { const m = (i - 1) % 26; s = String.fromCharCode(65 + m) + s; i = Math.floor((i - 1) / 26); } return s; };
const isoD = d => d.toISOString().slice(0, 10);
const plural = (n, one, many) => n + " " + (n === 1 ? one : (many || one + "s"));
const NUMERIC = ["number", "currency", "percent"];
const TYPE_LABEL = { number: "123", currency: "$", percent: "%", date: "date", text: "abc" };
const PLACEHOLDER = /^(n\/?a|null|-+|—|–|\?|#n\/a|#value!|#ref!|#div\/0!|#name\?)$/i;
const TOTAL_RE = /^(grand\s+)?(sub)?totals?:?$/i;
const MONTHS = { jan: 0, feb: 1, mar: 2, apr: 3, may: 4, jun: 5, jul: 6, aug: 7, sep: 8, oct: 9, nov: 10, dec: 11 };

/* ---------- value parsing ---------- */
function parseNum(s) {
  if (typeof s !== "string") return null;
  let t = s.replace(/\s/g, ""), neg = false, cur = "", pct = false;
  if (/^\(.*\)$/.test(t)) { neg = true; t = t.slice(1, -1); }
  if (/^[-−+]/.test(t)) { neg = neg !== (t[0] !== "+"); t = t.slice(1); }
  if (/^[$€£¥]/.test(t)) { cur = t[0]; t = t.slice(1); }
  if (/^[-−]/.test(t)) { neg = !neg; t = t.slice(1); }
  if (/%$/.test(t)) { pct = true; t = t.slice(0, -1); }
  if (!cur && /[$€£¥]$/.test(t)) { cur = t.slice(-1); t = t.slice(0, -1); }
  if (!t || t === "." || !/^(\d{1,3}(,\d{3})+|\d+)?(\.\d+)?$/.test(t)) return null;
  if (/^0\d/.test(t) && !t.includes(".")) return null; // leading zeros: a code, not a number
  let n = parseFloat(t.replace(/,/g, ""));
  if (neg) n = -n;
  if (pct) n = n / 100;
  return { n, cur, pct };
}
function mkDate(y, m, d) {
  if (y < 100) y += y < 70 ? 2000 : 1900;
  if (m < 0 || m > 11 || d < 1 || d > 31 || y < 1000 || y > 9999) return null;
  const dt = new Date(Date.UTC(y, m, d));
  return dt.getUTCMonth() === m ? dt : null;
}
function parseDate(s, dmy) {
  if (typeof s !== "string") return null;
  let m;
  if ((m = s.match(/^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[ T]\d{1,2}:\d{2}.*)?$/))) return mkDate(+m[1], +m[2] - 1, +m[3]);
  if ((m = s.match(/^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2}|\d{4})$/))) return dmy ? mkDate(+m[3], +m[2] - 1, +m[1]) : mkDate(+m[3], +m[1] - 1, +m[2]);
  if ((m = s.match(/^(?:[A-Za-z]{3,9},?\s+)?([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})$/))) {
    const mo = MONTHS[m[1].slice(0, 3).toLowerCase()]; return mo == null ? null : mkDate(+m[3], mo, +m[2]);
  }
  if ((m = s.match(/^(\d{1,2})(?:st|nd|rd|th)?[\s-]+([A-Za-z]{3,9})\.?,?[\s-]+(\d{2}|\d{4})$/))) {
    const mo = MONTHS[m[2].slice(0, 3).toLowerCase()]; return mo == null ? null : mkDate(+m[3], mo, +m[1]);
  }
  return null;
}
function fmt(v, col) {
  if (v == null) return "";
  if (v instanceof Date) return isoD(v);
  if (typeof v === "number") {
    if (col.type === "currency") {
      const a = Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
      return (v < 0 ? "-" : "") + (col.sym || "$") + a;
    }
    if (col.type === "percent") return +(v * 100).toFixed(2) + "%";
    return col.plain ? String(v) : v.toLocaleString("en-US", { maximumFractionDigits: 4 });
  }
  return String(v);
}
function mode(arr) { const c = {}; let best = arr[0], bc = 0; for (const a of arr) { c[a] = (c[a] || 0) + 1; if (c[a] > bc) { bc = c[a]; best = a; } } return best; }

/* ---------- the tidy pipeline ---------- */
function findHeader(rows) {
  const ne = r => r.filter(v => v != null && v.trim() !== "");
  const maxW = Math.max(0, ...rows.slice(0, 60).map(r => ne(r).length));
  for (let i = 0; i < Math.min(rows.length, 15); i++) {
    const cells = ne(rows[i]).map(v => v.trim());
    if (cells.length < Math.max(2, Math.ceil(maxW * 0.5))) continue;
    if (cells.every(v => !parseNum(v) && !parseDate(v, false))) return i;
  }
  return -1;
}

function organize(aoa, o) {
  const rep = { trim: 0, ph: 0, nums: 0, dates: 0, cased: 0, dupes: 0, blank: 0, cols: 0, title: 0, totals: 0 };
  const blank = v => v == null || v.trim() === "";
  let rows = aoa.map((r, i) => ({ src: i + 1, orig: (Array.isArray(r) ? r : []).map(v => v == null ? null : v instanceof Date ? isoD(v) : String(v)) }));
  const W = Math.max(0, ...rows.map(r => r.orig.length));
  rows.forEach(r => { while (r.orig.length < W) r.orig.push(null); });

  const hi = o.header ? findHeader(rows.map(r => r.orig)) : -1;
  const above = rows.slice(0, Math.max(hi, 0));
  rep.title = above.filter(r => !r.orig.every(blank)).length;
  rep.headerSrc = hi >= 0 ? rows[hi].src : null;
  const headRow = hi >= 0 ? rows[hi].orig : null;
  let body = rows.slice(hi + 1);

  let keep = [...Array(W).keys()];
  if (o.blanks) {
    const n = body.length;
    body = body.filter(r => !r.orig.every(blank));
    rep.blank = n - body.length + (above.length - rep.title);
    keep = keep.filter(c => !(blank(headRow ? headRow[c] : null) && body.every(r => blank(r.orig[c]))));
    rep.cols = W - keep.length;
  }

  body.forEach(r => {
    r.o = keep.map(c => r.orig[c]);
    r.val = r.o.map(v => {
      if (v == null) return null;
      if (o.trim) {
        const t = v.replace(/[\s ]+/g, " ").trim();
        if (t !== v) rep.trim++;
        v = t;
        if (PLACEHOLDER.test(v)) { rep.ph++; return null; }
      }
      return v === "" ? null : v;
    });
  });

  const seen = {};
  const cols = keep.map((c, j) => {
    let h = headRow && headRow[c] ? headRow[c].replace(/\s+/g, " ").trim() : "";
    if (!h) h = "Column " + letter(j);
    const base = h; let k = 2;
    while (seen[h.toLowerCase()]) h = base + " (" + (k++) + ")";
    seen[h.toLowerCase()] = 1;
    return { name: h, letter: letter(j), type: "text" };
  });

  let totalRows = [];
  if (o.totals) {
    const isTot = r => r.val.filter(v => v != null).slice(0, 2).some(v => typeof v === "string" && TOTAL_RE.test(v));
    totalRows = body.filter(isTot);
    body = body.filter(r => !isTot(r));
    rep.totals = totalRows.length;
  }

  if (o.types) cols.forEach((col, j) => {
    if (/(upc|ucc|scc|itf|ean|gtin|barcode|isbn)|\b(sku|zip|phone)\b/i.test(col.name.replace(/_/g, " "))) return; // codes stay exactly as written
    const vals = body.map(r => r.val[j]).filter(v => v != null);
    if (!vals.length) return;
    let dmy = false;
    for (const v of vals) { const m = v.match(/^(\d{1,2})[-/.](\d{1,2})[-/.]\d{2,4}$/); if (m && +m[1] > 12) { dmy = true; break; } }
    const nd = vals.filter(v => parseDate(v, dmy)).length;
    const nums = vals.map(parseNum).filter(Boolean);
    if (nd / vals.length >= 0.8) {
      col.type = "date";
      body.forEach(r => { const v = r.val[j]; const d = parseDate(v, dmy); if (d) { r.val[j] = d; if (isoD(d) !== v) rep.dates++; } });
    } else if (nums.length / vals.length >= 0.8) {
      const curs = nums.filter(p => p.cur);
      if (curs.length >= nums.length / 2) { col.type = "currency"; col.sym = mode(curs.map(p => p.cur)); }
      else if (nums.filter(p => p.pct).length >= nums.length / 2) col.type = "percent";
      else col.type = "number";
      col.plain = /\b(id|item|code|zip|postcode|year|no|num|number|phone|ref)\b|#/i.test(col.name.replace(/_/g, " "));
      body.forEach(r => {
        const v = r.val[j]; const p = parseNum(v); if (!p) return;
        let n = p.n;
        if (col.type === "percent" && !p.pct && Math.abs(n) > 1) n = n / 100;
        r.val[j] = n;
        if (fmt(n, col) !== v) rep.nums++;
      });
    } else if (/\b(qty|quantity|ava?i?l\w*|stock|on ?hand|units|inventory|oh)\b/i.test(col.name.replace(/_/g, " "))) {
      // A quantity column with notes in some cells ("5000+", "4000 FOB CA", "5000+ February"): the number counts,
      // the note is kept and shown next to Total qty.
      const lead = v => v.match(/^\s*(-?[\d,]+(?:\.\d+)?)\s*(\+)?\s*(.*)$/s);
      const ok = vals.filter(v => { const m = lead(v); return m && /\d/.test(m[1]); });
      if (ok.length / vals.length < 0.8) return;
      col.type = "number";
      body.forEach(r => {
        const v = r.val[j], m = v == null ? null : lead(v);
        if (!m) return;
        const n = parseFloat(m[1].replace(/,/g, "")), note = ((m[2] ? "+ " : "") + m[3]).trim();
        if (isNaN(n)) return;
        r.val[j] = n;
        if (note) (r.qtyNotes = r.qtyNotes || {})[j] = note;
        rep.nums++;
      });
    }
  });

  if (o.case) cols.forEach((col, j) => {
    const groups = new Map();
    body.forEach(r => { const v = r.val[j]; if (typeof v !== "string") return; const k = v.toLowerCase(); if (!groups.has(k)) groups.set(k, new Map()); const m = groups.get(k); m.set(v, (m.get(v) || 0) + 1); });
    const pick = new Map();
    groups.forEach((m, k) => {
      if (m.size < 2) return;
      let best = null, bs = -1;
      m.forEach((c, v) => { const nice = /^[A-Z0-9]/.test(v) && v !== v.toUpperCase() ? 5 : 0; if (c * 10 + nice > bs) { bs = c * 10 + nice; best = v; } });
      pick.set(k, best);
    });
    if (!pick.size) return;
    body.forEach(r => { const v = r.val[j]; if (typeof v !== "string") return; const b = pick.get(v.toLowerCase()); if (b && b !== v) { if (!rep.caseEx) rep.caseEx = [v, b]; r.val[j] = b; rep.cased++; } });
  });

  if (o.dupes) {
    const s = new Set(), n = body.length;
    body = body.filter(r => { const k = JSON.stringify(r.val.map(v => v instanceof Date ? +v : v)); if (s.has(k)) return false; s.add(k); return true; });
    rep.dupes = n - body.length;
  }

  body.forEach(r => { r.ch = r.val.map((v, j) => fmt(v, cols[j]) !== (r.o[j] == null ? "" : r.o[j])); });

  let defaultSort = [];
  if (o.sort) {
    const dj = cols.findIndex(c => c.type === "date");
    if (dj >= 0) defaultSort = [{ col: dj, dir: 1 }];
    else if (cols.length && cols[0].type === "text") defaultSort = [{ col: 0, dir: 1 }];
  }
  return { cols, rows: body, rep, totalRows, rawRows: aoa.length, defaultSort };
}

const OPTS = { header: true, trim: true, blanks: true, types: true, case: true, dupes: true, totals: true, sort: true };
const MIN_QTY = 300, CHUNK = 4000;
const n = x => x.toLocaleString("en-US");
// Everything is saved by the app on this Mac (~/TidySheetsData/tidy.db), keyed by path ("vendors/baz", "bans/baz", ...).
async function api(path, body) {
  const r = await fetch(path, body === undefined ? { cache: "no-store" } : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (!r.ok) throw { code: "app_" + r.status };
  return r.json();
}
function makeDb() {
  const snap = (path, v) => ({ id: path.split("/").pop(), exists: v != null, data: () => v == null ? undefined : JSON.parse(JSON.stringify(v)) });
  const docRef = path => ({
    path,
    get: async () => snap(path, (await api("/api/doc?path=" + encodeURIComponent(path))).data),
    set: async d => api("/api/doc", { path, data: d }),
    delete: async () => api("/api/doc", { path, data: null }),
    collection: c => colRef(path + "/" + c),
  });
  const colRef = path => ({
    path,
    doc: id => docRef(path + "/" + id),
    get: async () => {
      const docs = (await api("/api/col?path=" + encodeURIComponent(path))).docs.map(d => snap(path + "/" + d.id, d.data));
      return { docs, size: docs.length, empty: !docs.length };
    },
  });
  return { doc: docRef, collection: colRef };
}
const dbP = Promise.resolve(makeDb());
let sheets = [], active = 0, fileName = "", prefix = "", cur = null, hist = null, view = "kept", uploadDay = "";

/* ---------- companies ---------- */
// Each company is vendors/<key> {name, prefixes: [file-name starts that mean this company], ...}.
let vendors = [], vendor = null, lastWrite = null;
const slug = s => String(s).toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "") || "company";
const vkey = () => vendor.key;
const GENERIC = /^(inventory|inv|deals?|offers?|list|prices?|pricing|pricelist|products?|export|report|sheet|data|copy|new|file|untitled|book|stock|stocklist|catalog|items?|download|spreadsheet|workbook|availability|closeouts?|specials?|weekly|daily|jan(uary)?|feb(ruary)?|mar(ch)?|apr(il)?|may|june?|july?|aug(ust)?|sep(t|tember)?|oct(ober)?|nov(ember)?|dec(ember)?|scan|merged|clean|combined|manifest|current|excel|everything|wall)$/i;
function filePrefix(name) {
  const first = name.replace(/\.[^.]+$/, "").split(/[-_\s]+/).find(Boolean) || "";
  return /[a-z]/i.test(first) && !GENERIC.test(first) ? first.toUpperCase() : "";
}
// Companies whose name is written in the file name ("Bazaar 12-01-26 …" → The Bazaar). Short or generic names are skipped.
const flatName = t => String(t || "").toLowerCase().replace(/^the\s+/, "").replace(/\b(inc|llc|ltd|co|corp|company|distributors?|distribution|wholesale|group|trading|sales)\b/g, "").replace(/[^a-z0-9]+/g, "");
function namedInFile(name) {
  const f = String(name || "").toLowerCase().replace(/[^a-z0-9]+/g, "");
  return vendors.filter(v => { const k = flatName(v.name); return k.length >= 4 && f.includes(k); });
}
async function loadVendors() {
  const db = await dbP; if (!db) return;
  try {
    const s = await db.collection("vendors").get();
    vendors = s.docs.map(d => { const x = d.data() || {}; return { key: d.id, name: typeof x.name === "string" ? x.name : d.id, prefixes: Array.isArray(x.prefixes) ? x.prefixes : [] }; });
  } catch (e) { /* keep whatever list we had */ }
}
function renderVendorBar(mode) {
  const sel = $("#vendorSel");
  const list = vendors.slice().sort((a, b) => a.name.localeCompare(b.name));
  sel.innerHTML = (vendor ? "" : `<option value="" selected disabled>Choose the company…</option>`)
    + list.map(v => `<option value="${esc(v.key)}" ${vendor && v.key === vendor.key ? "selected" : ""}>${esc(v.name)}</option>`).join("")
    + (vendor && !list.some(v => v.key === vendor.key) ? `<option value="${esc(vendor.key)}" selected>${esc(vendor.name)}</option>` : "")
    + `<option value="__new">+ New company…</option>`
    + (vendor && list.some(v => v.key === vendor.key) ? `<option value="__rename">Rename ${esc(vendor.name)}…</option>` : "");
  $("#vendorBar").hidden = !cur;
  $("#newVendor").hidden = !mode;
  if (mode) {
    $("#newVendor").dataset.mode = mode;
    $("#newName").value = mode === "rename" ? vendor.name : (prefix ? (prefix.length <= 4 ? prefix : prefix.charAt(0) + prefix.slice(1).toLowerCase()) : "");
    $("#newSave").textContent = mode === "rename" ? "Save name" : "Save company";
    $("#newName").focus(); $("#newName").select();
  }
}
// Put back what the last upload wrote, when the person says the file belongs to a different company.
async function undoLast() {
  const w = lastWrite; lastWrite = null;
  const db = await dbP; if (!w || !db) return;
  try {
    const vref = db.doc("vendors/" + w.key);
    for (const [id, ids] of w.before) { const ref = vref.collection("seen").doc(id); if (ids) await ref.set({ ids }); else await ref.delete(); }
    if (w.metaBefore) await vref.set(w.metaBefore); else { await vref.delete(); vendors = vendors.filter(v => v.key !== w.key); }
  } catch (e) { /* best effort */ }
}
async function useVendor(v) {
  await undoLast();
  vendor = v; view = "kept";
  await loadBans(); await loadRejects(); await loadAmazon();
  hist = { status: "loading" }; show(); renderVendorBar();
  await remember(); show(); renderVendorBar();
  rememberView(); saveSession(); recordOffers();
}

/* ---------- bans ---------- */
// Banned words and brands are kept per company, in bans/<key> {vendor, words: [...]}.
let bans = [], banSaves = Promise.resolve(), banErr = "";
// Products you rejected by hand stay hidden for that company: rejects/<key> {vendor, ids: {productId: day}}.
let rejects = new Map(), rejectSaves = Promise.resolve();
/* ---------- posting to the public catalog ---------- */
// The catalog sheet gets a small Apps Script web app (settings/catalog {url, secret}); posted UPCs are kept in catalog/posted.
let catalog = null, posted = {}, postRow = null, postCat = null;
// Amazon's category path from a Keepa product, e.g. "Toys & Games > Dolls & Accessories > Dolls".
const amzCategory = p => Array.isArray(p.categoryTree) ? p.categoryTree.map(c => c && c.name).filter(Boolean).join(" > ") : "";
async function loadCatalog() {
  try {
    const db = await dbP;
    const c = await db.doc("settings/catalog").get(), p = await db.doc("catalog/posted").get();
    catalog = c.exists ? c.data() : null;
    posted = (p.exists && p.data().upcs) || {};
  } catch (e) { /* not set up yet */ }
  if (!catalog || !catalog.secret) {
    catalog = { url: (catalog && catalog.url) || "", secret: (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2) + Date.now()).replace(/-/g, "") };
    (await dbP).doc("settings/catalog").set(catalog).catch(() => {});
  }
}
const catalogReady = loadCatalog();
function catalogScript() {
  return `// Tidy Sheets → public catalog (v3). Adds products to the "Master List" sheet. Never writes our cost, vendor or stock (clients can see this sheet).
const SECRET = "${catalog.secret}";
const SHEET = "Master List";

function doPost(e) {
  const out = o => ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON);
  let d;
  try { d = JSON.parse(e.postData.contents); } catch (err) { return out({ ok: false, error: "Bad request" }); }
  if ((d.key || d.secret) !== SECRET) return out({ ok: false, error: "Wrong secret. Copy the script from Tidy Sheets again." });
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const sh = ss.getSheetByName(SHEET) || ss.getSheets()[0];
  const lock = LockService.getScriptLock();
  lock.waitLock(20000);
  try {
    let width = sh.getLastColumn(), last = sh.getLastRow();
    let head = sh.getRange(1, 1, 1, width).getValues()[0].map(h => String(h).replace(/[^A-Za-z]/g, "").toUpperCase());
    const col = name => head.indexOf(name) + 1;
    const clean = v => String(v || "").replace(/\\D/g, "").replace(/^0+/, "");
    const upcCol = col("UPC");
    // Tidy Sheets asks which UPCs are in the catalog, then sends Our cost / Vendor / Vendor stock / Last checked for them.
    if (d.action === "upcs") {
      const upcs = upcCol && last > 1 ? sh.getRange(2, upcCol, last - 1, 1).getDisplayValues().map(r => clean(r[0])).filter(Boolean) : [];
      return out({ ok: true, version: 2, upcs: upcs });
    }
    // Our cost / vendor / stock never go into this sheet: clients can see it.
    if (d.action) return out({ ok: false, error: "This sheet doesn't take " + d.action + "." });
    if (upcCol && last > 1) {
      const upcs = sh.getRange(2, upcCol, last - 1, 1).getDisplayValues().map(r => clean(r[0]));
      const i = upcs.indexOf(clean(d.upc));
      if (i >= 0) return out({ ok: false, duplicate: true, row: i + 2 });
    }
    const row = last + 1;
    if (last >= 2) {
      sh.getRange(last, 1, 1, width).copyTo(sh.getRange(row, 1, 1, width), SpreadsheetApp.CopyPasteType.PASTE_FORMAT, false);
      sh.setRowHeight(row, sh.getRowHeight(last));
    }
    const put = (name, v) => { const c = col(name); if (c && v !== undefined && v !== null && v !== "") sh.getRange(row, c).setValue(v); };
    put("BRAND", d.brand);
    if (col("PHOTO") && d.image) {
      try { sh.getRange(row, col("PHOTO")).setValue(SpreadsheetApp.newCellImage().setSourceUrl(d.image).build()); }
      catch (err) { sh.getRange(row, col("PHOTO")).setFormula('=IMAGE("' + d.image + '")'); }
    }
    put("COST", Number(d.price));
    put("MOQ", d.moq === "" ? "" : (isNaN(Number(d.moq)) ? d.moq : Number(d.moq)));
    put("EXP", d.exp);
    if (upcCol) sh.getRange(row, upcCol).setNumberFormat("@").setValue(String(d.upc));
    // Every posted row looks the same: Default font, bold, size 10, centered across and in the middle of the cell.
    sh.getRange(row, 1, 1, width).setFontFamily(null).setFontSize(10).setFontWeight("bold")
      .setHorizontalAlignment("center").setVerticalAlignment("middle");
    return out({ ok: true, row: row });
  } finally {
    lock.releaseLock();
  }
}
`;
}
async function openSetup(note) {
  await catalogReady;
  $("#catScript").value = catalogScript();
  $("#catUrl").value = catalog.url || "";
  $("#catNote").textContent = note || "";
  $("#catSetup").hidden = false;
  $("#catSetup").scrollIntoView({ behavior: "smooth", block: "start" });
}
function rowByKey(k) { return cur && cur.R.rows.find(r => keyOf(r) === k); }
// A best-by date the way the catalog writes it ("05/31/27"), or NA.
function postExp(v) {
  if (v == null || v === "") return "NA";
  const s = String(v).trim(), m = s.match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (m) return `${m[2]}/${m[3]}/${m[1].slice(2)}`;
  return /^(no|none|n\/?a)\b/i.test(s) ? "NA" : s;
}
async function openPost(k) {
  const r = rowByKey(k);
  if (!r) return;
  const R = cur.R, dj = descColumn(R), a = amzOf(r), raw = upcDigits(r.val[cur.upj]);
  const brandCol = R.cols.findIndex(c => /\bbrand\b/i.test(cname(c)));
  const ec = econ(r);
  // Filled in from the row: our cost per unit, the total qty and the best-by date (all can still be changed).
  const unitCost = cur.cj >= 0 && typeof r.val[cur.cj] === "number" ? r.val[cur.cj] : null;
  const qty = cur.units(r);
  return openPostWith({
    key: r, from: "table", title: dj >= 0 ? String(r.val[dj] || "") : "",
    info: [ec && ec.offer ? "Max offer $" + ec.maxUnit.toFixed(2) + "/unit" : unitCost != null ? "Our cost $" + unitCost.toFixed(2) : "", a && a.price ? "Amazon $" + (a.price / 100).toFixed(2) : "", a && a.asin ? a.asin : ""].filter(Boolean).join(" · "),
    brand: brandCol >= 0 && r.val[brandCol] ? String(r.val[brandCol]) : "", price: unitCost,
    moq: typeof qty === "number" && qty > 0 ? qty : null,
    exp: postExp(cur.ej >= 0 && r.val[cur.ej] != null ? fmt(r.val[cur.ej], R.cols[cur.ej]) : null),   // as shown in the table, e.g. 2027-05-31
    upc: raw });
}
// From a History lookup row: what was offered (company, day, cost, qty).
function openPostFromHistory(o) {
  const raw = upcDigits(o.upc_raw || o.upc);
  return openPostWith({ key: o, from: "history", title: o.description || "", brand: "",
    info: [`${o.vendor_name || o.vendor} · ${o.day}`, o.cost != null ? "Our cost $" + Number(o.cost).toFixed(2) : ""].filter(Boolean).join(" · "),
    price: o.cost != null ? Number(o.cost) : null, moq: o.qty > 0 ? o.qty : null, exp: "NA", upc: raw });
}
let postFrom = "table";
async function openPostWith(d) {
  await catalogReady;
  if (!catalog.url) return openSetup("Connect your catalog first. After that, the Post button sends products straight to it.");
  const r = d.key, raw = d.upc;
  postRow = r; postFrom = d.from;
  $("#pTitle").textContent = d.title;
  $("#pInfo").textContent = d.info;
  $("#pBrand").value = d.brand || "";
  $("#pPrice").value = d.price != null ? d.price.toFixed(2) : "";
  $("#pMoq").value = d.moq ? String(Math.round(d.moq)) : "";
  $("#pExp").value = d.exp || "NA";
  $("#pUpc").value = raw.length === 11 ? "0" + raw : raw;
  $("#pImg").hidden = true; $("#pImg").removeAttribute("src"); $("#pImg").dataset.url = "";
  $("#pGo").disabled = false; $("#pStatus").textContent = "";
  postCat = null;
  $("#postDlg").hidden = false;
  $("#pPrice").focus();
  // Photo and brand from Keepa (1 token).
  if (await loadKey()) {
    $("#pStatus").textContent = "Getting the photo and brand from Keepa…";
    try {
      const { j } = await keepaGet(`https://api.keepa.com/product?key=${encodeURIComponent(keepaKey)}&domain=1&history=0&code=${$("#pUpc").value}`);
      const p = j && Array.isArray(j.products) && j.products[0];
      if (postRow !== r) return;
      if (p) {
        const img = (Array.isArray(p.images) && p.images[0] && (p.images[0].l || p.images[0].m)) || String(p.imagesCSV || "").split(",")[0];
        if (img) { const url = "https://m.media-amazon.com/images/I/" + img; $("#pImg").src = url; $("#pImg").dataset.url = url; $("#pImg").hidden = false; }
        if (p.brand && !$("#pBrand").value) $("#pBrand").value = p.brand;
        postCat = { upc: $("#pUpc").value, category: amzCategory(p) };
      }
      $("#pStatus").textContent = p ? "" : "Keepa had no photo for this UPC. You can still post it.";
    } catch (e) { $("#pStatus").textContent = "Couldn't get the photo from Keepa. You can still post it."; }
  }
}
async function sendPost(e) {
  e.preventDefault();
  const price = parseFloat($("#pPrice").value.replace(/[$,\s]/g, ""));
  if (!(price > 0)) { $("#pStatus").innerHTML = `<span class="err">Type the price you want in the catalog.</span>`; $("#pPrice").focus(); return; }
  $("#pGo").disabled = true; $("#pStatus").textContent = "Posting…";
  const payload = { secret: catalog.secret, brand: $("#pBrand").value.trim(), image: $("#pImg").dataset.url || "", price, moq: $("#pMoq").value.trim(), exp: $("#pExp").value.trim() || "NA", upc: $("#pUpc").value };
  let res;
  try { res = await api("/api/catalog", { url: catalog.url, payload }); } catch (err) { res = { ok: false, error: "Couldn't reach the Tidy Sheets app. Is it still running?" }; }
  const u = normUpc(payload.upc);
  if (res.ok || res.duplicate) {
    posted[u] = { day: localDay(), row: res.row || null, price };
    (await dbP).doc("catalog/posted").set({ upcs: posted }).catch(() => {});
  }
  const refresh = () => { if (postFrom === "history") renderHistory(); else if (cur) show(); };
  if (res.ok) {
    $("#postDlg").hidden = true; refresh();
    if (postCat && normUpc(postCat.upc) === u && postCat.category) await api("/api/catalog/categories", { rows: [postCat] }).catch(() => {});
    syncCatalog(); return;
  }
  $("#pGo").disabled = false;
  $("#pStatus").innerHTML = res.duplicate ? `This UPC is already in your catalog (row ${esc(res.row)}). Marked as posted.` : `<span class="err">${esc(res.error || "Posting didn't work.")}</span>`;
  if (res.duplicate) refresh();
}

async function loadRejects() {
  rejects = new Map();
  if (!vendor) return;
  try {
    const s = await (await dbP).doc("rejects/" + vkey()).get();
    const ids = s.exists && s.data().ids;
    if (ids && typeof ids === "object") rejects = new Map(Object.entries(ids));
  } catch (e) { /* show everything */ }
}
function saveRejects() {
  const key = vkey(), name = vendor.name, ids = Object.fromEntries(rejects);
  rejectSaves = rejectSaves.then(() => dbP).then(db => db.doc("rejects/" + key).set({ vendor: name, ids }))
    .catch(() => { banErr = "Your rejected products couldn't be saved. Try again."; renderBans(); });
}
const isRejected = r => { const k = keyOf(r); return !!k && rejects.has(k); };
async function loadBans() {
  bans = []; banErr = "";
  if (!vendor) return;
  try {
    const db = await dbP; if (!db) return;
    const s = await db.doc("bans/" + vkey()).get();
    const w = s.exists && s.data().words;
    if (Array.isArray(w)) bans = w.filter(x => typeof x === "string");
  } catch (e) { banErr = `Your banned list for ${vendor.name} couldn't be loaded.`; }
}
const banRes = new Map();
const banRe = w => { if (!banRes.has(w)) banRes.set(w, new RegExp("(^|[^a-z0-9])" + w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "i")); return banRes.get(w); };
function bannedBy(r) {
  if (!bans.length) return null;
  const text = r.val.filter(v => typeof v === "string" && !/^https?:/i.test(v)).join(" | ");
  return bans.find(w => banRe(w).test(text)) || null;
}
function saveBans() {
  const key = vkey(), name = vendor.name, words = bans.slice();
  banSaves = banSaves.then(async () => {
    const db = await dbP;
    if (!db) { banErr = "Bans work for now but can't be saved unless this page is opened in Claude while signed in."; return; }
    await db.doc("bans/" + key).set({ vendor: name, words });
    banErr = "";
  }).catch(() => { banErr = "Your banned list couldn't be saved. Try again."; }).then(renderBans);
}
function renderBans() {
  $("#chips").innerHTML = bans.map((w, i) => `<span class="ban">${esc(w)}<button type="button" data-i="${i}" aria-label="Unban ${esc(w)}">×</button></span>`).join("")
    + (banErr ? `<span class="err">${esc(banErr)}</span>` : "");
}

/* ---------- Amazon check via Keepa ---------- */
// Results are cached per company in vendors/<key>/amazon/<n> {codes: {upc: [day] | [day, asin, priceCents, rank, title]}}.
const MIN_ROI = 0.40, MIN_AMZ_PRICE = 699, MAX_RANK = 350000, MIN_SOLD = 50, EST_REF_PCT = 15, EST_FBA = 350; // ROI and price floors; fallback fees in % and cents
const AMZ_CHUNK = 1500, BATCH = 20, STALE_DAYS = 7;   // Amazon results older than this are checked again on Scan
const ageDays = d => { const t = Date.parse(d); return isNaN(t) ? 0 : Math.floor((Date.parse(localDay()) - t) / 86400000); };
let amz = { chunks: [], where: new Map(), map: new Map(), dirty: new Set() }, keepaKey = null, keyLoaded = false, scanning = null;
// The UPC in a cell: its run of digits (11 digits get back their lost leading zero).
// Several UPCs with a count after each, like "022000279774(18)", are a mixed floor display: no single UPC.
// Several UPCs otherwise ("193052081049; New, 845218024970; Old") are alternatives: the first one is used.
function upcDigits(v) {
  const s = String(v == null ? "" : v), groups = s.match(/\d{8,14}/g);
  if (groups && groups.length > 1 && /\d{8,14}\s*\(\s*\d+\s*\)/.test(s)) return "";
  const d = groups ? groups[0] : s.replace(/\D/g, "");
  return d.length === 11 ? "0" + d : d;
}
// A 14-digit case code ("10023100121847": a packaging digit 1-8, then the unit's code) turns back into the unit's UPC/EAN,
// which is what Amazon lists. The check digit is worked out again for the shorter code.
function unitUpc(raw) {
  const d = String(raw || "");
  if (!/^[1-8]\d{13}$/.test(d)) return "";
  const body = d.slice(1, 13);
  let sum = 0;
  for (let i = 0; i < body.length; i++) sum += +body[body.length - 1 - i] * (i % 2 ? 1 : 3);
  const ean = body + ((10 - sum % 10) % 10);
  return ean[0] === "0" ? ean.slice(1) : ean;
}
// A saved Keepa result that means "not on Amazon": [day], or [day, null] once the unit UPC was tried as well.
const missing = e => e.length === 1 || !e[1];
// Rows without a UPC can still be found on Amazon by brand + model number (Keepa product search).
const alnum = v => String(v == null ? "" : v).toLowerCase().replace(/[^a-z0-9]/g, "");
function modelOf(r) {
  if (!cur || cur.mj < 0) return "";
  const m = String(r.val[cur.mj] == null ? "" : r.val[cur.mj]).split(/[,;/]\s*/)[0].trim();
  return /\d/.test(m) && alnum(m).length >= 4 ? m : "";
}
function modelKey(r) {
  const m = modelOf(r);
  return m ? "m:" + alnum(cur.bj >= 0 ? r.val[cur.bj] : "") + "|" + alnum(m) : "";
}
const amzKey = r => (cur.upj >= 0 ? normUpc(r.val[cur.upj]) : "") || modelKey(r);
const normUpc = v => { const d = upcDigits(v).replace(/^0+/, ""); return d.length >= 6 ? d : ""; };
// Column names compared with underscores and run-together words split, so "UPC_CD", "AV_QTY" and "UPCCodeList" are recognized.
const cname = c => String(c.name).replace(/_/g, " ").replace(/([a-z0-9])([A-Z])/g, "$1 $2").replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2");
// The product UPC column: "UPC", "Item UPC", also run-together names like "UPCCHKDIG"; never a case barcode ("CASUPC", "Case UPC").
function upcColumn(R) {
  const names = R.cols.map(cname), isCase = nm => /\b(cas|case|cases|cs|ctn|carton|inner|master|pallet)/i.test(nm);
  const pick = re => names.findIndex(nm => re.test(nm) && !isCase(nm));
  const j = [pick(/\b(upc|ean|gtin|barcode)\b/i), pick(/\b(upc|ean|gtin)/i)].find(x => x >= 0);
  return j ?? names.findIndex(nm => /\b(upc|ean|gtin|barcode)\b/i.test(nm));
}
function amzOf(r) {
  if (cur.upj < 0 && cur.mj < 0) return undefined;
  const k = amzKey(r);
  if (!k) return amz.map.size ? 0 : undefined; // no UPC and no model number: can't be matched on Amazon
  const e = amz.map.get(k);
  if (!e) return undefined;
  return missing(e) ? 0 : { via: e.length >= 12 ? e[11] : null, day: e[0], asin: e[1], price: e[2], rank: e[3], title: e[4], ref: e.length >= 7 ? e[5] : null, fba: e.length >= 7 ? e[6] : null, sold: e.length >= 8 ? e[7] : undefined, count: e.length >= 9 ? e[8] : null, drops30: e.length >= 11 ? e[9] : null, drops90: e.length >= 11 ? e[10] : null, was: e.length >= 13 ? e[12] : null };
}
// Your cost per unit: "Low Sell" first, then other cost-like columns (never retail or comparison prices).
function costColumn(R) {
  const num = R.cols.map((c, j) => j).filter(j => ["number", "currency"].includes(R.cols[j].type));
  const find = re => num.find(j => re.test(cname(R.cols[j])) && !/compar|retail|msrp|amazon|list|\borig\w*|\bwas\b|\bregular\b|\bsrp\b/i.test(cname(R.cols[j])));
  // "Sell Price" / "Offer Price" / "Asking Price" is the supplier's price to you; "Orig Cost" next to it is the old price.
  // A special price filled in for most rows ("Red Dot Special", "Promo", "Sale Price") beats the regular price next to it.
  const filled = j => j != null && R.rows.filter(r => typeof r.val[j] === "number" && r.val[j] > 0).length >= R.rows.length * 0.5 ? j : undefined;
  // A special price must be a per-unit price (not "Special Case Price").
  const base = find(/\blow ?sell\b/i) ?? filled(num.find(j => /\b(red ?dot|special|promo|promotional|sale|clearance|blowout|discount\w*|markdown)\b/i.test(cname(R.cols[j])) && !/\b(case|cs|carton|ctn|pallet|list|retail|msrp)\b/i.test(cname(R.cols[j])))) ?? find(/\b(sell|selling|offer|asking|special|deal|closeout)\s*(price|cost)\b/i) ?? find(/\bcost\b|wholesale|\bunit ?(price|cost)\b/i) ?? find(/\bprice\b/i) ?? -1;
  // A price that includes tariff, duty or delivery ("+ Tariff", "Landed") is what you really pay, when it's at least the base price.
  const extra = num.find(j => j !== base && /\b(tariff|tariffs|landed|duty|duties|delivered|freight incl\w*)\b/i.test(cname(R.cols[j])));
  if (base >= 0 && extra != null) {
    const both = R.rows.filter(r => typeof r.val[base] === "number" && typeof r.val[extra] === "number" && r.val[base] > 0);
    if (both.length && both.filter(r => r.val[extra] >= r.val[base] - 0.001).length >= both.length * 0.8) return extra;
  }
  return base;
}
// Profit and ROI for one product: Amazon price minus referral fee, FBA fee and your cost.
// How many items an Amazon listing holds ("Pack of 12"), from Keepa's number of items, else its title.
function titlePack(t) {
  const m = String(t || "").match(/\bpack of (\d{1,3})\b/i) || String(t || "").match(/\b(\d{1,3})[- ]?(pack|pk)\b/i);
  return m ? +m[1] : 0;
}
// How many items the supplier's own unit already holds ("3pk", "Pack of 2"), from its description.
function vendorPack(r) {
  const dj = descColumn(cur.R);
  return dj >= 0 ? titlePack(r.val[dj]) || 1 : 1;
}
// "12 Count" in an Amazon title, unless the supplier's description has the same count (a 120-count bottle is one bottle).
function titleCount(t, vendorText) {
  const m = String(t || "").match(/\b(\d{1,3})\s?(count|ct)\b/i);
  if (!m) return 0;
  return new RegExp("\\b" + m[1] + "\\s?(count|ct)\\b", "i").test(String(vendorText || "")) ? 0 : +m[1];
}
// Pack counts you set by hand per ASIN (the ×N link under Our cost): packs/overrides {asin: n}.
let packOverrides = {};
dbP.then(db => db.doc("packs/overrides").get()).then(s => { packOverrides = (s.exists && s.data().asins) || {}; if (cur) show(); }).catch(() => {});
// Units of the supplier's item needed for one Amazon listing: a 12-pack listing of a single tube = 12.
// Keepa's item count and the title can disagree (sellers enter it wrong), so the larger one wins.
function packMult(r, a) {
  if (a.asin && packOverrides[a.asin] > 0) return packOverrides[a.asin];
  const dj = descColumn(cur.R), vendorText = dj >= 0 ? r.val[dj] : "";
  const amazonCount = Math.max(typeof a.count === "number" && a.count > 0 ? a.count : 0, titlePack(a.title), titleCount(a.title, vendorText), 1);
  const mine = vendorPack(r);
  return amazonCount >= 2 * mine ? Math.round(amazonCount / mine) : 1;
}
// Offer mode: the supplier wants you to name a price, so instead of ROI on their cost the app shows the most you can pay
// per unit and still make MIN_ROI. On by itself for files with no price column, or with the Offer mode switch.
let offerToggle = false, offerRoi = MIN_ROI, takeAll = false;
try {
  offerToggle = localStorage.getItem("tidyOfferMode") === "1";
  const v = parseFloat(localStorage.getItem("tidyOfferRoi")); if (v >= 0) offerRoi = v;
  takeAll = localStorage.getItem("tidyTakeAll") === "1";
} catch (e) { /* defaults */ }
// Take-all lot: the supplier sells everything together, so every line counts (no 300-unit minimum) and Offer mode is on.
const offerMode = () => !!cur && (cur.cj < 0 || offerToggle || takeAll);
function econ(r) {
  const a = amzOf(r);
  if (!a || !a.price) return null;
  const mult = packMult(r, a), price = a.price / 100;
  const refPct = typeof a.ref === "number" && a.ref > 0 ? a.ref : EST_REF_PCT;
  const fba = typeof a.fba === "number" && a.fba >= 0 ? a.fba / 100 : EST_FBA / 100;
  const fees = price * refPct / 100 + fba, est = !(typeof a.ref === "number" && a.ref > 0 && typeof a.fba === "number" && a.fba >= 0);
  if (offerMode()) {
    const maxListing = (price - fees) / (1 + offerRoi);
    return { offer: true, price, mult, fees, est, maxListing, maxUnit: maxListing / mult, cost: maxListing, profit: price - fees - maxListing, roi: offerRoi };
  }
  const unit = cur.cj >= 0 && typeof r.val[cur.cj] === "number" ? r.val[cur.cj] : null, cost = unit == null ? null : unit * mult;
  const profit = cost == null ? null : price - fees - cost;
  return { price, unit, mult, cost, fees, profit, roi: cost ? profit / cost : null, est };
}
// Why an on-Amazon product doesn't make the cut, or null if it does.
function failReason(r) {
  const a = amzOf(r);
  if (!a) return null;
  if (!a.price) return "No Amazon price";
  if (a.price < MIN_AMZ_PRICE) return "Under $" + (MIN_AMZ_PRICE / 100).toFixed(2);
  if (!a.rank) return "No sales rank";
  if (a.rank > MAX_RANK) return "Rank over " + n(MAX_RANK);
  // Amazon's "bought in past month" is missing on many listings that sell well. Without it, sales are estimated from
  // Keepa's sales-rank drops; with neither, sales don't reject the product (the rank rule decides).
  if (a.sold !== undefined && !(a.sold >= MIN_SOLD)) {
    const est = salesEstimate(a);
    if (est != null && est < MIN_SOLD) return `Under ${MIN_SOLD} sales/month`;
  }
  const e = econ(r);
  if (e && e.offer) return e.maxUnit > 0 ? null : "No room for profit";
  if (e && e.roi != null && e.roi < MIN_ROI) return "ROI " + Math.round(e.roi * 100) + "%";
  return null;
}
// Monthly sales estimated from how often the sales rank dropped (each drop is roughly one sale), or null when Keepa has no count.
function salesEstimate(a) {
  const v = [a.drops30, typeof a.drops90 === "number" && a.drops90 >= 0 ? a.drops90 / 3 : null].filter(x => typeof x === "number" && x >= 0);
  return v.length ? Math.round(Math.max(...v)) : null;
}
// Best month in the past year from Amazon's "bought in past month" figure (Keepa monthlySold and its history).
const KEEPA_EPOCH_MIN = 21564000; // Keepa time is minutes since 2011-01-01
function bestMonth(p) {
  const since = Date.now() - 365 * 864e5;
  let best = typeof p.monthlySold === "number" && p.monthlySold > 0 ? p.monthlySold : 0;
  const h = Array.isArray(p.monthlySoldHistory) ? p.monthlySoldHistory : [];
  for (let i = 0; i + 1 < h.length; i += 2) if ((h[i] + KEEPA_EPOCH_MIN) * 60000 >= since && h[i + 1] > best) best = h[i + 1];
  return best;
}
function rankDrops(p, days) {
  const v = p.stats && p.stats["salesRankDrops" + days];
  return typeof v === "number" && v >= 0 ? v : -1;
}
function listingCount(p) {
  return Math.max(...[p.numberOfItems, p.packageQuantity].filter(v => typeof v === "number" && v > 0), titlePack(p.title), 1);
}
async function loadAmazon() {
  amz = { chunks: [], where: new Map(), map: new Map(), dirty: new Set() };
  const db = await dbP; if (!db || !vendor) return;
  try {
    const s = await db.doc("vendors/" + vkey()).collection("amazon").get();
    amz.chunks = s.docs.map(d => { const codes = { ...((d.data() || {}).codes || {}) }; return { id: d.id, codes, size: Object.keys(codes).length }; }).sort((a, b) => +a.id - +b.id);
    amz.chunks.forEach(c => Object.entries(c.codes).forEach(([k, v]) => { if (Array.isArray(v)) { amz.map.set(k, v); amz.where.set(k, c); } }));
  } catch (e) { /* scan will refill */ }
}
function amzPut(k, entry) {
  let c = amz.where.get(k);
  if (!c) {
    c = amz.chunks[amz.chunks.length - 1];
    if (!c || c.size >= AMZ_CHUNK) { c = { id: String(amz.chunks.length), codes: {}, size: 0 }; amz.chunks.push(c); }
    c.size++; amz.where.set(k, c);
  }
  c.codes[k] = entry; amz.map.set(k, entry); amz.dirty.add(c);
}
async function saveAmazon() {
  const db = await dbP; if (!db || !vendor) return;
  const ref = db.doc("vendors/" + vkey());
  for (const c of [...amz.dirty]) { await ref.collection("amazon").doc(c.id).set({ codes: c.codes }); amz.dirty.delete(c); }
}
async function keyDoc() { return (await dbP).doc("settings/keepa"); }
async function loadKey() {
  if (keyLoaded) return keepaKey;
  try { const ref = await keyDoc(); if (ref) { const s = await ref.get(); keepaKey = s.exists && typeof s.data().key === "string" ? s.data().key : null; } } catch (e) { /* ask again */ }
  keyLoaded = true; return keepaKey;
}
const sleep = ms => new Promise(r => setTimeout(r, ms));
async function keepaGet(url) {
  let r;
  try { r = await api("/api/keepa", { url }); } catch (e) { throw { code: "offline" }; }
  if (!r.status) throw { code: "offline" };
  let j = null;
  try { j = JSON.parse(r.body); } catch (e) { /* not JSON */ }
  return { status: r.status, j };
}
function amzStatus(html) { $("#amzStatus").innerHTML = html; }
function renderAmzBar() {
  const bar = $("#amz");
  bar.hidden = !cur || !vendor;
  if (bar.hidden) return;
  $("#scanBtn").hidden = !!scanning; $("#stopBtn").hidden = !scanning; $("#refreshBtn").hidden = true;
  if (scanning) return;
  if (cur.upj < 0) { $("#scanBtn").disabled = true; amzStatus("No UPC column in this file, so it can't be checked on Amazon."); return; }
  $("#scanBtn").disabled = false;
  const rows = cur.kept.filter(r => !bannedBy(r) && !isRejected(r)), states = rows.map(amzOf);
  const checked = states.filter(s => s !== undefined).length, on = states.filter(s => s && s.asin).length;
  const pass = rows.filter(r => { const s = amzOf(r); return s && s.asin && !failReason(r); }).length;
  $("#refreshBtn").hidden = !pass; $("#refreshBtn").textContent = `Refresh prices (${n(pass)} in Kept)`;
  const noFees = states.filter(s => s && s.asin && s.sold === undefined).length;
  amzStatus(checked
    ? `${n(checked)} of ${n(rows.length)} checked · ${n(on)} on Amazon · <b class="ok">${n(pass)} pass: $${(MIN_AMZ_PRICE / 100).toFixed(2)}+, ${offerMode() ? "" : Math.round(MIN_ROI * 100) + "%+ ROI, "}rank under ${n(MAX_RANK)}, ${MIN_SOLD}+ sold in a month</b>`
      + (noFees ? ` · press Scan to get fees and monthly sales for ${n(noFees)} products checked before` : "")
      + (offerMode() ? ` · <b>Offer mode:</b> Max offer = the most to pay per unit for ${Math.round(offerRoi * 100)}% ROI` + (cur.cj < 0 ? " (this file has no prices)" : "") : "")
      + (takeAll ? takeAllLine(rows) : "")
    : `Checks each kept product's UPC on Keepa and keeps only the ones on Amazon at ${Math.round(MIN_ROI * 100)}%+ ROI.`);
  $("#keyChange").hidden = !keepaKey;
  $("#offerSw").checked = offerMode(); $("#offerSw").disabled = cur.cj < 0 || takeAll;
  $("#offerSw").parentElement.title = cur.cj < 0 ? "This file has no prices, so Offer mode is always on" : takeAll ? "Take-all lot is on, so Offer mode is on" : `Ignore the file's prices and show the most you can pay per unit for ${Math.round(offerRoi * 100)}% ROI`;
  $("#offerRoi").value = Math.round(offerRoi * 100);
  $("#takeAllSw").checked = takeAll;
}
// The whole lot's offer: every line's units x the most to pay per unit at the ROI target. Lines not on Amazon, or with
// no room for profit, count as $0. Also shown: the part made of products that pass the price, rank and sales checks.
function takeAllLine(rows) {
  const money = v => "$" + Math.round(v).toLocaleString("en-US");
  let total = 0, passTotal = 0, units = 0, valued = 0, zero = 0, unchecked = 0;
  for (const r of rows) {
    const q = cur.units(r) || 0, a = amzOf(r);
    units += q;
    if (a === undefined) { unchecked++; continue; }
    const e = a && a.asin ? econ(r) : null;
    if (e && e.offer && e.maxUnit > 0) { total += q * e.maxUnit; valued++; if (!failReason(r)) passTotal += q * e.maxUnit; }
    else zero++;
  }
  return `<br><b class="ok">Take-all offer at ${Math.round(offerRoi * 100)}% ROI: ${money(total)}</b> for the whole lot (${n(units)} units) · ${n(valued)} products priced`
    + (zero ? ` · ${n(zero)} count as $0 (not on Amazon or no profit)` : "")
    + (unchecked ? ` · <b>${n(unchecked)} not checked yet, press Scan</b>` : "")
    + ` · only products that pass the price, rank and sales checks: ${money(passTotal)}`;
}
// What is saved for one Keepa product: [day, asin, price, rank, title, referral %, FBA fee, best month, listings, drops30, drops90].
function keepaEntry(p, today) {
  const st = p.stats || {}, curv = st.current || [];
  const pos = v => typeof v === "number" && v > 0;
  const main = [st.buyBoxPrice, curv[0], curv[10]].filter(pos);
  const price = main.length ? Math.min(...main) : (pos(curv[1]) ? curv[1] : 0);
  const ref = [p.referralFeePercentage, p.referralFeePercent].find(v => typeof v === "number" && v > 0) ?? null;
  const fba = p.fbaFees && typeof p.fbaFees.pickAndPackFee === "number" && p.fbaFees.pickAndPackFee >= 0 ? p.fbaFees.pickAndPackFee : null;
  return [today, p.asin, price, typeof curv[3] === "number" && curv[3] > 0 ? curv[3] : 0, String(p.title || "").slice(0, 200), ref, fba, bestMonth(p), listingCount(p), rankDrops(p, 30), rankDrops(p, 90)];
}
// The Amazon listing whose model / part number is this model number, among Keepa search results (null when none really matches).
function modelMatch(products, model, brand) {
  const m = alnum(model), b = alnum(brand);
  // The model number up to its last digit ("AVC010ttBK" -> "avc010"): the letters after it are usually color or region codes.
  const core = x => (alnum(x).match(/^.*\d/) || [""])[0];
  const brandOk = p => !b || alnum(p.brand).includes(b) || b.includes(alnum(p.brand)) || alnum(p.title).includes(b);
  const exact = p => [p.model, p.partNumber].some(x => alnum(x) === m) || (m.length >= 6 && alnum(p.title).includes(m));
  const close = p => core(m).length >= 5 && [p.model, p.partNumber].some(x => x && core(x) === core(m));
  const list = (products || []).filter(p => p && p.asin && brandOk(p));
  const hit = list.find(exact);
  if (hit) return { p: hit, close: false };
  const near = list.find(close);
  return near ? { p: near, close: true } : null;
}
async function scan(refreshKept) {
  if (scanning || !cur || (cur.upj < 0 && cur.mj < 0)) return;
  refreshKept = refreshKept === true;
  if (!(await loadKey())) { $("#keyForm").hidden = false; $("#keyIn").focus(); amzStatus("Paste your Keepa API key once. It's saved on this Mac."); return; }
  const todo = [], seenK = new Set(), byModel = [];
  for (const r of cur.kept) {
    if (bannedBy(r) || isRejected(r)) continue;
    const raw = cur.upj >= 0 ? upcDigits(r.val[cur.upj]) : "", k = normUpc(raw), unit = unitUpc(raw);
    if (!k) {   // no UPC: search Amazon by brand + model number, once
      const mk = modelKey(r);
      if (mk && !seenK.has(mk) && !refreshKept && !amz.map.has(mk)) { seenK.add(mk); byModel.push({ k: mk, model: modelOf(r), brand: cur.bj >= 0 ? String(r.val[cur.bj] || "").trim() : "" }); }
      continue;
    }
    if (seenK.has(k)) continue;
    seenK.add(k);
    const e = amz.map.get(k);
    // Fetched: products never checked (or saved before fees and monthly sales were stored), case codes found missing before
    // the app tried their unit UPC, and results older than STALE_DAYS (prices move: one that didn't pass may pass now).
    const stale = !!e && !refreshKept && ageDays(e[0]) >= STALE_DAYS;
    if (refreshKept ? (e && !missing(e) && !failReason(r)) : (!e || (unit && e.length === 1) || (!missing(e) && e.length < 8) || stale))
      todo.push({ k, raw, unit, r, before: e ? { price: missing(e) ? 0 : e[2], fail: missing(e) || !!failReason(r) } : null });
  }
  if (!todo.length && !byModel.length) { renderAmzBar(); amzStatus(($("#amzStatus").innerHTML) + " · all up to date"); return; }
  scanning = { stop: false }; renderAmzBar();
  const today = localDay();
  let done = 0, found = 0, tokens = null, revived = 0;
  const rechecked = todo.filter(t => t.before).length;
  try {
    for (let i = 0; i < todo.length && !scanning.stop; ) {
      const batch = todo.slice(i, i + BATCH);
      amzStatus(`Scanning on Keepa… ${n(done)} of ${n(todo.length)} · ${n(found)} on Amazon${tokens != null ? ` · ${n(tokens)} tokens left` : ""}`);
      const url = `https://api.keepa.com/product?key=${encodeURIComponent(keepaKey)}&domain=1&history=1&days=365&stats=1&code=${batch.flatMap(b => b.unit ? [b.raw, b.unit] : [b.raw]).join(",")}`;
      const { status, j } = await keepaGet(url);
      if (!j) throw { code: "unreadable", detail: "HTTP " + status };
      if (typeof j.tokensLeft === "number") tokens = j.tokensLeft;
      if (!Array.isArray(j.products)) {
        const outOfTokens = status === 429 || (typeof j.tokensLeft === "number" && j.tokensLeft <= 0);
        const detail = (j.error && (j.error.message || j.error.type)) || "HTTP " + status;
        if (!outOfTokens) throw { code: /key|auth|payment|subscription|access/i.test(detail) || status === 401 || status === 402 ? "badkey" : "keepa", detail };
        // Out of tokens: wait for Keepa to refill, then try the same batch again.
        let wait = Math.max(5000, Math.min(j.refillIn || 60000, 15 * 60000));
        while (wait > 0 && !scanning.stop) { amzStatus(`Out of Keepa tokens. Waiting ${Math.ceil(wait / 1000)}s for a refill… ${n(done)} of ${n(todo.length)} done`); await sleep(1000); wait -= 1000; }
        continue;
      }
      const hit = new Map();
      for (const p of j.products) {
        const codes = [...(p.upcList || []), ...(p.eanList || [])].map(normUpc);
        const st = p.stats || {}, curv = st.current || [];
        // The price you'd realistically sell at, erring low so ROI is never overstated: the lowest of the buy box,
        // Amazon's own offer and the cheapest FBA offer. The cheapest new offer of any kind is only a last resort (it may add shipping).
        const pos = v => typeof v === "number" && v > 0;
        const main = [st.buyBoxPrice, curv[0], curv[10]].filter(pos);
        const price = main.length ? Math.min(...main) : (pos(curv[1]) ? curv[1] : 0);
        const ref = [p.referralFeePercentage, p.referralFeePercent].find(v => typeof v === "number" && v > 0) ?? null;
        const fba = p.fbaFees && typeof p.fbaFees.pickAndPackFee === "number" && p.fbaFees.pickAndPackFee >= 0 ? p.fbaFees.pickAndPackFee : null;
        const entry = keepaEntry(p, today);
        for (const c of codes) if (!hit.has(c)) hit.set(c, entry);
      }
      if (batch.length === 1 && j.products.length && !hit.size) { const p = j.products[0]; hit.set(batch[0].k, [today, p.asin, 0, 0, String(p.title || "").slice(0, 200), null, null, bestMonth(p), listingCount(p), rankDrops(p, 30), rankDrops(p, 90)]); }
      for (const b of batch) {
        const u = !hit.get(b.k) && b.unit ? hit.get(normUpc(b.unit)) : null;   // the case code isn't on Amazon, but its unit UPC is
        const e = hit.get(b.k) || (u ? [...u.slice(0, 11), b.unit] : null);
        amzPut(b.k, e || (b.unit ? [today, null] : [today])); if (e) found++;
        // Didn't pass (or wasn't on Amazon) before, passes now: keep the old price so the row can say "price went up".
        if (e && b.before && b.before.fail && b.r && !failReason(b.r)) {
          const x = amz.map.get(b.k).slice(); while (x.length < 12) x.push(null);
          x[12] = b.before.price || -1; amzPut(b.k, x); revived++;
        }
      }
      done += batch.length; i += BATCH;
      show();
      if ((i / BATCH) % 5 === 0) await saveAmazon();
    }
    // Products listed without a UPC: one Keepa search per brand + model number (about 10 tokens each).
    for (let i = 0; i < byModel.length && !scanning.stop; ) {
      const b = byModel[i];
      amzStatus(`Searching Amazon by model number… ${n(i)} of ${n(byModel.length)} · ${n(found)} on Amazon${tokens != null ? ` · ${n(tokens)} tokens left` : ""}`);
      const term = [b.brand, b.model].filter(Boolean).join(" ");
      const { status, j } = await keepaGet(`https://api.keepa.com/search?key=${encodeURIComponent(keepaKey)}&domain=1&type=product&stats=1&page=0&term=${encodeURIComponent(term)}`);
      if (!j) throw { code: "unreadable", detail: "HTTP " + status };
      if (typeof j.tokensLeft === "number") tokens = j.tokensLeft;
      if (!Array.isArray(j.products) && !(j.searchInsight || j.asinList)) {
        const outOfTokens = status === 429 || (typeof j.tokensLeft === "number" && j.tokensLeft <= 0);
        const detail = (j.error && (j.error.message || j.error.type)) || "HTTP " + status;
        if (!outOfTokens) throw { code: /key|auth|payment|subscription|access/i.test(detail) || status === 401 || status === 402 ? "badkey" : "keepa", detail };
        let wait = Math.max(5000, Math.min(j.refillIn || 60000, 15 * 60000));
        while (wait > 0 && !scanning.stop) { amzStatus(`Out of Keepa tokens. Waiting ${Math.ceil(wait / 1000)}s for a refill… ${n(i)} of ${n(byModel.length)} model searches done`); await sleep(1000); wait -= 1000; }
        continue;
      }
      const mm = modelMatch(j.products, b.model, b.brand);
      if (mm) { const e = keepaEntry(mm.p, today); e[11] = (mm.close ? "model~:" : "model:") + b.model + " → " + (mm.p.model || mm.p.partNumber || ""); amzPut(b.k, e); found++; }
      else amzPut(b.k, [today]);
      i++;
      if (i % 10 === 0) { show(); await saveAmazon(); }
    }
    await saveAmazon();
    const stopped = scanning.stop;
    scanning = null; renderAmzBar(); show();
    if (rechecked) amzStatus($("#amzStatus").innerHTML + ` · ${n(rechecked)} re-checked (data over ${STALE_DAYS} days old)` + (revived ? ` · <b class="ok">${n(revived)} pass now</b> (tagged “price went up”)` : ""));
    if (stopped) amzStatus($("#amzStatus").innerHTML + " · stopped");
  } catch (e) {
    scanning = null;
    try { await saveAmazon(); } catch (err) { /* keep going */ }
    renderAmzBar(); show();
    const msg = e && e.code === "badkey" ? `Keepa rejected the API key (${esc(e.detail)}). Use “Change Keepa key” to fix it.`
      : e && e.code === "unreadable" ? `Keepa sent back something unexpected (${esc(e.detail)}). Try Scan again.`
      : e && e.code === "offline" ? "Couldn't reach Keepa. Check your internet connection and that the Tidy Sheets app is still running, then press Scan to continue."
      : e && e.code === "keepa" ? `Keepa returned an error: ${esc(e.detail)}. Press Scan to try again.`
      : e && e.code === "quota_exceeded" ? "The app's storage is full, so results couldn't all be saved."
      : `The scan stopped (${esc((e && (e.code || e.message)) || "unknown error")}). Press Scan to continue where it left off.`;
    amzStatus(`<span class="err">${msg}</span>`);
  }
}

/* ---------- reading the sheet ---------- */
function sortRows(R) {
  const s = R.defaultSort[0];
  if (!s) return R.rows;
  return R.rows.slice().sort((x, y) => {
    const a = x.val[s.col], b = y.val[s.col];
    if (a == null || b == null) return (a == null) - (b == null);
    const na = a instanceof Date ? +a : a, nb = b instanceof Date ? +b : b;
    if (typeof na === "number" && typeof nb === "number") return na - nb;
    return String(na).localeCompare(String(nb), undefined, { numeric: true, sensitivity: "base" });
  });
}
function qtyColumn(R) {
  const num = R.cols.map((c, j) => j).filter(j => R.cols[j].type === "number");
  const nm = j => cname(R.cols[j]);
  const notQty = /\b(so|sold|sales|order|ordered|orders|on order|po|min|moq|case|cs|inner|pack|pk|pallet|reserved|alloc|allocated|committed|incoming|backorder)\b/i;
  const find = re => num.find(j => re.test(nm(j)) && !notQty.test(nm(j)));
  // "ava?i?l…" also catches misspellings like "Avalible".
  // "Units Available" wins over "Boxes Available" / "Cases Available" when a sheet has both.
  return find(/\bunits?\b.*\b(ava?i?l\w*|in ?stock|on ?hand)\b|\b(ava?i?l\w*|in ?stock|on ?hand)\b.*\bunits?\b/i)
    ?? find(/\b(av|ava?i?l\w*)\b.*\b(qty|quantity)\b|\b(qty|quantity)\b.*\b(av|ava?i?l\w*)\b/i)  // "AV QTY", "Qty. Available"
    ?? find(/\b(ava?i?l\w*|in ?stock|on ?hand|oh|qoh|soh)\b/i)                                           // "IN STOCK", "On Hand", "TTL OH", "Cases Avalible"
    ?? find(/\b(qty|quantity)\b/i)
    ?? find(/\b(stock|units|inventory)\b/i) ?? -1;
}
// When the quantity is counted in cases ("Cases Available"), the pack-size column turns it into units.
function packColumn(R, qj) {
  if (!/\b(cases?|cs|ctns?|cartons?|boxes)\b/i.test(cname(R.cols[qj]))) return -1;
  const num = R.cols.map((c, j) => j).filter(j => j !== qj && R.cols[j].type === "number");
  const find = re => num.find(j => re.test(cname(R.cols[j])));
  return find(/\b(pack ?size|case ?pack|cs ?pk|units? per (case|cs|ctn|box)|per (case|cs|ctn|box))\b/i) ?? find(/\b(pack|pk|count|ct)\b/i) ?? -1;
}
// The column that names each product: an ID-like column whose values are (nearly) all filled and different.
function idColumn(R) {
  const ok = j => { const v = R.rows.map(r => r.val[j]).filter(x => x != null); return v.length >= R.rows.length * 0.95 && new Set(v.map(String)).size >= v.length * 0.95; };
  const js = R.cols.map((c, j) => j);
  return js.find(j => /\b(id|sku|item|product ?(no|number|#)|part)\b|#/i.test(cname(R.cols[j])) && ok(j))
    ?? js.find(j => /\b(upc|ean|gtin|barcode|code)\b/i.test(cname(R.cols[j])) && ok(j))
    ?? js.find(j => R.cols[j].type === "text" && ok(j)) ?? -1;
}
// What a product is remembered by (seen, rejected, posted): its ID, or its UPC when the ID cell is empty or there is no ID column.
const keyOf = r => {
  const id = cur.idj >= 0 && r.val[cur.idj] != null ? String(r.val[cur.idj] instanceof Date ? isoD(r.val[cur.idj]) : r.val[cur.idj]).trim().toUpperCase() : "";
  if (id) return id;
  const u = cur.upj >= 0 ? normUpc(r.val[cur.upj]) : "";
  return u ? "UPC:" + u : null;
};
const localDay = () => { const d = new Date(); return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10); };
const niceDate = iso => { try { return new Date(iso).toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" }); } catch (e) { return iso; } };

// Some vendors list the same UPC more than once (different lots or IDs). Keep one row per UPC: a listing with
// enough stock first, then the lowest cost, then the most stock. The others are kept on the row for the ×2 tag.
function mergeSameUpc(R, upj, units, cj) {
  if (upj < 0) return 0;
  const groups = new Map(), order = [];
  for (const r of R.rows) {
    const k = normUpc(r.val[upj]);
    if (!k) { order.push(r); continue; }
    if (groups.has(k)) groups.get(k).push(r); else { groups.set(k, [r]); order.push(k); }
  }
  const qty = r => units(r) ?? -1;
  const cost = r => cj >= 0 && typeof r.val[cj] === "number" ? r.val[cj] : Infinity;
  let merged = 0;
  R.rows = order.map(x => {
    if (typeof x !== "string") return x;
    const g = groups.get(x);
    if (g.length === 1) return g[0];
    // Same price everywhere: the same offer from several warehouses, so the quantities add up.
    if (g.every(r => Math.abs(cost(r) - cost(g[0])) < 0.005 || cost(r) === cost(g[0]))) {
      const best = g[0], parts = g.map(r => ({ r, qty: qty(r) }));
      const qtyCols = R.cols.map((c, j) => j).filter(j => R.cols[j].type === "number" && /\b(ava?i?l\w*|in ?stock|on ?hand|units|cases|qty|quantity)\b/i.test(cname(R.cols[j])) && !/\b(case ?pack|pack|per|pallet|pl)\b/i.test(cname(R.cols[j])));
      const sums = qtyCols.map(j => g.reduce((t, r) => t + (typeof r.val[j] === "number" ? r.val[j] : 0), 0));
      best.parts = parts.map(p => ({ val: p.r.val.slice(), qty: p.qty }));
      qtyCols.forEach((j, i) => { best.val[j] = sums[i]; });
      best.summed = true;
      best.others = g.slice(1);
      merged += best.others.length;
      return best;
    }
    const best = g.slice().sort((a, b) => (qty(b) >= MIN_QTY) - (qty(a) >= MIN_QTY) || cost(a) - cost(b) || qty(b) - qty(a))[0];
    best.others = g.filter(r => r !== best);
    merged += best.others.length;
    return best;
  });
  return merged;
}
// Some suppliers list a product once with its prices ("Kind Words Matte Lip Liner  $16.00  $6.00") and its shades
// underneath with only a UPC and quantity. Each shade gets the product's prices and name; the product line and
// category rows ("LIPS") are not products themselves.
function fillFamilies(R, upj, qj, cj) {
  if (upj < 0 || cj < 0) return 0;
  const text = R.cols.map((c, j) => j).filter(j => j !== upj && R.cols[j].type === "text");
  const dj = text.find(j => /\b(desc\w*|title|product|item name|name)\b/i.test(cname(R.cols[j]))) ?? text[0] ?? -1;
  const nums = R.cols.map((c, j) => j).filter(j => j !== upj && ["number", "currency", "percent"].includes(R.cols[j].type));
  let fam = null, filled = 0;
  const drop = new Set();
  for (const r of R.rows) {
    if (!normUpc(r.val[upj])) {
      const has = nums.filter(j => typeof r.val[j] === "number");
      const label = dj >= 0 && r.val[dj] != null ? String(r.val[dj]) : "";
      if (label && has.includes(cj) && (qj < 0 || r.val[qj] == null)) fam = { r, label, has }; // a product line: prices but no quantity
      else if (!has.length && r.val.filter(v => v != null && v !== "").length <= 1) { fam = null; drop.add(r); } // a category row like "LIPS"
      continue;
    }
    if (!fam) continue;
    if (r.val[cj] != null) { fam = null; continue; }                   // a product with its own price: the line has ended
    const missing = fam.has.filter(j => r.val[j] == null);
    missing.forEach(j => { r.val[j] = fam.r.val[j]; });
    if (dj >= 0) {
      const d = r.val[dj] == null ? "" : String(r.val[dj]);
      if (!d.toLowerCase().includes(fam.label.toLowerCase().slice(0, 14))) r.val[dj] = fam.label + (d ? " – " + d : "");
    }
    fam.used = true; drop.add(fam.r); filled++;
  }
  if (drop.size) R.rows = R.rows.filter(r => !drop.has(r));
  return filled;
}
function compute() {
  const R = organize(sheets[active].aoa, OPTS);
  const upj = upcColumn(R), qj = qtyColumn(R), cj = costColumn(R), pj = qj >= 0 ? packColumn(R, qj) : -1;
  const families = fillFamilies(R, upj, qj, cj);
  // Units in stock: the quantity, times the pack size when the quantity is in cases.
  const units = r => qj < 0 || typeof r.val[qj] !== "number" ? null
    : pj >= 0 && typeof r.val[pj] === "number" && r.val[pj] > 0 ? r.val[qj] * r.val[pj] : r.val[qj];
  const merged = mergeSameUpc(R, upj, units, cj);
  const all = sortRows(R);
  const low = r => !(units(r) >= MIN_QTY);
  const everything = qj < 0 || takeAll;   // a take-all lot keeps every line, whatever its quantity
  cur = { R, qj, pj, units, merged, families, kept: everything ? all : all.filter(r => !low(r)), rejected: everything ? [] : all.filter(low) };
  cur.idj = idColumn(R);
  cur.upj = upj;
  cur.cj = cj;
  // The supplier's expiration date ("EXP", "Best By", "BIUB"), shown in place of the sales rank.
  const isFlag = j => { const v = R.rows.map(r => r.val[j]).filter(x => x != null && x !== ""); return v.length > 0 && v.every(x => /^(true|false|yes|no|y|n|0|1)$/i.test(String(x).trim())); };
  const expCols = R.cols.map((c, j) => j).filter(j => /\b(exp|expir\w*|exp dt|best ?by|best before|best if used( by)?|bbd|biub|used? by|sell by)\b/i.test(cname(R.cols[j])) && !isFlag(j));
  cur.ej = expCols.find(j => R.cols[j].type === "date") ?? expCols[0] ?? -1;   // "Best By Item" (True/False) is a flag, not the date
  // A manufacturer model / part number (never the supplier's own SKU) and the brand, for products listed without a UPC.
  cur.mj = R.cols.findIndex(c => /\b(model|mpn|mfr ?part|part ?(no|number|#))\b/i.test(cname(c)) || /^part ?#$/i.test(String(c.name).trim()));
  cur.bj = R.cols.findIndex(c => /\b(brand|mfg|manufacturer|mfr|make)\b/i.test(cname(c)) && !/\b(part|model)\b/i.test(cname(c)));
}

/* ---------- remembering products ---------- */
async function remember() {
  const db = await dbP;
  if (!db) { hist = { status: "off" }; return; }
  if (!vendor) { hist = { status: "pick" }; return; }
  if (cur.idj < 0 && cur.upj < 0) { hist = { status: "noid" }; return; }
  try {
    const vref = db.doc("vendors/" + vkey());
    const [vs, cs] = await Promise.all([vref.get(), vref.collection("seen").get()]);
    const meta = vs.exists ? vs.data() : null;
    const chunks = cs.docs.map(d => { const ids = { ...((d.data() || {}).ids || {}) }; return { id: d.id, ids, size: Object.keys(ids).length }; }).sort((a, b) => +a.id - +b.id);
    const seen = new Set(); chunks.forEach(c => Object.keys(c.ids).forEach(k => seen.add(k)));
    const fresh = [...new Set(cur.kept.filter(r => !bannedBy(r)).map(keyOf).filter(k => k && !seen.has(k)))];
    hist = { status: "ready", first: !meta || !meta.uploads, last: meta && meta.lastUpload, fresh: new Set(fresh) };
    view = !hist.first && fresh.length ? "new" : "kept";
    show();
    // Save what was just shown so it isn't new next time, keeping a copy so a wrong company can be undone.
    const today = localDay(), dirty = new Set(), before = new Map();
    let last = chunks[chunks.length - 1];
    for (const k of fresh) {
      if (!last || last.size >= CHUNK) { last = { id: String(chunks.length), ids: {}, size: 0 }; chunks.push(last); before.set(last.id, null); }
      if (!before.has(last.id)) before.set(last.id, { ...last.ids });
      last.ids[k] = today; last.size++; dirty.add(last);
    }
    for (const c of dirty) await vref.collection("seen").doc(c.id).set({ ids: c.ids });
    const prefixes = [...new Set([...((meta && meta.prefixes) || []), ...(prefix ? [prefix] : [])])];
    const next = { ...(meta || {}), name: vendor.name, prefixes, idColumn: cur.idj >= 0 ? cur.R.cols[cur.idj].name : "UPC", uploads: ((meta && meta.uploads) || 0) + 1, lastUpload: new Date().toISOString(), lastFile: fileName, products: seen.size + fresh.length };
    await vref.set(next);
    lastWrite = { key: vkey(), before, metaBefore: meta };
    vendors = vendors.filter(v => v.key !== vkey()).concat({ key: vkey(), name: vendor.name, prefixes });
    if (prefix) for (const o of vendors.filter(v => v.key !== vkey() && v.prefixes.includes(prefix))) {
      const oref = db.doc("vendors/" + o.key), os = await oref.get();
      if (os.exists) await oref.set({ ...os.data(), prefixes: (os.data().prefixes || []).filter(x => x !== prefix) });
      o.prefixes = o.prefixes.filter(x => x !== prefix);
    }
  } catch (e) {
    hist = { status: "error", code: e && e.code };
  }
}

/* ---------- page ---------- */
function show() {
  const { R, qj, rejected } = cur;
  const why = new Map(); cur.kept.forEach(r => { const w = bannedBy(r); if (w) why.set(r, w); });
  const mine = cur.kept.filter(r => !why.has(r) && isRejected(r));
  const keptAll = cur.kept.filter(r => !why.has(r) && !isRejected(r)), banned = cur.kept.filter(r => why.has(r));
  const onOrUnchecked = keptAll.filter(r => amzOf(r) !== 0), notOn = keptAll.filter(r => amzOf(r) === 0);
  const failWhy = new Map(); onOrUnchecked.forEach(r => { const w = failReason(r); if (w) failWhy.set(r, w); });
  const rank = e => !e ? -1e9 : e.offer ? e.profit : (e.roi ?? -1e9); // offer mode: biggest profit first
  const byRoi = rows => rows.slice().sort((x, y) => rank(econ(y)) - rank(econ(x)));
  const kept = byRoi(onOrUnchecked.filter(r => !failWhy.has(r))), low = byRoi(onOrUnchecked.filter(r => failWhy.has(r)));
  const isNew = r => hist && hist.status === "ready" && !hist.first && hist.fresh.has(keyOf(r));
  const freshRows = kept.filter(isNew);
  if (view === "new" && !freshRows.length) view = "kept";
  if (view === "rejected" && !rejected.length) view = "kept";
  if (view === "banned" && !banned.length) view = "kept";
  if (view === "noamz" && !notOn.length) view = "kept";
  if (view === "low" && !low.length) view = "kept";
  if (view === "mine" && !mine.length) view = "kept";
  let rows = view === "new" ? freshRows : view === "rejected" ? rejected : view === "banned" ? banned : view === "noamz" ? notOn : view === "low" ? low : view === "mine" ? mine : [...freshRows, ...kept.filter(r => !isNew(r))];
  $("#bans").hidden = !vendor;
  if (vendor) { $("#banLbl").textContent = `Ban a word or brand from ${vendor.name}`; renderBans(); }
  renderAmzBar();
  const LIMIT = 2000, shown = rows.slice(0, LIMIT);
  $("#drop").hidden = true; $("#topBtn").hidden = false; $("#result").hidden = false; $("#info").hidden = false; $("#vendorBar").hidden = false;

  const vn = vendor ? `<b>${esc(vendor.name)}</b>` : "";
  let note = "";
  if (hist && hist.status === "pick") note = `<b>Which company sent this file?</b> Choose it at the top, or add it as a new company. Its bans and the products you've already seen will be used.`;
  else if (!hist || hist.status === "loading") note = `Checking what you've already seen from ${vn}…`;
  else if (hist.status === "ready" && hist.first) note = `First file from ${vn}. Its products are saved, so next time only the new ones will be marked.`;
  else if (hist.status === "ready" && !hist.fresh.size) note = `Nothing new from ${vn} since your last upload on ${esc(niceDate(hist.last))}.`;
  else if (hist.status === "ready") note = `<b class="ok">${n(freshRows.length)} new</b> from ${vn} since your last upload on ${esc(niceDate(hist.last))}`
    + (freshRows.length !== hist.fresh.size ? ` (${n(hist.fresh.size)} new in the file, ${n(hist.fresh.size - freshRows.length)} didn't pass your rules).` : ".");
  else if (hist.status === "noid") note = `Couldn't find a product ID column, so new products can't be tracked for this file.`;
  else if (hist.status === "off") note = `New-product tracking works when this page is opened in Claude while signed in.`;
  else note = `<span class="err">Couldn't load or save what you've seen from ${vn}.</span> Upload the file again to retry.`;

  // The file name mentions another company than the one chosen: say so, with a one-click switch.
  const others = vendor ? namedInFile(fileName).filter(v => v.key !== vendor.key) : [];
  if (others.length && !namedInFile(fileName).some(v => v.key === vendor.key))
    note = `<span class="err"><b>Check the company:</b> the file name says “${esc(others[0].name)}”, but this is saved under ${vn}.</span> `
      + `<button class="btn sm" type="button" data-switch="${esc(others[0].key)}">Switch to ${esc(others[0].name)}</button><br>` + note;
  const tab = (k, label, count) => `<button class="vtab" type="button" data-view="${k}" aria-pressed="${view === k}">${label} <span>${n(count)}</span></button>`;
  $("#info").innerHTML = `<div class="note">${note}</div>`
    + `<div class="views">${freshRows.length ? tab("new", "New", freshRows.length) : ""}${tab("kept", qj < 0 ? "All products" : "Kept", kept.length)}${rejected.length ? tab("rejected", "Under " + MIN_QTY, rejected.length) : ""}${banned.length ? tab("banned", "Banned", banned.length) : ""}${low.length ? tab("low", "Didn't pass", low.length) : ""}${notOn.length ? tab("noamz", "Not on Amazon", notOn.length) : ""}${mine.length ? tab("mine", "You rejected", mine.length) : ""}`
    + `<span class="fname">${esc(fileName)}${cur.merged ? ` · ${n(cur.merged)} repeat listings combined` : ""}${cur.families ? ` · ${n(cur.families)} shades given their product's price` : ""}${qj < 0 ? " · no quantity column found, nothing rejected" : (cur.pj >= 0 ? ` · under ${MIN_QTY} units (“${esc(R.cols[qj].name)}” × “${esc(R.cols[cur.pj].name)}”) is rejected` : ` · under ${MIN_QTY} in “${esc(R.cols[qj].name)}” is rejected`)}</span></div>`;

  $("#tabs").hidden = sheets.length < 2;
  $("#tabs").innerHTML = sheets.map((s, i) => `<button class="tab" role="tab" type="button" data-i="${i}" aria-selected="${i === active}">${esc(s.name)}</button>`).join("");
  if (!R.cols.length) { $("#sheet").innerHTML = `<div class="more">This sheet is empty.</div>`; return; }
  const cls = t => ["number", "currency", "percent"].includes(t) ? "n" : t === "date" ? "d" : "";
  const badge = view === "kept" && freshRows.length, reason = view === "banned" || view === "low";
  const act = (cur.idj >= 0 || cur.upj >= 0) && ["kept", "new", "low", "noamz", "mine"].includes(view);
  const postBtn = r => {
    if (!(view === "kept" || view === "new") || cur.upj < 0) return "";
    const u = normUpc(r.val[cur.upj]);
    if (!u) return "";
    const done = posted[u];
    return done ? `<span class="pill posted" title="Posted ${esc(done.day || "")}${done.row ? ", row " + done.row : ""}">Posted ✓</span>`
      : `<button class="rowbtn post" type="button" data-post="${esc(keyOf(r))}">Post</button>`;
  };
  const actTd = r => { const k = keyOf(r); return !k ? "<td></td>" : view === "mine"
    ? `<td><button class="rowbtn" type="button" data-undo="${esc(k)}">Undo</button></td>`
    : `<td class="nw"><button class="rowbtn rej" type="button" data-rej="${esc(k)}" title="Hide this product from ${esc(vendor ? vendor.name : "this company")} for good">Reject</button>${postBtn(r)}</td>`; };
  const reasonOf = r => view === "banned" ? why.get(r) : failWhy.get(r);
  const amzCols = (view === "kept" || view === "new" || view === "low") && rows.some(r => amzOf(r));
  const money = c => c ? "$" + (c / 100).toFixed(2) : "";
  const usd = v => v == null ? "" : (v < 0 ? "-$" : "$") + Math.abs(v).toFixed(2);
  const amzTd = r => {
    const a = amzOf(r);
    if (!a) return `<td class="more">${a === undefined ? "not checked" : ""}</td><td></td><td></td><td></td><td></td><td></td><td></td>`;
    const e = econ(r), star = e && e.est ? `<span title="Estimated fees: ${EST_REF_PCT}% + $${(EST_FBA / 100).toFixed(2)}">*</span>` : "";
    return `<td class="nw"><a href="https://www.amazon.com/dp/${esc(a.asin)}" target="_blank" rel="noopener" title="${esc(a.title)}${a.rank ? " · Sales rank " + n(a.rank) : ""}">${esc(a.asin)}</a>${a.was ? `<span class="sub ok" title="Didn't pass at the last check; passes now">${a.was > 0 ? "price went up (was $" + (a.was / 100).toFixed(2) + ")" : "now on Amazon"}</span>` : ""}${a.via && /^model~?:/.test(String(a.via)) ? `<span class="sub${String(a.via).startsWith("model~") ? " warn" : ""}" title="No UPC in the file: found on Amazon by brand + model number (${esc(String(a.via).replace(/^model~?:/, ""))}). Check it's the same item.">${String(a.via).startsWith("model~") ? "close model match, check" : "matched by model #"}</span>` : a.via ? `<span class="sub" title="The supplier's UPC is a case code; Amazon lists the single unit as ${esc(a.via)}">unit UPC ${esc(a.via)}</span>` : ""}</td><td class="n" title="Lowest of buy box, Amazon and FBA offers, checked ${esc(a.day || "")}">${money(a.price)}</td>`
      + (e && e.offer
        ? `<td class="n" title="Pay at most this per unit to make ${Math.round(offerRoi * 100)}% ROI (${usd(e.maxListing)} for the whole Amazon listing)"><b>${usd(e.maxUnit)}</b><span class="sub">per unit</span><button class="sub packbtn" type="button" data-pack="${esc(a.asin)}" data-mult="${e.mult}" title="Units of this item in one Amazon listing. Click to correct it.">${e.mult > 1 ? `listing = ${e.mult} units` : "×1"}${packOverrides[a.asin] ? " ✎" : ""}</button></td>`
        : `<td class="n">${e && e.cost != null ? usd(e.cost) + `<button class="sub packbtn" type="button" data-pack="${esc(a.asin)}" data-mult="${e.mult}" title="Units of this item in one Amazon listing. Click to correct it.">${e.mult > 1 ? `${e.mult} × ${usd(e.unit)}` : "×1"}${packOverrides[a.asin] ? " ✎" : ""}</button>` : cur.cj >= 0 && typeof r.val[cur.cj] === "number" ? usd(r.val[cur.cj]) : ""}</td>`)
      + `<td class="n"${e ? ` title="Amazon fees ${usd(e.fees)}${e.est ? " (estimated)" : ""}"` : ""}>${e ? usd(e.profit) + star : ""}</td>`
      + `<td class="n"><b class="${e && e.roi != null && e.roi >= MIN_ROI ? "ok" : "rej"}">${e && e.roi != null ? Math.round(e.roi * 100) + "%" : ""}</b>${e && !e.offer && e.roi >= 3 ? `<span class="sub warn" title="ROI this high is usually a pack-size mix-up. Check the Amazon listing and fix the count under Our cost.">check pack</span>` : ""}</td><td class="d" title="${a.rank ? "Sales rank " + n(a.rank) : "No sales rank"}">${cur.ej >= 0 && r.val[cur.ej] != null ? esc(fmt(r.val[cur.ej], R.cols[cur.ej])) : ""}</td>${(() => {
        if (a.sold === undefined) return `<td class="n"></td>`;
        if (a.sold) return `<td class="n">${n(a.sold)}+</td>`;
        const est = salesEstimate(a);
        return est != null ? `<td class="n" title="Amazon shows no 'bought in past month'; estimated from Keepa sales-rank drops">~${n(est)}/mo <span class="sub">est.</span></td>`
          : `<td class="n" title="Amazon shows no 'bought in past month' and Keepa has no rank-drop count; the sales rank decides">no data</td>`;
      })()}`;
  };
  const dupTag = r => {
    if (r.summed) {
      // The column that tells the copies apart, e.g. the warehouse.
      const dj = R.cols.findIndex((c, j) => c.type === "text" && new Set(r.parts.map(p => p.val[j])).size > 1);
      const where = p => dj >= 0 && p.val[dj] != null ? String(p.val[dj]) : "";
      const lines = r.parts.map(p => [where(p), p.qty >= 0 ? n(p.qty) + " units" : ""].filter(Boolean).join(": "));
      return ` <span class="pill dup" title="Listed ${r.parts.length} times at the same price, so the quantities are added up: ${esc(lines.join("; "))}">×${r.parts.length} added</span>`;
    }
    const line = x => [keyOf(x), cur.units(x) != null ? n(cur.units(x)) + " units" : "", cur.cj >= 0 && typeof x.val[cur.cj] === "number" ? "$" + x.val[cur.cj].toFixed(2) : ""].filter(Boolean).join(" · ");
    return ` <span class="pill dup" title="Listed ${r.others.length + 1} times in this file. Showing ${esc(line(r))}. Also: ${esc(r.others.map(line).join("; "))}">×${r.others.length + 1}</span>`;
  };
  const pics = (sheets[active] && sheets[active].images) || {}, hasPics = Object.keys(pics).length > 0;
  // A photo/image column with no real pictures in it ("No photo", blanks) is hidden; real pictures show in the Photo column.
  const emptyPicCol = j => /\b(image|images|photo|photos|picture|pic|img)\b/i.test(cname(R.cols[j])) && R.rows.filter(r => typeof r.val[j] === "string" && /^https?:\/\//i.test(r.val[j])).length <= R.rows.length * 0.1;
  const photoTd = r => `<td class="ph">${pics[r.src] ? `<img src="${pics[r.src]}" alt="">` : ""}</td>`;
  const cellHtml = (v, j) => {
    if (typeof v === "string" && /^https?:\/\/\S+$/i.test(v)) {
      let host = "link";
      try { host = new URL(v).hostname.replace(/^www\./, ""); } catch (e) { /* keep "link" */ }
      return `<a href="${esc(v)}" target="_blank" rel="noopener">${esc(host)}</a>`;
    }
    return esc(fmt(v, R.cols[j]));
  };
  // Total qty (units the 300 rule uses) always sits right after the UPC; the quantity column itself is hidden unless it counts cases.
  const QTY = -1, showQty = cur.qj >= 0;
  const shownCols = R.cols.map((c, j) => j).filter(j => j !== cur.upj && !(j === cur.idj && cur.upj >= 0 && /\b(id|sku|item|product ?(no|number|#)|part|code)\b|#/i.test(cname(R.cols[j]))) && !emptyPicCol(j) && !(showQty && j === cur.qj && cur.pj < 0) && !(amzCols && j === cur.ej));
  if (showQty) shownCols.unshift(QTY);
  if (cur.upj >= 0) shownCols.unshift(cur.upj);
  // Assortments (several products under one listing) get a red ASSORTED tag in the first column, so they aren't bought as one item by mistake.
  const ASST = /\b(asst|asstd|asst'd|assorted|assortment|assortments|assort)\b|\d+\s*-?\s*asst/i;
  const asstOf = r => r.val.some(v => typeof v === "string" && !/^https?:\/\//i.test(v) && ASST.test(v));
  const asstCol = shown.some(asstOf);
  const asstTd = r => `<td class="nw">${asstOf(r) ? '<span class="pill asst" title="Assortment: several different items or styles under one listing. Check which ones you get before buying.">ASSORTED</span>' : ""}</td>`;
  const keepScroll = $("#sheet").scrollTop;
  $("#sheet").innerHTML = `<table><thead><tr>${asstCol ? "<th></th>" : ""}${act ? "<th></th>" : ""}${hasPics ? "<th>Photo</th>" : ""}${badge ? "<th></th>" : ""}${reason ? `<th>${view === "banned" ? "Banned for" : "Why"}</th>` : ""}${amzCols ? "<th>ASIN</th><th>Amazon price</th><th>" + (offerMode() ? "Max offer" : "Our cost") + "</th><th>Profit</th><th>ROI</th><th>Best by</th><th title='Most bought in one month, past 12 months'>Best month</th>" : ""}${shownCols.map(j => j === QTY ? "<th>Total qty</th>" : `<th>${esc(R.cols[j].name)}</th>`).join("")}</tr></thead><tbody>${shown.map(r =>
    `<tr>${asstCol ? asstTd(r) : ""}${act ? actTd(r) : ""}${hasPics ? photoTd(r) : ""}${badge ? `<td>${isNew(r) ? '<span class="pill">NEW</span>' : ""}</td>` : ""}${reason ? `<td><span class="pill bad">${esc(reasonOf(r))}</span></td>` : ""}${amzCols ? amzTd(r) : ""}${shownCols.map(j => j === QTY ? [cur.units(r), QTY] : [r.val[j], j]).map(([v, j]) => j === QTY ? `<td class="n"><b>${v == null ? "" : n(v)}</b>${r.qtyNotes && r.qtyNotes[cur.qj] ? `<span class="sub">${esc(r.qtyNotes[cur.qj])}</span>` : ""}</td>` : `<td class="${typeof v === "string" ? (/\s/.test(v) ? (v.length > 24 ? "w" : "") : (v.length <= 20 ? "nw" : "")) : cls(R.cols[j].type)}">${cellHtml(v, j)}${j === cur.upj && r.others ? dupTag(r) : ""}</td>`).join("")}</tr>`).join("")}</tbody>${view === "kept" && R.totalRows.length ? `<tfoot>${R.totalRows.map(r => `<tr>${asstCol ? "<td></td>" : ""}${act ? "<td></td>" : ""}${hasPics ? "<td></td>" : ""}${badge ? "<td></td>" : ""}${amzCols ? "<td></td><td></td><td></td><td></td><td></td><td></td><td></td>" : ""}${shownCols.map(j => j === QTY ? "<td></td>" : `<td>${esc(r.val[j] ?? "")}</td>`).join("")}</tr>`).join("")}</tfoot>` : ""}</table>${rows.length > LIMIT ? `<div class="more">Showing the first ${n(LIMIT)} of ${n(rows.length)} rows.</div>` : ""}`;
  $("#sheet").scrollTop = keepScroll;
}

// Product pictures that float over a sheet (Excel drawings), keyed by the sheet row they sit on (1 = first row read).
function sheetPictures(buf, wb) {
  const out = {}, REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships";
  let zip;
  try { zip = XLSX.CFB.read(new Uint8Array(buf), { type: "array" }); } catch (e) { return out; }
  const at = new Map(zip.FullPaths.map((p, i) => [p.replace(/^Root Entry\//, "").toLowerCase(), i]));
  const bytes = p => { const i = at.get(p.toLowerCase()), c = i == null ? null : zip.FileIndex[i].content; return c ? (c instanceof Uint8Array ? c : new Uint8Array(c)) : null; };
  const xml = p => { const b = bytes(p); return b ? new DOMParser().parseFromString(new TextDecoder().decode(b), "application/xml") : null; };
  const rels = p => {
    const d = xml(p.replace(/([^/]+)$/, "_rels/$1.rels")), m = {};
    if (d) for (const r of d.getElementsByTagNameNS("*", "Relationship")) m[r.getAttribute("Id")] = { target: r.getAttribute("Target") || "", type: r.getAttribute("Type") || "" };
    return m;
  };
  const resolve = (base, t) => {
    if (t.startsWith("/")) return t.slice(1);
    const parts = base.split("/"); parts.pop();
    for (const seg of t.split("/")) { if (seg === "..") parts.pop(); else if (seg && seg !== ".") parts.push(seg); }
    return parts.join("/");
  };
  const b64 = u8 => { let s = ""; for (let i = 0; i < u8.length; i += 0x8000) s += String.fromCharCode.apply(null, u8.subarray(i, i + 0x8000)); return btoa(s); };
  const TYPES = { jpg: "image/jpeg", jpeg: "image/jpeg", png: "image/png", gif: "image/gif", webp: "image/webp" };
  try {
    const book = xml("xl/workbook.xml"), bookRels = rels("xl/workbook.xml");
    if (!book) return out;
    for (const sh of book.getElementsByTagNameNS("*", "sheet")) {
      const name = sh.getAttribute("name"), rel = bookRels[sh.getAttributeNS(REL, "id") || sh.getAttribute("r:id")];
      if (!rel || !wb.Sheets[name]) continue;
      const sheetPath = resolve("xl/workbook.xml", rel.target), ref = wb.Sheets[name]["!ref"];
      const start = ref ? XLSX.utils.decode_range(ref).s.r : 0, found = {};
      for (const d of Object.values(rels(sheetPath)).filter(x => /\/drawing$/.test(x.type))) {
        const dPath = resolve(sheetPath, d.target), dRels = rels(dPath), doc = xml(dPath);
        if (!doc) continue;
        for (const kind of ["oneCellAnchor", "twoCellAnchor"]) for (const a of doc.getElementsByTagNameNS("*", kind)) {
          const from = a.getElementsByTagNameNS("*", "from")[0], blip = a.getElementsByTagNameNS("*", "blip")[0];
          const rowEl = from && from.getElementsByTagNameNS("*", "row")[0];
          if (!rowEl || !blip) continue;
          const media = dRels[blip.getAttributeNS(REL, "embed") || blip.getAttribute("r:embed")];
          if (!media) continue;
          const mPath = resolve(dPath, media.target), type = TYPES[mPath.split(".").pop().toLowerCase()], b = type && bytes(mPath);
          const row = +rowEl.textContent - start + 1;
          if (b && !found[row]) found[row] = "data:" + type + ";base64," + b64(b);
        }
      }
      if (Object.keys(found).length) out[name] = found;
    }
  } catch (e) { /* show the sheet without pictures */ }
  return out;
}

/* ---------- PDF price lists ---------- */
// pdf.js is loaded only when a PDF is opened.
const PDFJS = "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/";
let pdfjsP = null;
function loadPdfJs() {
  return pdfjsP ||= new Promise((ok, bad) => {
    const sc = document.createElement("script");
    sc.src = PDFJS + "pdf.min.js";
    sc.onload = () => { const lib = window.pdfjsLib; if (!lib) { pdfjsP = null; return bad(new Error("pdfjs")); } lib.GlobalWorkerOptions.workerSrc = PDFJS + "pdf.worker.min.js"; ok(lib); };
    sc.onerror = () => { pdfjsP = null; sc.remove(); bad(new Error("pdfjs")); };
    document.head.appendChild(sc);
  });
}
function busy(text) { const b = $("#busy"); b.hidden = !text; b.textContent = text || ""; }
// Turns the text of a PDF price list into rows and columns.
// pages: [{ items: [{ s, x, y, w, h }] }] with y measured from the top of the page.
// Returns { aoa, rows: [{ page, top, bottom }], cols: [{ name, x0, x1 }] } or null when no table is found.
function pdfTable(pages) {
  const HEAD = /\b(upc|ean|gtin|barcode|description|desc|item|sku|qty|quantity|price|cost|pack|brand|msrp|case|cases|avail\w*|product|title|retail|image|picture|photo|mfg|manufacturer|on ?hand|oh|unit|units|size|fob|category|exp\w*|best|lot|stock|total|vendor|style|color|model|wholesale|asking|offer)\b/i;
  const NUMERIC = /^[\s$€£#%,.\-–()\/\d]*\d[\s$€£#%,.\-–()\/\d]*$/;
  const toLines = items => {
    const sorted = items.filter(i => i.s.trim()).sort((a, b) => a.y - b.y || a.x - b.x), lines = [];
    for (const it of sorted) {
      const last = lines[lines.length - 1];
      if (last && Math.abs(it.y - last.y) <= Math.max(2, Math.min(it.h, last.h) * 0.45)) last.items.push(it);
      else lines.push({ y: it.y, h: it.h || 8, items: [it] });
    }
    for (const l of lines) l.items.sort((a, b) => a.x - b.x);
    return lines;
  };
  // A header line names at least 3 columns and has no numbers in it.
  const headerAt = lines => {
    for (let i = 0; i < lines.length; i++) {
      const its = lines[i].items, words = its.filter(t => HEAD.test(t.s)).length;
      if (its.length >= 3 && words >= 3 && words >= its.length * 0.5 && !its.some(t => /\d{4,}/.test(t.s))) {
        const h = lines[i].h, band = lines.filter(l => Math.abs(l.y - lines[i].y) <= h * 1.7 && l.items.every(t => !NUMERIC.test(t.s)));
        return { band, bottom: Math.max(...band.map(l => l.y + l.h)) };
      }
    }
    return null;
  };
  // Header words stacked on top of each other ("Qty" over "Available") are one column.
  const columnsOf = band => {
    const words = band.flatMap(l => l.items).map(t => ({ ...t, x1: t.x + t.w })).sort((a, b) => a.x - b.x), groups = [];
    for (const w of words) {
      const g = groups.find(g => w.x < g.x1 - 1 && w.x1 > g.x0 + 1 && !g.words.some(o => Math.abs(o.y - w.y) < 2));
      if (g) { g.words.push(w); g.x0 = Math.min(g.x0, w.x); g.x1 = Math.max(g.x1, w.x1); }
      else groups.push({ x0: w.x, x1: w.x1, words: [w] });
    }
    groups.sort((a, b) => a.x0 - b.x0);
    return groups.map((g, i) => ({
      name: g.words.sort((a, b) => a.y - b.y || a.x - b.x).map(w => w.s.trim()).join(" ").replace(/\s+/g, " "),
      x0: i ? (groups[i - 1].x1 + g.x0) / 2 : -1e9, x1: i < groups.length - 1 ? (g.x1 + groups[i + 1].x0) / 2 : 1e9,
      cx: (g.x0 + g.x1) / 2,
    }));
  };
  const colOf = (cols, t) => {
    let best = -1, most = 0;
    cols.forEach((c, i) => { const o = Math.min(c.x1, t.x + t.w) - Math.max(c.x0, t.x); if (o > most) { most = o; best = i; } });
    return best >= 0 ? best : cols.reduce((b, c, i) => Math.abs(c.cx - (t.x + t.w / 2)) < Math.abs(cols[b].cx - (t.x + t.w / 2)) ? i : b, 0);
  };
  let cols = null;
  const out = [], rows = [];
  pages.forEach((pg, p) => {
    let lines = toLines(pg.items);
    const hd = headerAt(lines);
    if (hd) { if (!cols) cols = columnsOf(hd.band); lines = lines.filter(l => l.y > hd.bottom - 1); }
    if (!cols) return;
    lines = lines.filter(l => !/^\s*page\s*\d+(\s*(of|\/)\s*\d+)?\s*$/i.test(l.items.map(t => t.s).join(" ")));
    const placed = lines.map(l => { const by = {}; for (const t of l.items) (by[colOf(cols, t)] ||= []).push(t); return { ...l, by }; });
    // A product's main line fills at least 3 columns, 2 of them with plain numbers (qty, price, UPC); wrapped text lines don't.
    const anchors = placed.filter(l => Object.keys(l.by).length >= Math.min(3, cols.length) && Object.values(l.by).filter(ts => ts.every(t => NUMERIC.test(t.s))).length >= Math.min(2, cols.length));
    if (!anchors.length) return;
    const parts = anchors.map(a => ({ a, lines: [a] }));
    for (const l of placed) {
      if (anchors.includes(l)) continue;
      let best = null, d = Infinity;
      for (const r of parts) { const dd = Math.abs(r.a.y - l.y); if (dd < d) { d = dd; best = r; } }
      if (best && d <= Math.max(best.a.h, l.h) * 5) best.lines.push(l);
    }
    parts.forEach((r, i) => {
      r.lines.sort((a, b) => a.y - b.y);
      const cells = cols.map((c, j) => r.lines.flatMap(l => l.by[j] || []).map(t => t.s.trim()).join(" ").replace(/\s+/g, " ").trim() || null);
      const top = Math.min(r.lines[0].y, i ? (parts[i - 1].a.y + r.a.y) / 2 : r.lines[0].y - r.a.h);
      const bottom = Math.max(r.lines[r.lines.length - 1].y + r.lines[r.lines.length - 1].h, i < parts.length - 1 ? (r.a.y + parts[i + 1].a.y) / 2 : r.a.y + r.a.h * 2);
      out.push(cells); rows.push({ page: p, top: Math.min(top, r.lines[0].y), bottom });
    });
  });
  // A price list has UPCs (or other long item numbers); a flyer or brochure doesn't.
  if (!cols || !out.length || out.filter(r => r.some(c => c && /\d{8,}/.test(c.replace(/[\s-]/g, "")))).length < out.length * 0.3) return null;
  return { aoa: [cols.map(c => c.name), ...out], rows, cols };
}

// Where each picture sits on a PDF page (top-left origin, PDF points).
async function pdfImageBoxes(lib, pg, vp) {
  const ops = await pg.getOperatorList(), O = lib.OPS, boxes = [], stack = [];
  const mul = (a, b) => [a[0] * b[0] + a[2] * b[1], a[1] * b[0] + a[3] * b[1], a[0] * b[2] + a[2] * b[3], a[1] * b[2] + a[3] * b[3], a[0] * b[4] + a[2] * b[5] + a[4], a[1] * b[4] + a[3] * b[5] + a[5]];
  let m = [1, 0, 0, 1, 0, 0];
  const PAINT = new Set([O.paintImageXObject, O.paintInlineImageXObject, O.paintJpegXObject, O.paintImageXObjectRepeat].filter(x => x != null));
  for (let i = 0; i < ops.fnArray.length; i++) {
    const fn = ops.fnArray[i], a = ops.argsArray[i];
    if (fn === O.save) stack.push(m);
    else if (fn === O.restore) m = stack.pop() || m;
    else if (fn === O.transform) m = mul(m, a);
    else if (fn === O.paintFormXObjectBegin) { stack.push(m); if (Array.isArray(a && a[0]) && a[0].length === 6) m = mul(m, a[0]); }
    else if (fn === O.paintFormXObjectEnd) m = stack.pop() || m;
    else if (PAINT.has(fn)) {
      const pts = [[0, 0], [1, 0], [0, 1], [1, 1]].map(([x, y]) => vp.convertToViewportPoint(m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5]));
      const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
      boxes.push({ x0: Math.min(...xs), x1: Math.max(...xs), y0: Math.min(...ys), y1: Math.max(...ys) });
    }
  }
  return boxes.filter(b => b.x1 - b.x0 >= 8 && b.y1 - b.y0 >= 8 && b.x1 - b.x0 < vp.width * 0.4);
}
// A PDF price list becomes one sheet: its table's rows, plus each row's product picture.
async function pdfSheets(buf, name) {
  busy("Opening PDF…");
  const lib = await loadPdfJs();
  const doc = await lib.getDocument({ data: new Uint8Array(buf) }).promise, pages = [];
  for (let n = 1; n <= doc.numPages; n++) {
    busy(`Reading PDF page ${n} of ${doc.numPages}…`);
    const pg = await doc.getPage(n), vp = pg.getViewport({ scale: 1 }), tc = await pg.getTextContent();
    pages.push({ pg, vp, items: tc.items.filter(i => i.str && i.str.trim()).map(i => {
      const [x, y] = vp.convertToViewportPoint(i.transform[4], i.transform[5]), h = i.height || 8;
      return { s: i.str, x, y: y - h, w: i.width, h };
    }) });
  }
  const t = pdfTable(pages);
  if (!t) throw new Error("notable");
  const images = {};
  for (let p = 0; p < pages.length; p++) {
    const mine = t.rows.map((r, k) => ({ r, k })).filter(x => x.r.page === p);
    if (!mine.length) continue;
    let boxes;
    try { boxes = await pdfImageBoxes(lib, pages[p].pg, pages[p].vp); } catch (e) { continue; }
    const hits = [];
    for (const b of boxes) {
      const cy = (b.y0 + b.y1) / 2, hit = mine.find(x => cy >= x.r.top && cy <= x.r.bottom);
      if (hit && !images[hit.k + 2] && !hits.some(h => h.k === hit.k)) hits.push({ k: hit.k, b });
    }
    if (!hits.length) continue;
    busy(`Getting product photos, page ${p + 1} of ${pages.length}…`);
    try {
      const S = 2, vp2 = pages[p].pg.getViewport({ scale: S }), cv = document.createElement("canvas");
      cv.width = Math.ceil(vp2.width); cv.height = Math.ceil(vp2.height);
      const ctx = cv.getContext("2d");
      ctx.fillStyle = "#fff"; ctx.fillRect(0, 0, cv.width, cv.height);
      await pages[p].pg.render({ canvasContext: ctx, viewport: vp2 }).promise;
      for (const { k, b } of hits) {
        const w = (b.x1 - b.x0) * S, h = (b.y1 - b.y0) * S, f = Math.min(1, 160 / Math.max(w, h));
        const out = document.createElement("canvas");
        out.width = Math.max(1, Math.round(w * f)); out.height = Math.max(1, Math.round(h * f));
        out.getContext("2d").drawImage(cv, b.x0 * S, b.y0 * S, w, h, 0, 0, out.width, out.height);
        images[k + 2] = out.toDataURL("image/jpeg", 0.82);   // row 1 is the header, so the first product is row 2
      }
    } catch (e) { /* keep the rows without pictures */ }
  }
  return [{ name: name.replace(/\.pdf$/i, "") || "PDF", images: Object.keys(images).length ? images : null, aoa: t.aoa }];
}
// Every sheet of a workbook as rows of cells, with the pictures that sit on them.
function bookSheets(wb, buf) {
  const pics = buf ? sheetPictures(buf, wb) : {};
  // Long whole numbers (UPCs stored as numbers) are read in full: Excel may display them as 8.15766E+11, which drops digits.
  for (const name of wb.SheetNames) {
    const ws = wb.Sheets[name];
    for (const addr in ws) {
      const c = ws[addr];
      if (addr[0] !== "!" && c && c.t === "n" && Number.isInteger(c.v) && Math.abs(c.v) >= 1e9) c.w = String(c.v);
    }
  }
  const list = wb.SheetNames.map(s => ({ name: s, images: pics[s] || null, aoa: XLSX.utils.sheet_to_json(wb.Sheets[s], { header: 1, raw: false, defval: null, blankrows: true, dateNF: "yyyy-mm-dd" }) })).filter(s => s.aoa.length);
  if (!list.length) throw new Error("empty");
  return list;
}
// A copy of an .xlsx whose cell addresses are written in capitals ("a1" becomes "A1"), or null when nothing needed fixing.
function repairXlsx(buf) {
  let zip;
  try { zip = XLSX.CFB.read(new Uint8Array(buf), { type: "array" }); } catch (e) { return null; }
  let changed = false;
  const up = v => /^[A-Za-z]{1,3}\d+(:[A-Za-z]{1,3}\d+)?(\s+[A-Za-z]{1,3}\d+(:[A-Za-z]{1,3}\d+)?)*$/.test(v) ? v.toUpperCase() : v;
  zip.FullPaths.forEach((p, i) => {
    const f = zip.FileIndex[i];
    if (!/xl\/worksheets\/[^/]+\.xml$/i.test(p) || !f || !f.content) return;
    const txt = new TextDecoder().decode(f.content instanceof Uint8Array ? f.content : new Uint8Array(f.content));
    const fixed = txt.replace(/\s(r|ref|sqref)="([^"]*)"/g, (m, a, v) => ` ${a}="${up(v)}"`);
    if (fixed !== txt) { f.content = new TextEncoder().encode(fixed); f.size = f.content.length; changed = true; }
  });
  if (!changed) return null;
  const out = XLSX.CFB.write(zip, { fileType: "zip", type: "array" });
  return out instanceof Uint8Array ? out.buffer.slice(out.byteOffset, out.byteOffset + out.byteLength) : new Uint8Array(out).buffer;
}
async function loadFile(f) {
  if (!f) return;
  const ext = (f.name.split(".").pop() || "").toLowerCase();
  let buf = null;
  try {
    if (ext === "pdf" || /^%PDF/.test(new TextDecoder().decode(new Uint8Array(await f.slice(0, 5).arrayBuffer())))) {
      try { sheets = await pdfSheets(await f.arrayBuffer(), f.name); } finally { busy(""); }
    } else if (["csv", "tsv", "txt"].includes(ext)) {
      sheets = bookSheets(XLSX.read(await f.text(), { type: "string", raw: true }), null);
    } else {
      buf = await f.arrayBuffer();
      try { sheets = bookSheets(XLSX.read(buf, { type: "array" }), buf); }
      catch (e) {
        const fixed = repairXlsx(buf);   // some exports write cell addresses in lowercase ("a1"), which Excel forgives
        if (!fixed) throw e;
        sheets = bookSheets(XLSX.read(fixed, { type: "array" }), fixed);
      }
    }
    active = 0; fileName = f.name; prefix = filePrefix(f.name); view = "kept"; uploadDay = localDay();
  } catch (e) {
    $("#drop").hidden = false; $("#result").hidden = true; $("#info").hidden = true; $("#topBtn").hidden = true; $("#vendorBar").hidden = true; $("#bans").hidden = true; $("#amz").hidden = true;
    $("#dropText").innerHTML = e && e.message === "notable"
      ? `<span class="err">“${esc(f.name)}” isn't laid out as a table</span> (no rows with UPCs and prices were found), so the app can't read it. Send it to Claude to turn it into a spreadsheet.`
      : e && e.message === "pdfjs"
      ? `<span class="err">The PDF reader didn't load.</span> Check your internet connection and try again.`
      : `<span class="err">“${esc(f.name)}” couldn't be read.</span> Try an .xlsx, .xls, .ods, .csv or PDF file that isn't password-protected.`;
    return;
  }
  lastWrite = null;
  const db = await dbP;
  await loadVendors();
  // A company written in the file name wins; otherwise the start of the file name you used for a company before.
  const named = namedInFile(f.name);
  const byPrefix = prefix && vendors.find(v => v.prefixes.includes(prefix) || v.key === slug(prefix));
  const match = named.length === 1 ? named[0] : byPrefix && (!named.length || named.includes(byPrefix)) ? byPrefix : null;
  vendor = match ? { key: match.key, name: match.name } : (!db ? { key: slug(prefix || "file"), name: prefix || "This file" } : null);
  await loadBans(); await loadRejects(); await loadAmazon();
  compute(); hist = vendor ? { status: "loading" } : { status: "pick" }; show(); renderVendorBar();
  if (vendor) { await remember(); show(); renderVendorBar(); }
  rememberView(); saveSession(); recordOffers();
}

/* ---------- picking up where you left off ---------- */
// The last uploaded file, its company and what was new are kept in session/last, so a refresh or an update shows the same sheet.
function saveSession() {
  const h = !hist || hist.status === "loading" ? null
    : hist.status === "ready" ? { status: "ready", first: hist.first, last: hist.last, fresh: [...hist.fresh] } : { status: hist.status };
  dbP.then(db => db.doc("session/last").set({ fileName, prefix, active, sheets, vendor, hist: h, day: uploadDay })).catch(() => { /* next upload saves again */ });
}
function rememberView() { try { localStorage.setItem("tidyView", view); } catch (e) { /* tab choice only */ } }
async function restoreSession() {
  let s = null;
  try { s = (await (await dbP).doc("session/last").get()).data(); } catch (e) { return; }
  if (!s || !Array.isArray(s.sheets) || !s.sheets.length || cur) return;
  sheets = s.sheets; active = Math.min(s.active || 0, sheets.length - 1); fileName = s.fileName || ""; prefix = s.prefix || "";
  uploadDay = s.day || localDay();
  await loadVendors();
  const v = s.vendor && vendors.find(x => x.key === s.vendor.key);
  vendor = v ? { key: v.key, name: v.name } : null;
  await loadBans(); await loadRejects(); await loadAmazon();
  if (cur) return; // a new file was uploaded meanwhile
  compute();
  hist = !vendor ? { status: "pick" }
    : s.hist && s.hist.status === "ready" ? { ...s.hist, fresh: new Set(s.hist.fresh || []) }
    : s.hist || { status: "ready", first: true, fresh: new Set() };
  view = "kept";
  try { view = localStorage.getItem("tidyView") || "kept"; } catch (e) { /* default tab */ }
  show(); renderVendorBar();
  recordOffers(); // the file that was open before History existed gets recorded too
}

/* ---------- history: where each UPC was offered ---------- */
function descColumn(R) {
  const t = R.cols.map((c, j) => j).filter(j => R.cols[j].type === "text");
  return t.find(j => /\b(desc\w*|title|product|item name|name)\b/i.test(cname(R.cols[j]))) ?? t.find(j => j !== cur.idj && j !== cur.upj) ?? -1;
}
function recordOffers() {
  if (!vendor || !cur || cur.upj < 0) return;
  const R = cur.R, dj = descColumn(R), num = v => typeof v === "number" ? v : null, rows = [];
  for (const r of R.rows) {
    const raw = upcDigits(r.val[cur.upj]), upc = normUpc(raw);
    if (!upc) continue;
    rows.push({ upc, upc_raw: raw.length === 11 ? "0" + raw : raw, cost: cur.cj >= 0 ? num(r.val[cur.cj]) : null, qty: cur.units(r),
      item: keyOf(r) || "", description: dj >= 0 && r.val[dj] != null ? String(r.val[dj]).slice(0, 200) : "" });
  }
  api("/api/offers", { vendor: vendor.key, vendor_name: vendor.name, day: uploadDay || localDay(), file: fileName, rows }).then(syncCatalog).catch(() => { /* recorded next upload */ });
}
// After every upload: fill Our cost / Vendor / Vendor stock / Last checked in the catalog sheet (cheapest offer of the last 30 days).
let syncing = false;
async function syncCatalog(manual) {
  await catalogReady;
  if (!catalog.url || syncing) return;
  syncing = true;
  const bar = $("#catSync");
  if (manual) { bar.hidden = false; bar.innerHTML = "Updating your catalog's costs…"; }
  let r;
  try { r = await api("/api/catalog/sync", {}); } catch (e) { r = { ok: false, error: "offline" }; }
  syncing = false;
  if (r.ok) {
    bar.hidden = false;
    bar.innerHTML = `<span>Catalog updated: our cost, vendor and stock filled in for <b>${n(r.updated)}</b> of ${n(r.catalog)} products.</span><button class="btn sm ghost" type="button" data-synchide>OK</button>`;
    if (r.need_category && r.need_category.length) return fillCategories(r.need_category);
    if (!manual) setTimeout(() => { bar.hidden = true; }, 8000);
  } else if (r.error === "sheet") {
    if (manual) { bar.hidden = false; bar.innerHTML = `<span>Our cost, vendor and stock go to your catalog <b>site</b> only, never the Google Sheet. They'll start once your site's Tidy Sheets address is saved here.</span><button class="btn sm ghost" type="button" data-synchide>OK</button>`; }
  } else if (r.error === "old_script") {
    bar.hidden = false;
    bar.innerHTML = `<span><b>One-time step:</b> to fill in our cost, vendor and stock in your catalog, paste the new catalog script into your Google Sheet.</span><span class="row-gap"><button class="btn sm" type="button" data-syncsetup>Show me how</button><button class="btn sm ghost" type="button" data-synchide>Later</button></span>`;
  } else if (manual) {
    bar.hidden = false;
    bar.innerHTML = `<span class="err">Couldn't update the catalog${r.detail || r.error ? ": " + esc(r.detail || r.error) : ""}.</span><button class="btn sm ghost" type="button" data-synchide>OK</button>`;
  }
}
// One Keepa lookup (1 token) per catalog product with no category yet; products not on Amazon are remembered so they aren't looked up again.
let catFilling = false;
async function fillCategories(upcs) {
  if (catFilling || !(await loadKey())) return;
  catFilling = true;
  const bar = $("#catSync"), say = h => { bar.hidden = false; bar.innerHTML = h; };
  let done = 0, sent = 0, onAmz = 0;
  try {
    for (let i = 0; i < upcs.length; ) {
      const batch = upcs.slice(i, i + BATCH);
      say(`<span>Getting Amazon categories from Keepa for your catalog… ${n(done)} of ${n(upcs.length)}</span>`);
      const codes = batch.map(u => u.length < 12 ? u.padStart(12, "0") : u);
      const { status, j } = await keepaGet(`https://api.keepa.com/product?key=${encodeURIComponent(keepaKey)}&domain=1&history=0&code=${codes.join(",")}`);
      if (!j) throw new Error("HTTP " + status);
      if (!Array.isArray(j.products)) {
        if (!(status === 429 || (typeof j.tokensLeft === "number" && j.tokensLeft <= 0))) throw new Error((j.error && (j.error.message || j.error.type)) || "HTTP " + status);
        let wait = Math.max(5000, Math.min(j.refillIn || 60000, 15 * 60000));
        while (wait > 0) { say(`<span>Out of Keepa tokens. Waiting ${Math.ceil(wait / 1000)}s… ${n(done)} of ${n(upcs.length)} categories done</span>`); await sleep(1000); wait -= 1000; }
        continue;
      }
      const hit = new Map();
      for (const p of j.products) {
        const cat = amzCategory(p);
        if (cat) for (const c of [...(p.upcList || []), ...(p.eanList || [])].map(normUpc)) if (!hit.has(c)) hit.set(c, cat);
      }
      if (batch.length === 1 && j.products.length && !hit.size) hit.set(batch[0], amzCategory(j.products[0]));
      const rows = batch.map(u => ({ upc: u, category: hit.get(u) || "" }));
      onAmz += rows.filter(x => x.category).length;
      const res = await api("/api/catalog/categories", { rows });
      sent += res.updated || 0;
      done += batch.length; i += BATCH;
    }
    say(`<span>Amazon categories found for <b>${n(onAmz)}</b> of ${n(upcs.length)} catalog products and sent to your catalog.</span><button class="btn sm ghost" type="button" data-synchide>OK</button>`);
  } catch (e) {
    say(`<span class="err">Couldn't get categories from Keepa (${esc(e.message || e.detail || e.code || "error")}). They'll be tried again next upload.</span><button class="btn sm ghost" type="button" data-synchide>OK</button>`);
  } finally { catFilling = false; }
}
document.addEventListener("click", e => {
  if (e.target.closest("[data-synchide]")) $("#catSync").hidden = true;
  if (e.target.closest("[data-syncsetup]")) { $("#catSync").hidden = true; openSetup("Then click Deploy → Manage deployments → pencil (Edit) → Version: New version → Deploy. The web app link stays the same."); }
  if (e.target.closest("#catSyncNow")) syncCatalog(true);
});
// "Post" in History: send that offer to the catalog.
document.addEventListener("click", e => {
  const b = e.target.closest("button[data-hpost]"); if (!b) return;
  const o = histRows[+b.dataset.hpost]; if (o) openPostFromHistory(o);
});
// "Fix" in History: pick the right company for a file that was saved under the wrong one.
document.addEventListener("click", async e => {
  const b = e.target.closest("button[data-fix-file]"); if (!b) return;
  await loadVendors();
  const list = vendors.slice().sort((x, y) => x.name.localeCompare(y.name));
  const td = b.parentElement;
  td.innerHTML = `<select aria-label="Right company"><option value="" selected disabled>Right company…</option>${list.map(v => `<option value="${esc(v.key)}">${esc(v.name)}</option>`).join("")}</select>`;
  td.querySelector("select").addEventListener("change", async ev => {
    const v = list.find(x => x.key === ev.target.value); if (!v) return;
    try { await api("/api/offers/move", { file: b.dataset.fixFile, day: b.dataset.fixDay, vendor: v.key, vendor_name: v.name }); } catch (err) { td.innerHTML = `<span class="err">Couldn't move it</span>`; return; }
    searchHistory();
  });
});
/* ---------- price watch ---------- */
// The same checks as a scan (price, rank, sales, ROI at your cost), for a saved Keepa result and a cost per unit.
function watchCheck(e, cost) {
  const a = { price: e[2], rank: e[3], title: e[4], ref: e[5], fba: e[6], sold: e.length >= 8 ? e[7] : undefined, count: e.length >= 9 ? e[8] : null, drops30: e.length >= 11 ? e[9] : null, drops90: e.length >= 11 ? e[10] : null };
  const out = { price: a.price, rank: a.rank, roi: null, fail: null };
  if (!(a.price >= MIN_AMZ_PRICE)) out.fail = "Under $" + (MIN_AMZ_PRICE / 100).toFixed(2);
  else if (!a.rank) out.fail = "No sales rank";
  else if (a.rank > MAX_RANK) out.fail = "Rank over " + n(MAX_RANK);
  else if (a.sold !== undefined && !(a.sold >= MIN_SOLD)) { const est = salesEstimate(a); if (est != null && est < MIN_SOLD) out.fail = `Under ${MIN_SOLD} sales/month`; }
  if (a.price > 0 && cost > 0) {
    const mult = Math.max(typeof a.count === "number" && a.count > 0 ? a.count : 0, titlePack(a.title), 1), price = a.price / 100;
    const fees = price * (a.ref > 0 ? a.ref : EST_REF_PCT) / 100 + (typeof a.fba === "number" && a.fba >= 0 ? a.fba / 100 : EST_FBA / 100);
    out.roi = (price - fees - cost * mult) / (cost * mult);
    if (!out.fail && out.roi < MIN_ROI) out.fail = "ROI " + Math.round(out.roi * 100) + "%";
  }
  return out;
}
let watching = null;
async function runWatch() {
  const out = $("#watchOut"), days = Math.max(1, Math.min(365, +$("#watchDays").value || 60));
  if (watching) { watching.stop = true; return; }
  if (!(await loadKey())) { out.innerHTML = `<p class="err">Add your Keepa key first: upload any file, press Scan, and paste it once.</p>`; return; }
  const db = await dbP; if (!db) { out.innerHTML = `<p class="err">Price watch needs the Tidy Sheets app running.</p>`; return; }
  out.innerHTML = `<p class="note">Finding products that didn't pass…</p>`;
  let offers;
  try { offers = (await api("/api/offers/recent?days=" + days)).rows; } catch (e) { out.innerHTML = `<p class="err">Couldn't read History. Make sure the Tidy Sheets app is still running.</p>`; return; }
  await loadVendors();
  const byVendor = new Map(); offers.forEach(o => { if (!byVendor.has(o.vendor)) byVendor.set(o.vendor, []); byVendor.get(o.vendor).push(o); });
  const cands = [], stores = new Map();
  for (const [vk, list] of byVendor) {
    const vref = db.doc("vendors/" + vk);
    let chunks = [], rej = {}, words = [];
    try { chunks = (await vref.collection("amazon").get()).docs.map(d => ({ id: d.id, codes: { ...((d.data() || {}).codes || {}) } })); } catch (e) { continue; }
    try { const r = await db.doc("rejects/" + vk).get(); rej = (r.exists && r.data().ids) || {}; } catch (e) { /* none */ }
    try { const b = await db.doc("bans/" + vk).get(); words = (b.exists && b.data().words) || []; } catch (e) { /* none */ }
    const where = new Map(); chunks.forEach(c => Object.keys(c.codes).forEach(k => where.set(k, c)));
    stores.set(vk, { vref, where, dirty: new Set() });
    for (const o of list) {
      const c = where.get(o.upc), e = c && c.codes[o.upc];
      if (!Array.isArray(e) || missing(e) || !(o.cost > 0) || !(o.qty >= MIN_QTY)) continue;
      if (rej[o.item] || rej[o.upc] || words.some(w => banRe(w).test(o.description || ""))) continue;
      const before = watchCheck(e, o.cost);
      if (before.fail) cands.push({ o, vk, before, old: e });
    }
  }
  if (!cands.length) { out.innerHTML = `<p class="note">Nothing to re-check: every product offered in the last ${n(days)} days that's on Amazon either passed already or was rejected by you.</p>`; return; }
  watching = { stop: false }; $("#watchGo").textContent = "Stop";
  const today = localDay(), passNow = [], codes = [...new Set(cands.map(c => c.o.upc_raw || c.o.upc))];
  let done = 0, tokens = null;
  try {
    for (let i = 0; i < codes.length && !watching.stop; ) {
      out.innerHTML = `<p class="note">Re-checking ${n(cands.length)} products that didn't pass… ${n(done)} of ${n(codes.length)}${tokens != null ? ` · ${n(tokens)} Keepa tokens left` : ""} · ${n(passNow.length)} pass now so far</p>`;
      const batch = codes.slice(i, i + BATCH);
      const { status, j } = await keepaGet(`https://api.keepa.com/product?key=${encodeURIComponent(keepaKey)}&domain=1&history=1&days=365&stats=1&code=${batch.join(",")}`);
      if (!j) throw new Error("HTTP " + status);
      if (typeof j.tokensLeft === "number") tokens = j.tokensLeft;
      if (!Array.isArray(j.products)) {
        if (status === 429 || (typeof j.tokensLeft === "number" && j.tokensLeft <= 0)) { await sleep(Math.max(5000, Math.min(j.refillIn || 60000, 15 * 60000))); continue; }
        throw new Error((j.error && (j.error.message || j.error.type)) || "HTTP " + status);
      }
      const hit = new Map();
      for (const p of j.products) { const e = keepaEntry(p, today); [...(p.upcList || []), ...(p.eanList || [])].map(normUpc).forEach(c => { if (!hit.has(c)) hit.set(c, e); }); }
      for (const cand of cands.filter(c => batch.includes(c.o.upc_raw || c.o.upc))) {
        const e = hit.get(cand.o.upc); if (!e) continue;
        const now = watchCheck(e, cand.o.cost), st = stores.get(cand.vk), entry = e.slice();
        if (!now.fail) { while (entry.length < 12) entry.push(null); entry[12] = cand.old[2] || -1; passNow.push({ ...cand, now }); }
        const c = st.where.get(cand.o.upc); c.codes[cand.o.upc] = entry; st.dirty.add(c);   // the company's saved result is updated too
      }
      done += batch.length; i += BATCH;
    }
  } catch (e) {
    out.innerHTML = `<p class="err">Keepa stopped the check (${esc(e.message || e)}). Press Check now to try again.</p>`;
  }
  for (const st of stores.values()) for (const c of st.dirty) { try { await st.vref.collection("amazon").doc(c.id).set({ codes: c.codes }); } catch (e) { /* next run */ } }
  const stopped = watching.stop; watching = null; $("#watchGo").textContent = "Check now";
  const usd = v => v == null ? "" : "$" + Number(v).toFixed(2);
  if (/Keepa stopped/.test(out.innerHTML) && !passNow.length) return;
  out.innerHTML = `<p class="note">Re-checked <b>${n(done)}</b> of ${n(codes.length)} products that didn't pass${stopped ? " (stopped)" : ""} · <b class="ok">${n(passNow.length)} pass now</b>${tokens != null ? ` · ${n(tokens)} Keepa tokens left` : ""}.`
    + (passNow.length ? ` Open the company's latest file and they show in Kept, tagged “price went up”.` : ` Nothing moved enough to pass yet.`) + `</p>`
    + (passNow.length ? `<div class="tbl"><table><thead><tr><th>Company</th><th>UPC</th><th>Product</th><th>Our cost</th><th>Qty</th><th>Amazon then</th><th>Amazon now</th><th>ROI now</th><th>Was</th><th>Offered</th></tr></thead><tbody>`
      + passNow.sort((a, b) => b.now.roi - a.now.roi).map(x => `<tr><td class="nw"><b>${esc(x.o.vendor_name || x.o.vendor)}</b></td><td class="nw">${esc(x.o.upc_raw || x.o.upc)}</td><td class="w">${esc(x.o.description || "")}</td>`
        + `<td class="n">${usd(x.o.cost)}</td><td class="n">${x.o.qty == null ? "" : n(x.o.qty)}</td><td class="n">${usd(x.before.price / 100)}</td><td class="n"><b>${usd(x.now.price / 100)}</b></td>`
        + `<td class="n"><b class="ok">${Math.round(x.now.roi * 100)}%</b></td><td class="nw">${esc(x.before.fail)}</td><td class="more" style="text-align:left">${esc(x.o.day)} · ${esc(x.o.file || "")}</td></tr>`).join("")
      + `</tbody></table></div>` : "");
}
async function searchHistory() {
  const q = $("#histQ").value.trim(), out = $("#histOut");
  if (!q) return;
  out.innerHTML = `<p class="note">Searching…</p>`;
  let rows;
  try { rows = (await api("/api/offers?q=" + encodeURIComponent(q))).rows; } catch (e) { out.innerHTML = `<p class="err">Couldn't search. Make sure the Tidy Sheets app is still running.</p>`; return; }
  if (!rows.length) { out.innerHTML = `<p class="note">No offers found for “${esc(q)}”. Only files uploaded since this feature was added are recorded.</p>`; return; }
  histRows = rows; await catalogReady;
  histRejects = new Map();
  await Promise.all([...new Set(rows.map(r => r.vendor))].map(async v => {
    try { const d = (await api("/api/doc?path=" + encodeURIComponent("rejects/" + v))).data; histRejects.set(v, (d && d.ids) || {}); histRejectNames.set(v, d && d.vendor); } catch (e) { /* shown without */ }
  }));
  renderHistory();
}
let histRows = [], histRejects = new Map(), histRejectNames = new Map();
// The key a History row was rejected under (its SKU/item or its UPC), with the day, or null.
function histRejected(r) {
  const ids = histRejects.get(r.vendor) || {}, item = String(r.item || "").trim().toUpperCase(), u = normUpc(r.upc_raw || r.upc);
  if (item && ids[item]) return { key: item, day: ids[item] };
  for (const k in ids) if (u && normUpc(k) === u) return { key: k, day: ids[k] };
  return null;
}
function renderHistory() {
  const rows = histRows, out = $("#histOut");
  if (!rows.length) return;
  const postCell = (r, i) => { const u = normUpc(r.upc_raw || r.upc); if (!u) return "<td></td>"; const done = posted[u];
    return `<td>${done ? `<span class="pill posted" title="Posted ${esc(done.day || "")}${done.row ? ", row " + done.row : ""}">Posted ✓</span>` : `<button class="rowbtn post" type="button" data-hpost="${i}">Post</button>`}</td>`; };
  const companies = new Set(rows.map(r => r.vendor_name || r.vendor)), upcs = new Set(rows.map(r => r.upc));
  const usd = v => v == null ? "" : "$" + Number(v).toFixed(2);
  const rejCell = (r, i) => { const x = histRejected(r); return x ? ` <span class="pill bad" title="Hidden in every upload from this company">You rejected ${esc(x.day)}</span> <button class="btn sm ghost" type="button" data-hundo="${i}">Undo</button>` : ""; };
  out.innerHTML = `<p class="note"><b>${n(rows.length)}</b> ${rows.length === 1 ? "offer" : "offers"} from <b>${n(companies.size)}</b> ${companies.size === 1 ? "company" : "companies"}${upcs.size > 1 ? ` across ${n(upcs.size)} products` : ""}${rows.length >= 300 ? " (showing the latest 300)" : ""}.</p>`
    + `<div class="tbl"><table><thead><tr><th></th><th>Date</th><th>Company</th><th>Our cost</th><th>Qty</th><th>UPC</th><th>Product</th><th>File</th></tr></thead><tbody>`
    + rows.map((r, i) => `<tr>${postCell(r, i)}<td class="d">${esc(r.day)}</td><td class="nw"><b>${esc(r.vendor_name || r.vendor)}</b> <button class="btn sm ghost" type="button" data-fix-file="${esc(r.file || "")}" data-fix-day="${esc(r.day)}" title="Wrong company? Move this whole file to the right one">Fix</button></td><td class="n">${usd(r.cost)}</td><td class="n">${r.qty == null ? "" : n(r.qty)}</td>`
      + `<td class="nw">${esc(r.upc_raw || r.upc)}</td><td class="w">${esc(r.description || "")}${rejCell(r, i)}</td><td class="more" style="text-align:left">${esc(r.file || "")}</td></tr>`).join("")
    + `</tbody></table></div>`;
}
// "Undo" on a rejected History row: show it again in that company's uploads.
document.addEventListener("click", async e => {
  const b = e.target.closest("button[data-hundo]"); if (!b) return;
  const o = histRows[+b.dataset.hundo], x = o && histRejected(o); if (!x) return;
  const ids = { ...(histRejects.get(o.vendor) || {}) }; delete ids[x.key];
  try { await (await dbP).doc("rejects/" + o.vendor).set({ vendor: histRejectNames.get(o.vendor) || o.vendor_name || o.vendor, ids }); } catch (err) { b.outerHTML = `<span class="err">Couldn't undo</span>`; return; }
  histRejects.set(o.vendor, ids);
  if (vendor && vkey() === o.vendor) { rejects.delete(x.key); if (cur) show(); }
  renderHistory();
});

/* ---------- new files in Downloads ---------- */
// Spreadsheets saved to ~/Downloads after the last one opened or dismissed are offered in a bar with an Open button.
let dlHandled = 0, dlFiles = [];
try { dlHandled = +localStorage.getItem("tidyDlHandled") || 0; } catch (e) { /* offered again next time */ }
if (!dlHandled) { dlHandled = Date.now() / 1000; try { localStorage.setItem("tidyDlHandled", String(dlHandled)); } catch (e) { /* first visit */ } }
function markHandled(mtime) {
  dlHandled = Math.max(dlHandled, mtime);
  try { localStorage.setItem("tidyDlHandled", String(dlHandled)); } catch (e) { /* this visit only */ }
}
let dlBlocked = null, dlBlockedHidden = false;
function renderDlBar() {
  const fresh = dlFiles.filter(f => f.mtime > dlHandled + 0.5), bar = $("#dlBar");
  if (dlBlocked && !dlBlockedHidden) {
    bar.hidden = false;
    bar.innerHTML = `<span><span class="err">Tidy Sheets can't see your Downloads folder — macOS is blocking it.</span> `
      + `Fix: System Settings → Privacy &amp; Security → <b>Full Disk Access</b> → turn on <b>Terminal</b>`
      + (dlBlocked.python ? ` and <b>python</b> (click + , press ⌘⇧G and paste <code>${esc(dlBlocked.python)}</code>)` : "")
      + `. Then quit Terminal (⌘Q) and start Tidy Sheets again.</span><span class="grow"></span>`
      + `<button class="btn sm ghost" type="button" data-hide-blocked="1">Hide</button>`;
    return;
  }
  bar.hidden = !fresh.length;
  if (!fresh.length) return;
  const f = fresh[0];
  bar.innerHTML = `<b>New file in Downloads:</b> <span class="fn">${esc(f.name)}</span><span class="grow"></span>`
    + `<button class="btn sm" type="button" data-open="${esc(f.name)}">Open</button>`
    + (fresh.length > 1 ? `<button class="btn sm ghost" type="button" data-more="1">${fresh.length - 1} more</button>` : "")
    + `<button class="btn sm ghost" type="button" data-dismiss="1">${fresh.length > 1 ? "Dismiss all" : "Dismiss"}</button>`;
}
async function checkDownloads() {
  if (document.visibilityState !== "visible") return;
  let r;
  try { r = await api("/api/downloads"); } catch (e) { return; }
  dlFiles = r.files || [];
  dlBlocked = r.error === "no_access" ? r : null;
  renderDlBar();
}
async function openDownload(name) {
  const f = dlFiles.find(x => x.name === name);
  try {
    const r = await fetch("/api/download?name=" + encodeURIComponent(name), { cache: "no-store" });
    if (!r.ok) throw new Error(String(r.status));
    const blob = await r.blob();
    if (f) markHandled(f.mtime);
    renderDlBar();
    await loadFile(new File([blob], name));
  } catch (e) {
    $("#dlBar").innerHTML = `<span class="err">Couldn't open “${esc(name)}” from Downloads.</span> Drag it onto this page instead.`;
  }
}
$("#dlBar").addEventListener("click", e => {
  const b = e.target.closest("button");
  if (!b) return;
  const fresh = dlFiles.filter(f => f.mtime > dlHandled + 0.5);
  if (b.dataset.hideBlocked) { dlBlockedHidden = true; renderDlBar(); return; }
  if (b.dataset.open) openDownload(b.dataset.open);
  else if (b.dataset.dismiss) { markHandled(fresh[0].mtime); renderDlBar(); }
  else if (b.dataset.more) {
    $("#dlBar").innerHTML = `<b>New files in Downloads:</b>` + fresh.map(f => `<button class="btn sm ghost" type="button" data-open="${esc(f.name)}">${esc(f.name)}</button>`).join("")
      + `<button class="btn sm ghost" type="button" data-dismiss-all="1">Dismiss all</button>`;
  } else if (b.dataset.dismissAll) { markHandled(Math.max(...fresh.map(f => f.mtime))); renderDlBar(); }
});
setInterval(checkDownloads, 4000);
document.addEventListener("visibilitychange", checkDownloads);
window.addEventListener("focus", checkDownloads);
checkDownloads();

/* ---------- events ---------- */
$("#file").addEventListener("change", e => {
  const f = e.target.files[0];
  const d = f && dlFiles.find(x => x.name === f.name);
  if (d) { markHandled(d.mtime); renderDlBar(); }
  loadFile(f); e.target.value = "";
});
$("#info").addEventListener("click", e => {
  const b = e.target.closest("button[data-switch]"); if (!b) return;
  const found = vendors.find(x => x.key === b.dataset.switch);
  if (found) useVendor({ key: found.key, name: found.name });
});
$("#vendorSel").addEventListener("change", e => {
  const v = e.target.value;
  if (v === "__new" || v === "__rename") return renderVendorBar(v === "__new" ? "new" : "rename");
  const found = vendors.find(x => x.key === v);
  if (found && (!vendor || found.key !== vendor.key)) useVendor({ key: found.key, name: found.name });
});
$("#newVendor").addEventListener("submit", async e => {
  e.preventDefault();
  const name = $("#newName").value.trim().replace(/\s+/g, " ").slice(0, 60);
  if (!name) return;
  if ($("#newVendor").dataset.mode === "rename") {
    vendor.name = name;
    const db = await dbP;
    try { if (db) { const ref = db.doc("vendors/" + vkey()); const s = await ref.get(); if (s.exists) await ref.set({ ...s.data(), name }); } } catch (err) { /* name still shows for this visit */ }
    vendors = vendors.map(v => v.key === vkey() ? { ...v, name } : v);
    if (lastWrite && lastWrite.key === vkey() && lastWrite.metaBefore) lastWrite.metaBefore = { ...lastWrite.metaBefore, name };
    show(); renderVendorBar();
    return;
  }
  const existing = vendors.find(v => v.name.toLowerCase() === name.toLowerCase());
  if (existing) return useVendor({ key: existing.key, name: existing.name });
  let key = slug(name), i = 2;
  while (vendors.some(v => v.key === key)) key = slug(name) + "-" + (i++);
  useVendor({ key, name });
});
$("#newCancel").addEventListener("click", () => renderVendorBar());
$("#bans").addEventListener("submit", e => {
  e.preventDefault();
  const w = $("#banIn").value.trim().replace(/\s+/g, " ");
  if (!w || !vendor) return;
  if (!bans.some(b => b.toLowerCase() === w.toLowerCase())) { bans.push(w); saveBans(); }
  $("#banIn").value = "";
  if (cur) show();
});
$("#sheet").addEventListener("click", e => {
  const kb = e.target.closest("button[data-pack]");
  if (kb) {
    const asin = kb.dataset.pack, now = +kb.dataset.mult || 1;
    const v = window.prompt(`How many of this item are in Amazon listing ${asin}?\n(1 = a single item, 12 = a 12-pack)`, String(now));
    if (v === null) return;
    const nnum = Math.round(+String(v).replace(/[^\d.]/g, ""));
    if (!(nnum >= 1 && nnum <= 500)) return;
    packOverrides[asin] = nnum;
    dbP.then(db => db.doc("packs/overrides").set({ asins: packOverrides })).catch(() => {});
    return show();
  }
  const pb = e.target.closest("button[data-post]");
  if (pb) return openPost(pb.dataset.post);
  const b = e.target.closest("button[data-rej], button[data-undo]");
  if (!b || !vendor) return;
  if (b.dataset.rej) rejects.set(b.dataset.rej, localDay()); else rejects.delete(b.dataset.undo);
  saveRejects(); show();
});
$("#chips").addEventListener("click", e => {
  const b = e.target.closest("button[data-i]"); if (!b) return;
  bans.splice(+b.dataset.i, 1); saveBans();
  if (cur) show();
});
$("#scanBtn").addEventListener("click", () => scan(false));
$("#offerRoi").addEventListener("change", e => {
  const v = parseFloat(e.target.value);
  if (!(v >= 0)) { e.target.value = Math.round(offerRoi * 100); return; }
  offerRoi = v / 100;
  try { localStorage.setItem("tidyOfferRoi", String(offerRoi)); } catch (err) { /* this visit only */ }
  if (cur) show();
});
$("#takeAllSw").addEventListener("change", e => {
  takeAll = e.target.checked;
  try { localStorage.setItem("tidyTakeAll", takeAll ? "1" : "0"); } catch (err) { /* this visit only */ }
  if (cur) { compute(); show(); }
});
$("#offerSw").addEventListener("change", e => {
  offerToggle = e.target.checked;
  try { localStorage.setItem("tidyOfferMode", offerToggle ? "1" : "0"); } catch (err) { /* this visit only */ }
  show();
});
$("#refreshBtn").addEventListener("click", () => scan(true));
$("#stopBtn").addEventListener("click", () => { if (scanning) scanning.stop = true; });
$("#keyChange").addEventListener("click", () => { $("#keyForm").hidden = false; $("#keyIn").value = ""; $("#keyIn").focus(); });
$("#keyForm").addEventListener("submit", async e => {
  e.preventDefault();
  const k = $("#keyIn").value.trim();
  if (!k) return;
  keepaKey = k; keyLoaded = true; $("#keyIn").value = ""; $("#keyForm").hidden = true;
  try { const ref = await keyDoc(); if (ref) await ref.set({ key: k }); } catch (err) { amzStatus(`<span class="err">The key couldn't be saved, so you'll be asked again next time.</span>`); }
  scan();
});
$("#info").addEventListener("click", e => { const b = e.target.closest(".vtab"); if (b) { view = b.dataset.view; rememberView(); show(); } });
$("#tabs").addEventListener("click", e => { const b = e.target.closest(".tab"); if (b) { active = +b.dataset.i; lastWrite = null; compute(); hist = vendor ? { status: "loading" } : { status: "pick" }; show(); if (vendor) remember().then(() => { show(); saveSession(); }); else saveSession(); } });
window.addEventListener("dragover", e => { e.preventDefault(); $("#drop").classList.add("over"); });
window.addEventListener("dragleave", () => $("#drop").classList.remove("over"));
window.addEventListener("drop", e => { e.preventDefault(); $("#drop").classList.remove("over"); loadFile(e.dataTransfer?.files?.[0]); });

// Version, Update now bar, and anything brought over from the Chrome extension.
$("#ver").textContent = "v__VERSION__";
async function pollStatus() {
  try {
    const s = await api("/api/status");
    $("#update").hidden = !s.update_available;
    if (s.imported) { $("#imported").textContent = s.imported; $("#imported").hidden = false; }
  } catch (e) { /* app closed */ }
  setTimeout(pollStatus, 60000);
}
pollStatus();
restoreSession();
$("#updbtn").addEventListener("click", async () => {
  $("#updbtn").disabled = true; $("#updbtn").textContent = "Updating…";
  try { await api("/update", {}); } catch (e) { /* restarting */ }
  setTimeout(() => location.reload(), 4000);
});
$("#postForm").addEventListener("submit", sendPost);
$("#pCancel").addEventListener("click", () => { $("#postDlg").hidden = true; postRow = null; });
$("#postDlg").addEventListener("click", e => { if (e.target.id === "postDlg") { $("#postDlg").hidden = true; postRow = null; } });
document.addEventListener("keydown", e => { if (e.key === "Escape" && !$("#postDlg").hidden) { $("#postDlg").hidden = true; postRow = null; } });
$("#pSetup").addEventListener("click", () => { $("#postDlg").hidden = true; openSetup(); });
$("#catCopy").addEventListener("click", async () => {
  await catalogReady;
  const text = catalogScript();
  try { await navigator.clipboard.writeText(text); $("#catCopyNote").textContent = "Copied. Paste it into Apps Script."; $("#catScript").hidden = true; }
  catch (err) { $("#catScript").hidden = false; $("#catScript").value = text; $("#catScript").select(); $("#catCopyNote").textContent = "Press Cmd+C to copy the selected script."; }
});
$("#catForm").addEventListener("submit", async e => {
  e.preventDefault();
  const url = $("#catUrl").value.trim();
  if (!/^https:\/\/script\.google\.com\/macros\/s\/[\w-]+\/exec$/.test(url) && !/^https:\/\/[a-z0-9-]+\.netlify\.app\/[\w./-]*$/.test(url)) { $("#catNote").innerHTML = `<span class="err">That doesn't look right. Copy the Web app URL that ends in /exec.</span>`; return; }
  await catalogReady;
  catalog.url = url;
  await (await dbP).doc("settings/catalog").set(catalog);
  $("#catNote").textContent = "Saved. Click Post on any product to send it to your catalog.";
  setTimeout(() => { $("#catSetup").hidden = true; }, 1500);
  syncCatalog(true);
});
$("#catClose").addEventListener("click", () => { $("#catSetup").hidden = true; });
$("#histBtn").addEventListener("click", () => {
  const p = $("#historyPanel"); p.hidden = !p.hidden; $("#histBtn").setAttribute("aria-expanded", String(!p.hidden));
  if (!p.hidden) $("#histQ").focus();
});
$("#histClose").addEventListener("click", () => { $("#historyPanel").hidden = true; $("#histBtn").setAttribute("aria-expanded", "false"); });
$("#histForm").addEventListener("submit", e => { e.preventDefault(); searchHistory(); });
$("#watchBtn").addEventListener("click", () => {
  const p = $("#watchPanel"); p.hidden = !p.hidden; $("#watchBtn").setAttribute("aria-expanded", String(!p.hidden));
});
$("#watchClose").addEventListener("click", () => { $("#watchPanel").hidden = true; $("#watchBtn").setAttribute("aria-expanded", "false"); });
$("#watchForm").addEventListener("submit", e => { e.preventDefault(); runWatch(); });
$("#quit").addEventListener("click", async () => {
  try { await api("/quit", {}); } catch (e) { /* already off */ }
  document.body.innerHTML = '<div class="wrap"><h1 style="font-family:var(--font-display)">Tidy Sheets is turned off.</h1><p>Double-click the Tidy Sheets icon on your Desktop to open it again.</p></div>';
});
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
