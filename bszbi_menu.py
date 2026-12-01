#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pdfplumber>=0.11"]
# ///
"""Sync the BSZBI weekly menu PDF to a KoliKaja server.

On every start it:
  1. downloads and parses the weekly menu PDF,
  2. reads back what the server already has for those dates,
  3. submits (POST /menus/import) only the menus that are missing or different.

Configuration (environment variables, or a `.env` file next to this script):
  KOLIKAJA_BASE          e.g. https://menza.example.org            (required)
  KOLIKAJA_DORMITORY_ID  dormitory UUID                            (required)
  KOLIKAJA_API_KEY       key with the menus:write scope            (required)
  BSZBI_PDF_URL          default https://bszbi.hu/wp-content/uploads/heti_etlap/hetietlap.pdf
  MENU_STATUS            published (default) or draft
  COMBINE                true/false master switch (default false); false = COMBINE_COLUMNS is ignored
  COMBINE_COLUMNS        PDF columns sent as ONE meal each (comma-joined), default "Reggeli";
                         empty = every dish separately
  PERIOD_MAP             PDF column -> API period, default
                         "Reggeli=breakfast,Tízórai=breakfast,Ebéd=lunch,Uzsonna=dinner,Vacsora=dinner"

Usage: uv run bszbi_menu.py   (or: python bszbi_menu.py) [--dry-run] [--pdf FILE_OR_URL] [-v]
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date

import pdfplumber

DEFAULT_PDF_URL = "https://bszbi.hu/wp-content/uploads/heti_etlap/hetietlap.pdf"
DEFAULT_PERIOD_MAP = "Reggeli=breakfast,Tízórai=breakfast,Ebéd=lunch,Uzsonna=dinner,Vacsora=dinner"

# Numbering used by the PDF footer ("Allergének: 1. Glutén ... 14. Csillagfürt")
# -> API allergen codes.
ALLERGEN_CODES = {
    1: "gluten", 2: "crustaceans", 3: "eggs", 4: "fish", 5: "peanuts", 6: "soybeans",
    7: "milk", 8: "tree_nuts", 9: "celery", 10: "mustard", 11: "sesame",
    12: "sulphites", 13: "molluscs", 14: "lupin",
}
COLUMN_NAMES = ["Reggeli", "Tízórai", "Ebéd", "Uzsonna", "Vacsora"]
DATE_RE = re.compile(r"^(\d{4})\.(\d{2})\.(\d{2})$")
LIMITS = {"name": 150, "category": 50, "meals": 30}
MAX_MENUS_PER_REQUEST = 31


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- config
def load_dotenv(path: str) -> None:
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def parse_period_map(text: str) -> dict[str, str]:
    out = {}
    for part in text.split(","):
        k, _, v = part.partition("=")
        out[k.strip()] = v.strip()
    for col in COLUMN_NAMES:
        if out.get(col) not in {"breakfast", "lunch", "dinner", "all_day", ""}:
            raise SystemExit(f"PERIOD_MAP: bad or missing period for {col!r}")
    return out


# --------------------------------------------------------------------------- PDF
def fetch_pdf(source: str) -> bytes:
    if re.match(r"^https?://", source):
        req = urllib.request.Request(source, headers={"User-Agent": "bszbi-menu-sync/1.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read()
    with open(source, "rb") as f:
        return f.read()


def fix_text(s: str) -> str:
    # The PDF's font maps ő/ű to Latin-1 look-alikes.
    return (s.replace("õ", "ő").replace("Õ", "Ő").replace("û", "ű").replace("Û", "Ű")
             .replace("­", ""))


def parse_allergens(raw: str) -> list[str]:
    codes = []
    for n in re.findall(r"\d+", raw):
        code = ALLERGEN_CODES.get(int(n))
        if code is None:
            raise ValueError(f"unknown allergen number {n}")
        if code not in codes:
            codes.append(code)
    return sorted(codes)


def parse_cell(chars: list[dict]) -> list[dict]:
    """Turn the characters of one table cell into dishes.

    Dish names are the large font (12pt); allergen numbers are the small (6pt)
    superscript digits right after the name; a large-font comma ends a dish.
    """
    # group by line using the name baseline: small superscripts sit ~5pt lower
    lines: list[list[dict]] = []
    for c in sorted(chars, key=lambda c: c["x0"]):
        y = c["top"] if c["size"] > 9 else c["top"] - 5
        for ln in lines:
            if abs(ln[0] - y) < 4:
                ln[1].append(c)
                break
        else:
            lines.append([y, [c]])
    lines.sort(key=lambda ln: ln[0])

    dishes: list[dict] = []
    name, allergen_raw = "", ""

    def flush():
        nonlocal name, allergen_raw
        n = re.sub(r"\s+", " ", name).strip(" ,")
        if n:
            dishes.append({"name": n, "allergens": parse_allergens(allergen_raw)})
        name, allergen_raw = "", ""

    for _, line in lines:
        text_before = name
        for c in sorted(line, key=lambda c: c["x0"]):
            ch = c["text"]
            if ch == " " and c["x1"] - c["x0"] > 6:   # bogus wide space chars in the PDF
                continue
            if c["size"] <= 9:           # superscript allergen digits / commas
                if ch.isdigit() or ch == ",":
                    allergen_raw += ch
                continue
            if ch == ",":                # dish separator
                flush()
                continue
            name += ch
        # line break inside a dish: join hyphenated words, otherwise insert a space
        # (the PDF drops the hyphen glyph and leaves a space char at the end of the line)
        if name.endswith("-") or (name.endswith(" ") and name[-2:-1].isalpha()):
            name = name[:-1].rstrip() if name.endswith(" ") else name[:-1]
        elif name and not name.endswith(" ") and name != text_before:
            name += " "
    flush()
    return dishes


def combine_dishes(dishes: list[dict]) -> list[dict]:
    """Merge a column's dishes into ONE meal: names joined by ", ", allergens united."""
    if len(dishes) < 2:
        return dishes
    name = ", ".join(d["name"] for d in dishes)
    allergens: list[str] = []
    for d in dishes:
        allergens += [a for a in d["allergens"] if a not in allergens]
    return [{"name": name, "allergens": allergens}]


def parse_pdf(data: bytes, period_map: dict[str, str],
              combine: frozenset[str] = frozenset()) -> tuple[list[dict], str]:
    """Return (menus in API format, human title of the PDF)."""
    days: dict[str, dict[str, list[dict]]] = defaultdict(dict)   # iso date -> column -> dishes
    title = ""
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages:
            words = page.extract_words(extra_attrs=["size"])
            headers = {fix_text(w["text"]): w for w in words if fix_text(w["text"]) in COLUMN_NAMES and w["size"] >= 7.5}
            if len(headers) < len(COLUMN_NAMES):
                continue
            centers = [(headers[n]["x0"] + headers[n]["x1"]) / 2 for n in COLUMN_NAMES]
            half = (centers[1] - centers[0]) / 2
            bounds = [c - half for c in centers] + [centers[-1] + half]
            hdr_top = headers["Reggeli"]["top"]

            date_words = sorted(
                (w for w in words if DATE_RE.match(w["text"]) and w["x0"] < bounds[0] and w["top"] > hdr_top),
                key=lambda w: w["top"])
            # the table ends at the allergen legend
            end_y = next((w["top"] for w in words if w["text"].startswith("Allergén") and w["top"] > hdr_top),
                         page.height)
            for i, dw in enumerate(date_words):
                y0 = dw["top"] - 3
                y1 = date_words[i + 1]["top"] - 3 if i + 1 < len(date_words) else end_y - 3
                y, m, d = map(int, DATE_RE.match(dw["text"]).groups())
                iso = date(y, m, d).isoformat()
                for ci, col in enumerate(COLUMN_NAMES):
                    cell = [c for c in page.chars
                            if bounds[ci] <= c["x0"] < bounds[ci + 1] and y0 <= c["top"] < y1]
                    # drop the nutrition block: everything from the cell's first "E:" label on
                    e_tops = [w["top"] for w in words if w["text"] == "E:" and w["size"] <= 9
                              and bounds[ci] <= w["x0"] < bounds[ci + 1] and y0 <= w["top"] < y1]
                    if e_tops:
                        cell = [c for c in cell if c["top"] < min(e_tops) - 1]
                    for c in cell:
                        c["text"] = fix_text(c["text"])
                    days[iso].setdefault(col, []).extend(parse_cell(cell))

            if not title:
                head = [w for w in words if w["top"] < 70 and w["size"] >= 11]
                title = " ".join(w["text"] for w in sorted(head, key=lambda w: (w["top"], w["x0"])))

    menus: dict[tuple[str, str], list[dict]] = {}
    for iso in sorted(days):
        for col in COLUMN_NAMES:
            period = period_map.get(col)
            if not period or not days[iso].get(col):
                continue
            meals = menus.setdefault((iso, period), [])
            seen = {m["name"].casefold() for m in meals}
            dishes = combine_dishes(days[iso][col]) if col in combine else days[iso][col]
            for dish in dishes:
                name = dish["name"]
                if len(name) > LIMITS["name"]:
                    name = name[:LIMITS["name"] - 1].rstrip(", ") + "…"
                if name.casefold() in seen:                 # names must be unique within a menu
                    name = f"{name} ({col})"[:LIMITS["name"]]
                seen.add(name.casefold())
                meals.append({"name": name, "category": col[:LIMITS["category"]], "allergens": dish["allergens"]})

    out = []
    for (iso, period), meals in menus.items():
        if len(meals) > LIMITS["meals"]:
            raise SystemExit(f"{iso} {period}: {len(meals)} meals, the API allows {LIMITS['meals']}")
        for pos, m in enumerate(meals):
            m["position"] = pos
        out.append({"menu_date": iso, "meal_period": period, "meals": meals})
    return out, fix_text(title)


# --------------------------------------------------------------------------- API
class Api:
    def __init__(self, base: str, dormitory: str, key: str):
        self.root = f"{base.rstrip('/')}/api/v1/dormitories/{dormitory}"
        self.key = key

    def call(self, method: str, path: str, body: dict | None = None, attempts: int = 4):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        for attempt in range(attempts):
            req = urllib.request.Request(self.root + path, data=data, method=method, headers={
                "X-API-Key": self.key, "Content-Type": "application/json", "Accept": "application/json",
                "User-Agent": "bszbi-menu-sync/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as e:
                try:
                    err = json.load(e).get("error", {})
                except Exception:
                    err = {}
                if e.code == 429:
                    time.sleep(int(e.headers.get("Retry-After", "60")))
                elif e.code >= 500:
                    time.sleep(5 * 4 ** attempt)
                else:
                    raise RuntimeError(f"{e.code} {err.get('code')}: {err.get('message')} "
                                       f"{err.get('details')} (request {err.get('request_id')})") from None
            except urllib.error.URLError:
                time.sleep(5 * 4 ** attempt)
        raise RuntimeError("request failed after retries")

    def list_menus(self, start: str, end: str) -> list[dict]:
        """Existing menus (drafts included) in [start, end]; the API allows 31 days per call."""
        out, cur = [], date.fromisoformat(start)
        last = date.fromisoformat(end)
        while cur <= last:
            chunk_end = min(date.fromordinal(cur.toordinal() + 30), last)
            q = urllib.parse.urlencode({"from": cur.isoformat(), "to": chunk_end.isoformat(),
                                        "include_drafts": "true"})
            out.extend(self.call("GET", f"/menus?{q}")["data"])
            cur = date.fromordinal(chunk_end.toordinal() + 1)
        return out

    def import_menus(self, menus: list[dict]) -> list[dict]:
        return self.call("POST", "/menus/import", {"menus": menus})["data"]


# --------------------------------------------------------------------------- compare
def norm_meals(meals: list[dict], *, from_server: bool) -> list[tuple]:
    out = []
    for m in meals:
        cat = m.get("category")
        if from_server and isinstance(cat, dict):
            cat = cat.get("name")
        al = m.get("allergens")
        out.append((
            m["name"].casefold(),
            (cat or "").casefold(),
            None if al is None else tuple(sorted(al)),
            m.get("description") or "",
            m.get("allergen_note") or "",
        ))
    return sorted(out)


def is_up_to_date(wanted: dict, existing: dict | None) -> bool:
    if existing is None:
        return False
    if existing.get("status") != wanted.get("status", "published"):
        return False
    if (existing.get("title") or "") != (wanted.get("title") or ""):
        return False
    if (existing.get("note") or "") != (wanted.get("note") or ""):
        return False
    return norm_meals(wanted["meals"], from_server=False) == norm_meals(existing["meals"], from_server=True)


# --------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="parse and compare, but do not submit")
    ap.add_argument("--pdf", help="PDF file or URL (default: BSZBI_PDF_URL)")
    ap.add_argument("-v", "--verbose", action="store_true", help="print every parsed meal")
    args = ap.parse_args()

    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    env = os.environ.get
    source = args.pdf or env("BSZBI_PDF_URL", DEFAULT_PDF_URL)
    status = env("MENU_STATUS", "published")
    if status not in ("published", "draft"):
        raise SystemExit("MENU_STATUS must be published or draft")
    period_map = parse_period_map(env("PERIOD_MAP", DEFAULT_PERIOD_MAP))

    log(f"Reading {source}")
    combine_on = env("COMBINE", "false").strip().lower() in ("1", "true", "yes", "on", "igen")
    # When COMBINE is off, COMBINE_COLUMNS is not even read.
    combine = (frozenset(c.strip() for c in env("COMBINE_COLUMNS", "Reggeli").split(",") if c.strip())
               if combine_on else frozenset())
    menus, title = parse_pdf(fetch_pdf(source), period_map, combine)
    if not menus:
        log("No menus found in the PDF (layout changed?). Nothing sent.")
        return 2
    for m in menus:
        m["status"] = status
    log(f"{title}: {len(menus)} menus, {sum(len(m['meals']) for m in menus)} meals")
    if args.verbose:
        for m in menus:
            log(f"  {m['menu_date']} {m['meal_period']}")
            for meal in m["meals"]:
                log(f"    [{meal['category']}] {meal['name']}  {meal['allergens']}")

    missing = [k for k in ("KOLIKAJA_BASE", "KOLIKAJA_DORMITORY_ID", "KOLIKAJA_API_KEY") if not env(k)]
    if missing:
        if args.dry_run:
            log("Server settings not configured; parsed only.")
            return 0
        raise SystemExit("Missing settings: " + ", ".join(missing))
    api = Api(env("KOLIKAJA_BASE"), env("KOLIKAJA_DORMITORY_ID"), env("KOLIKAJA_API_KEY"))

    dates = sorted({m["menu_date"] for m in menus})
    existing = {(m["menu_date"], m["meal_period"]): m for m in api.list_menus(dates[0], dates[-1])}

    todo = []
    for m in menus:
        key = (m["menu_date"], m["meal_period"])
        if is_up_to_date(m, existing.get(key)):
            continue
        todo.append(m)
        log(f"  {'new   ' if key not in existing else 'differs'} {key[0]} {key[1]}")

    if not todo:
        log("Server is already up to date. Nothing to send.")
        return 0
    if args.dry_run:
        log(f"Dry run: would send {len(todo)} menus.")
        return 0

    for i in range(0, len(todo), MAX_MENUS_PER_REQUEST):
        for r in api.import_menus(todo[i:i + MAX_MENUS_PER_REQUEST]):
            log(f"  {r['menu_date']} {r['meal_period']}: {r['outcome']} "
                f"(+{r['meals_created']} ~{r['meals_updated']} -{r['meals_removed']})")

    # read back and verify what we sent actually landed
    after = {(m["menu_date"], m["meal_period"]): m for m in api.list_menus(dates[0], dates[-1])}
    bad = [f"{m['menu_date']} {m['meal_period']}" for m in todo if not is_up_to_date(m, after.get((m['menu_date'], m['meal_period'])))]
    if bad:
        log("WARNING: server data still differs after import for: " + ", ".join(bad))
        return 1
    log(f"Done: {len(todo)} menus submitted and verified.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, urllib.error.URLError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
