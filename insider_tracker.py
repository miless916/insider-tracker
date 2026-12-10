#!/usr/bin/env python3
"""
Insider Buy Tracker
-------------------
Scans SEC EDGAR for new Form 4 filings, keeps only genuine open-market
insider PURCHASES (transaction code "P"), applies your filters, flags
cluster buying, and emails you a clean daily digest.

Data source: SEC EDGAR daily form indexes + the Form 4 XML inside each filing.
No API key needed. The SEC requires a descriptive User-Agent (your name + email)
and asks that you stay under 10 requests/second.

Usage:
    python insider_tracker.py              # normal run (sends email if creds set)
    python insider_tracker.py --dry-run    # no email, writes digests/latest.html
    python insider_tracker.py --days 7     # look back 7 days instead of config value
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import smtplib
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state.json"
CSV_PATH = ROOT / "data" / "insider_buys.csv"
HISTORY_BASE = ROOT / "data" / "insider_history.csv.gz"   # built once from your dataset (export_history.py)
HISTORY_LIVE = ROOT / "data" / "insider_history_live.csv"  # new buys appended by the tracker each run
DIGEST_PATH = ROOT / "digests" / "latest.html"
INDUSTRY_CACHE = ROOT / "data" / "issuer_industry.json"  # issuer_cik -> SEC SIC code + description
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:0>10}.json"

SEC_ARCHIVES = "https://www.sec.gov/Archives/"
REQUEST_PAUSE = 0.2  # seconds between requests (~5 req/s, well under SEC's 10/s limit)

TOP_TITLES = re.compile(r"\b(CEO|CFO|COO|PRESIDENT|CHIEF EXECUTIVE|CHIEF FINANCIAL|CHAIR)", re.I)

# Standardized role groups, numbered by seniority so they sort correctly.
_RE_CEO = re.compile(r"\bCEO\b|CHIEF EXECUTIVE|PRINCIPAL EXECUTIVE", re.I)
_RE_CFO = re.compile(r"\bCFO\b|CHIEF FINANCIAL|PRINCIPAL FINANCIAL", re.I)
_RE_CHAIR = re.compile(r"\bCHAIR", re.I)
_RE_PRES = re.compile(r"(?<!VICE )(?<!VICE-)\bPRESIDENT\b|\bCOO\b|CHIEF OPERATING", re.I)


def role_group(owners: list[dict]) -> str:
    """Most senior standardized role across all reporting owners."""
    titles = " | ".join(o.get("officer_title", "") for o in owners)
    if _RE_CEO.search(titles):
        return "1 CEO"
    if _RE_CFO.search(titles):
        return "2 CFO"
    if _RE_CHAIR.search(titles):
        return "3 Chair"
    if _RE_PRES.search(titles):
        return "4 President/COO"
    if any(o.get("is_officer") for o in owners):
        return "5 Other officer"
    if any(o.get("is_director") for o in owners):
        return "6 Director"
    if any(o.get("is_ten_pct") for o in owners):
        return "7 10% owner"
    return "8 Other"

DEFAULT_CONFIG = {
    "lookback_days": 4,
    "min_value": 50000,
    "include_directors": True,
    "include_officers": True,
    "include_ten_pct_owners_only": False,
    "exclude_10b5_1": True,
    "include_amendments": False,
    "cluster_window_days": 30,
    "cluster_min_insiders": 2,
    "cluster_min_value": 100000,
    "watchlist": [],
    "watchlist_only": False,
    "send_empty_digest": False,
    "max_filings_per_run": 6000,
    # Routine vs opportunistic (Cohen, Malloy & Pomorski 2012 style)
    "classify_trades": True,
    "classify_lookback_years": 3,       # prior full calendar years examined
    "classify_per_issuer": False,       # False = insider-level (as in the paper); True = insider x company
    "opportunistic_only": False,        # True = digest shows only opportunistic buys
    "show_unclassified": True,          # include buys with too little history to classify
    # Industry: SEC SIC code per issuer, cached in data/issuer_industry.json
    "industry_backfill_per_run": 1000,  # max older issuers looked up per run (~0.2s each)
}


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def sec_get(url: str, user_agent: str, retries: int = 5) -> str | None:
    """GET a URL from sec.gov politely. Returns text, or None if missing."""
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    for attempt in range(retries):
        try:
            time.sleep(REQUEST_PAUSE)
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                # SEC answers 403 for files that don't exist yet (e.g. a daily index
                # not published, or a holiday), so only warn for filing documents.
                if e.code == 403 and "daily-index" not in url:
                    print(f"  403 from SEC for {url} - check your SEC_USER_AGENT", file=sys.stderr)
                return None
            if e.code in (429, 500, 502, 503, 504):
                wait = 2 ** (attempt + 1)
                print(f"  HTTP {e.code}, retrying in {wait}s: {url}", file=sys.stderr)
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as e:
            wait = 2 ** (attempt + 1)
            print(f"  network error ({e}), retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)
    return None


# --------------------------------------------------------------------------- #
# Discovering Form 4 filings
# --------------------------------------------------------------------------- #
def daily_index_url(day: dt.date) -> str:
    qtr = (day.month - 1) // 3 + 1
    return f"{SEC_ARCHIVES}edgar/daily-index/{day.year}/QTR{qtr}/form.{day:%Y%m%d}.idx"


def parse_daily_index(text: str, include_amendments: bool) -> list[dict]:
    """Return unique Form 4 filings from an EDGAR form.YYYYMMDD.idx file.

    Each Form 4 is listed once per filer (issuer AND insider), so we
    de-duplicate on the accession number.
    """
    wanted = {"4", "4/A"} if include_amendments else {"4"}
    filings, seen = [], set()
    started = False
    for line in text.splitlines():
        if not started:
            if line.startswith("----"):
                started = True
            continue
        parts = line.split()
        if len(parts) < 5 or parts[0] not in wanted:
            continue
        path = parts[-1]
        if not path.startswith("edgar/"):
            continue
        accession = path.rsplit("/", 1)[-1].replace(".txt", "")
        if accession in seen:
            continue
        seen.add(accession)
        filings.append({
            "form": parts[0],
            "accession": accession,
            "path": path,
            "filed": parts[-2],
        })
    return filings


# --------------------------------------------------------------------------- #
# Parsing a Form 4
# --------------------------------------------------------------------------- #
def _txt(el: ET.Element | None, path: str) -> str:
    if el is None:
        return ""
    node = el.find(path)
    if node is None:
        return ""
    val = node.find("value")
    target = val if val is not None else node
    return (target.text or "").strip()


def _bool(s: str) -> bool:
    return s.strip().lower() in ("1", "true", "y", "yes")


def _num(s: str) -> float | None:
    try:
        return float(s.replace(",", ""))
    except (ValueError, AttributeError):
        return None


def extract_xml(submission_text: str) -> str | None:
    m = re.search(r"<XML>\s*(.*?)\s*</XML>", submission_text, re.S | re.I)
    if not m:
        return None
    xml = m.group(1).strip()
    return xml if "ownershipDocument" in xml else None


def parse_form4(xml_text: str) -> dict | None:
    """Turn Form 4 XML into a dict with issuer, owner(s) and purchase rows."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None

    issuer = root.find("issuer")
    footnotes = {
        fn.get("id"): (fn.text or "").strip()
        for fn in root.findall("footnotes/footnote")
    }

    owners = []
    for ro in root.findall("reportingOwner"):
        rel = ro.find("reportingOwnerRelationship")
        owners.append({
            "name": _txt(ro, "reportingOwnerId/rptOwnerName"),
            "cik": _txt(ro, "reportingOwnerId/rptOwnerCik").lstrip("0"),
            "is_director": _bool(_txt(rel, "isDirector")),
            "is_officer": _bool(_txt(rel, "isOfficer")),
            "is_ten_pct": _bool(_txt(rel, "isTenPercentOwner")),
            "is_other": _bool(_txt(rel, "isOther")),
            "officer_title": _txt(rel, "officerTitle"),
        })

    plan_flag = _bool(_txt(root, "aff10b5One"))

    purchases = []
    for tx in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        code = _txt(tx, "transactionCoding/transactionCode").upper()
        if code != "P":
            continue
        shares = _num(_txt(tx, "transactionAmounts/transactionShares"))
        price = _num(_txt(tx, "transactionAmounts/transactionPricePerShare"))
        after = _num(_txt(tx, "postTransactionAmounts/sharesOwnedFollowingTransaction"))
        fn_ids = [f.get("id") for f in tx.iter() if f.tag == "footnoteId"]
        fn_text = " ".join(footnotes.get(i, "") for i in fn_ids)
        purchases.append({
            "date": _txt(tx, "transactionDate"),
            "security": _txt(tx, "securityTitle"),
            "shares": shares or 0.0,
            "price": price or 0.0,
            "shares_after": after,
            "direct": _txt(tx, "ownershipNature/directOrIndirectOwnership") or "D",
            "plan": plan_flag or bool(re.search(r"10b5-?1", fn_text, re.I)),
        })

    return {
        "issuer_cik": _txt(issuer, "issuerCik").lstrip("0"),
        "issuer_name": _txt(issuer, "issuerName"),
        "ticker": _txt(issuer, "issuerTradingSymbol").upper(),
        "owners": owners,
        "purchases": purchases,
    }


def summarize_buy(doc: dict, filing: dict) -> dict | None:
    """Collapse all P rows in one filing into a single buy record."""
    rows = [p for p in doc["purchases"] if p["shares"] > 0 and p["price"] > 0]
    if not rows:
        return None
    shares = sum(p["shares"] for p in rows)
    value = sum(p["shares"] * p["price"] for p in rows)
    after_vals = [p["shares_after"] for p in rows if p["shares_after"] is not None]
    shares_after = max(after_vals) if after_vals else None
    pct_increase = None
    if shares_after is not None and shares_after - shares > 0:
        pct_increase = round(shares / (shares_after - shares) * 100, 1)

    o = doc["owners"]
    roles = []
    if any(x["is_officer"] for x in o):
        titles = [x["officer_title"] for x in o if x["officer_title"]]
        roles.append(titles[0] if titles else "Officer")
    if any(x["is_director"] for x in o):
        roles.append("Director")
    if any(x["is_ten_pct"] for x in o):
        roles.append("10% Owner")
    if any(x["is_other"] for x in o) and not roles:
        roles.append("Other")

    acc_nodash = filing["accession"].replace("-", "")
    cik_dir = filing["path"].split("/")[2]
    return {
        "filed": filing["filed"],
        "trade_date": min(p["date"] for p in rows),
        "ticker": doc["ticker"],
        "issuer": doc["issuer_name"],
        "issuer_cik": doc["issuer_cik"],
        "insider": "; ".join(x["name"] for x in o),
        "owner_cik": o[0]["cik"] if o else "",
        "role": ", ".join(roles),
        "role_group": role_group(o),
        "joint_filing": len(o) > 1,
        "joint_with": "; ".join(x["name"] for x in o[1:]),
        "is_officer": any(x["is_officer"] for x in o),
        "is_director": any(x["is_director"] for x in o),
        "is_ten_pct": any(x["is_ten_pct"] for x in o),
        "top_exec": bool(TOP_TITLES.search(" ".join(x["officer_title"] for x in o))),
        "shares": shares,
        "avg_price": value / shares,
        "value": value,
        "shares_after": shares_after,
        "pct_increase": pct_increase,
        "plan": any(p["plan"] for p in rows),
        "accession": filing["accession"],
        "form": filing["form"],
        "url": f"{SEC_ARCHIVES}edgar/data/{cik_dir}/{acc_nodash}/{filing['accession']}-index.htm",
    }


# --------------------------------------------------------------------------- #
# Routine vs opportunistic classification
# --------------------------------------------------------------------------- #
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def load_history(per_issuer: bool) -> dict:
    """key -> set of (year, month) with at least one open-market BUY.

    key is owner_cik, or (owner_cik, issuer_cik) when per_issuer is True.
    Reads the one-time base file from your dataset plus the live file the
    tracker keeps appending to.
    """
    import gzip
    hist: dict = {}
    sources = []
    if HISTORY_BASE.exists():
        sources.append(gzip.open(HISTORY_BASE, "rt", newline="", encoding="utf-8"))
    if HISTORY_LIVE.exists():
        sources.append(HISTORY_LIVE.open(newline="", encoding="utf-8"))
    for fh in sources:
        with fh:
            for r in csv.DictReader(fh):
                if r.get("direction", "P").upper() != "P":
                    continue
                owner = r["owner_cik"].lstrip("0")
                key = (owner, r["issuer_cik"].lstrip("0")) if per_issuer else owner
                ym = r["year_month"]  # "YYYY-MM"
                hist.setdefault(key, set()).add((int(ym[:4]), int(ym[5:7])))
    return hist


def classify(owner_cik: str, issuer_cik: str, trade_date: str, hist: dict, cfg: dict) -> tuple[str, str]:
    """Return (label, reason) for a buy, using only PRIOR calendar years.

    routine       - bought in the same calendar month in each of the N prior years
    opportunistic - bought in each of the N prior years, but no repeating month
    unclassified  - didn't buy in every one of the N prior years (incl. first-time buyers)
    """
    n = cfg["classify_lookback_years"]
    key = (owner_cik, issuer_cik) if cfg["classify_per_issuer"] else owner_cik
    year = int(trade_date[:4])
    prior = [year - k for k in range(n, 0, -1)]
    yms = hist.get(key, set())
    months_by_year = {y: {m for (yy, m) in yms if yy == y} for y in prior}

    if not yms:
        return "unclassified", "No prior open-market buys on record"
    missing = [y for y in prior if not months_by_year[y]]
    if missing:
        return "unclassified", f"No buys in {', '.join(map(str, missing))} (needs {n} straight years)"
    common = set.intersection(*months_by_year.values())
    if common:
        mnames = "/".join(MONTHS[m - 1] for m in sorted(common))
        return "routine", f"Bought every {mnames} in {prior[0]}–{prior[-1]}"
    return "opportunistic", f"Bought each year {prior[0]}–{prior[-1]}, no repeating month"


def append_live_history(buys: list[dict]) -> None:
    HISTORY_LIVE.parent.mkdir(parents=True, exist_ok=True)
    new = not HISTORY_LIVE.exists()
    with HISTORY_LIVE.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["owner_cik", "issuer_cik", "year_month", "direction"])
        for b in buys:
            if b["owner_cik"]:
                w.writerow([b["owner_cik"], b["issuer_cik"], b["trade_date"][:7], "P"])


# --------------------------------------------------------------------------- #
# Filtering & clusters
# --------------------------------------------------------------------------- #
def passes_filters(b: dict, cfg: dict) -> bool:
    if b["value"] < cfg["min_value"]:
        return False
    if cfg["exclude_10b5_1"] and b["plan"]:
        return False
    watch = {t.upper() for t in cfg["watchlist"]}
    if cfg["watchlist_only"] and b["ticker"] not in watch:
        return False
    role_ok = (
        (cfg["include_officers"] and b["is_officer"])
        or (cfg["include_directors"] and b["is_director"])
        or (cfg["include_ten_pct_owners_only"] and b["is_ten_pct"])
    )
    return role_ok


def purchase_key(b: dict) -> tuple:
    """Same company, trade date, share count and price = the same purchase."""
    return (b["issuer_cik"], b["trade_date"], round(b["shares"]), round(b["avg_price"], 4))


def mark_joint(new_buys: list[dict], others: list[dict]) -> None:
    """Flag buys that are one purchase reported in separate Form 4s by related
    insiders (e.g. an executive and their family trust)."""
    by_key: dict[tuple, list[dict]] = {}
    for b in others + new_buys:
        by_key.setdefault(purchase_key(b), []).append(b)
    for b in new_buys:
        partners = {x["insider"] for x in by_key[purchase_key(b)]
                    if x["owner_cik"] != b["owner_cik"] and x["insider"] != b["insider"]}
        if partners:
            b["joint_filing"] = True
            names = [n for n in b["joint_with"].split("; ") if n] + sorted(partners)
            b["joint_with"] = "; ".join(dict.fromkeys(names))


def find_clusters(history: list[dict], cfg: dict, today: dt.date) -> dict:
    """issuer_cik -> cluster summary, using buys filed within the window.

    Joint filers of the same purchase count as ONE buyer and their dollars
    count once, so a cluster means genuinely separate buyers."""
    cutoff = today - dt.timedelta(days=cfg["cluster_window_days"])
    by_issuer: dict[str, list[dict]] = {}
    for b in history:
        if dt.datetime.strptime(b["filed"], "%Y%m%d").date() >= cutoff:
            by_issuer.setdefault(b["issuer_cik"], []).append(b)
    clusters = {}
    for cik, buys in by_issuer.items():
        purchases = {}
        for b in buys:
            purchases.setdefault(purchase_key(b), b)
        # group purchases into buyers: a buyer is a set of names that co-filed
        buyer_groups: list[set] = []
        for b in purchases.values():
            names = {b["insider"]} | {n for n in b.get("joint_with", "").split("; ") if n}
            hit = next((g for g in buyer_groups if g & names), None)
            if hit is None:
                buyer_groups.append(set(names))
            else:
                hit |= names
        insiders = {b["insider"] for b in buys}
        total = sum(b["value"] for b in purchases.values())
        if len(buyer_groups) >= cfg["cluster_min_insiders"] and total >= cfg["cluster_min_value"]:
            clusters[cik] = {
                "ticker": buys[0]["ticker"],
                "issuer": buys[0]["issuer"],
                "insiders": sorted(insiders),
                "buyers": len(buyer_groups),
                "total": total,
            }
    return clusters


# --------------------------------------------------------------------------- #
# State, CSV, email
# --------------------------------------------------------------------------- #
def load_json(path: Path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def save_state(state: dict, today: dt.date, cfg: dict) -> None:
    keep_after = today - dt.timedelta(days=max(cfg["cluster_window_days"], cfg["lookback_days"]) + 15)
    state["buys"] = [
        b for b in state["buys"]
        if dt.datetime.strptime(b["filed"], "%Y%m%d").date() >= keep_after
    ]
    seen_cut = (today - dt.timedelta(days=cfg["lookback_days"] + 10)).strftime("%Y%m%d")
    state["seen"] = {k: v for k, v in state["seen"].items() if v >= seen_cut}
    STATE_PATH.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")


# Spreadsheet columns, in reading order (record-keeping columns last).
# New columns go at the END so existing CSVs and the Google Sheet keep their layout.
OUTPUT_FIELDS = ["trade_date", "ticker", "company", "insider", "role_group", "title",
                 "trade_type", "reason", "value", "shares", "avg_price", "stake_increase_pct",
                 "joint_filing", "joint_with", "cluster", "filing", "filed",
                 "owner_cik", "issuer_cik", "accession", "sic", "industry"]


# --------------------------------------------------------------------------- #
# Industry (SEC SIC code) per issuer
# --------------------------------------------------------------------------- #
def lookup_industries(ciks, ua: str, cache: dict, limit: int | None = None) -> int:
    """Fill cache[cik] = {"sic", "industry"} from SEC's submissions API for CIKs not
    cached yet. Failed lookups stay uncached and are retried next run. Returns # fetched."""
    todo = [c for c in dict.fromkeys(str(c).lstrip("0") for c in ciks) if c and c not in cache]
    if limit is not None:
        todo = todo[:limit]
    for c in todo:
        text = sec_get(SUBMISSIONS_URL.format(cik=c), ua)
        if text is None:
            continue
        try:
            j = json.loads(text)
        except ValueError:
            continue
        cache[c] = {"sic": str(j.get("sic") or ""), "industry": (j.get("sicDescription") or "").strip()}
    return len(todo)


def backfill_csv_industry(cache: dict) -> int:
    """Fill sic/industry on existing CSV rows from the cache. Returns # rows filled."""
    if not CSV_PATH.exists():
        return 0
    with CSV_PATH.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    filled = 0
    for r in rows:
        info = cache.get((r.get("issuer_cik") or "").lstrip("0"))
        if info and not r.get("sic") and info["sic"]:
            r["sic"], r["industry"] = info["sic"], info["industry"]
            filled += 1
    if filled:
        _write_csv(rows)
    return filled


def _write_csv(rows: list[dict]) -> None:
    with CSV_PATH.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=OUTPUT_FIELDS, extrasaction="ignore", restval="")
        w.writeheader()
        w.writerows(rows)


def _iso(yyyymmdd: str) -> str:
    return f"{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}" if len(yyyymmdd) == 8 else yyyymmdd


def output_row(b: dict, clusters: dict) -> dict:
    """One clean, rounded spreadsheet row for a buy."""
    return {
        "trade_date": b["trade_date"],
        "ticker": b["ticker"],
        "company": b["issuer"],
        "insider": b["insider"],
        "role_group": b.get("role_group", ""),
        "title": b["role"],
        "trade_type": b.get("trade_type", ""),
        "reason": b.get("trade_type_reason", "").replace("–", "-"),
        "value": round(b["value"]),
        "shares": round(b["shares"]),
        "avg_price": round(b["avg_price"], 2),
        "stake_increase_pct": "" if b["pct_increase"] is None else round(b["pct_increase"], 1),
        "joint_filing": "yes" if b.get("joint_filing") else "",
        "joint_with": b.get("joint_with", ""),
        "cluster": "yes" if b["issuer_cik"] in clusters else "",
        "filing": b["url"],
        "filed": _iso(b["filed"]),
        "owner_cik": b["owner_cik"],
        "issuer_cik": b["issuer_cik"],
        "accession": b["accession"],
        "sic": b.get("sic", ""),
        "industry": b.get("industry", ""),
    }


def append_csv(rows: list[dict]) -> None:
    """Append to data/insider_buys.csv. utf-8-sig so Excel reads it correctly."""
    CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    if CSV_PATH.exists():
        with CSV_PATH.open(encoding="utf-8-sig", newline="") as f:
            header = next(csv.reader(f), [])
        if header != OUTPUT_FIELDS and header and set(header) <= set(OUTPUT_FIELDS):
            # older layout missing some columns -> rewrite in place with blanks
            with CSV_PATH.open(encoding="utf-8-sig", newline="") as f:
                _write_csv(list(csv.DictReader(f)))
        elif header != OUTPUT_FIELDS:  # unknown layout -> keep it aside, start fresh
            CSV_PATH.rename(CSV_PATH.with_name(f"insider_buys_old_{dt.date.today():%Y%m%d}.csv"))
    new = not CSV_PATH.exists()
    with CSV_PATH.open("a", newline="", encoding="utf-8-sig" if new else "utf-8") as f:
        w = csv.DictWriter(f, fieldnames=OUTPUT_FIELDS)
        if new:
            w.writeheader()
        w.writerows(rows)


# --------------------------------------------------------------------------- #
# Google Sheet sync
# --------------------------------------------------------------------------- #
def _sheet_link(sheet_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"


def format_sheet(ws) -> None:
    """One-time formatting when the header is first written: frozen bold header,
    filter dropdowns on every column, number formats, colour-coded trade type."""
    sid = ws.id
    col = {name: i for i, name in enumerate(OUTPUT_FIELDS)}

    def cols(name):
        return {"sheetId": sid, "startRowIndex": 1, "startColumnIndex": col[name], "endColumnIndex": col[name] + 1}

    def numfmt(name, pattern, kind="NUMBER"):
        return {"repeatCell": {"range": cols(name),
                               "cell": {"userEnteredFormat": {"numberFormat": {"type": kind, "pattern": pattern}}},
                               "fields": "userEnteredFormat.numberFormat"}}

    def color(text, hex_bg):
        rgb = {k: int(hex_bg[i:i + 2], 16) / 255 for k, i in (("red", 0), ("green", 2), ("blue", 4))}
        return {"addConditionalFormatRule": {"index": 0, "rule": {
            "ranges": [cols("trade_type")],
            "booleanRule": {"condition": {"type": "TEXT_EQ", "values": [{"userEnteredValue": text}]},
                            "format": {"backgroundColor": rgb}}}}}

    requests = [
        {"updateSheetProperties": {"properties": {"sheetId": sid, "gridProperties": {"frozenRowCount": 1}},
                                   "fields": "gridProperties.frozenRowCount"}},
        {"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 0, "endRowIndex": 1},
                        "cell": {"userEnteredFormat": {"textFormat": {"bold": True},
                                                       "backgroundColor": {"red": 0.93, "green": 0.93, "blue": 0.93}}},
                        "fields": "userEnteredFormat(textFormat,backgroundColor)"}},
        {"setBasicFilter": {"filter": {"range": {"sheetId": sid, "startColumnIndex": 0,
                                                 "endColumnIndex": len(OUTPUT_FIELDS)}}}},
        numfmt("trade_date", "yyyy-mm-dd", "DATE"),
        numfmt("filed", "yyyy-mm-dd", "DATE"),
        numfmt("value", "$#,##0", "CURRENCY"),
        numfmt("shares", "#,##0"),
        numfmt("avg_price", "$#,##0.00", "CURRENCY"),
        numfmt("stake_increase_pct", "0.0\"%\""),
        color("opportunistic", "d1fae5"),
        color("routine", "e5e7eb"),
        color("unclassified", "fef3c7"),
        {"autoResizeDimensions": {"dimensions": {"sheetId": sid, "dimension": "COLUMNS",
                                                 "startIndex": 0, "endIndex": len(OUTPUT_FIELDS)}}},
    ]
    ws.spreadsheet.batch_update({"requests": requests})


def sync_to_sheet(rows: list[dict]) -> bool:
    """Append rows to the Google Sheet. Returns True on success (or if not set up)."""
    sheet_id = os.environ.get("GOOGLE_SHEET_ID", "").strip()
    creds_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if not (sheet_id and creds_json):
        print("Google Sheet not configured - skipping sheet sync.")
        return True
    if not rows:
        return True
    try:
        import gspread
        gc = gspread.service_account_from_dict(json.loads(creds_json))
        ws = gc.open_by_key(sheet_id).sheet1
        header = ws.row_values(1)
        if not header:
            ws.update([OUTPUT_FIELDS], "A1")
            format_sheet(ws)
        elif header != OUTPUT_FIELDS and OUTPUT_FIELDS[:len(header)] == header:
            ws.update([OUTPUT_FIELDS], "A1")  # new columns were added at the end
        values = []
        for r in rows:
            v = [r[k] for k in OUTPUT_FIELDS]
            v[OUTPUT_FIELDS.index("filing")] = f'=HYPERLINK("{r["filing"]}","Filing")'
            values.append(v)
        ws.append_rows(values, value_input_option="USER_ENTERED", table_range="A1")
        print(f"Added {len(rows)} rows to Google Sheet")
        return True
    except Exception as e:  # never lose a run over the sheet; retry next time
        print(f"Google Sheet sync failed ({type(e).__name__}: {e}) - will retry next run", file=sys.stderr)
        return False


def fmt_money(x: float) -> str:
    if x >= 1e6:
        return f"${x / 1e6:,.2f}M"
    if x >= 1e3:
        return f"${x / 1e3:,.0f}K"
    return f"${x:,.0f}"


def type_cell(b: dict, badge: dict, css_td: str) -> str:
    label, fg, bg = badge.get(b.get("trade_type", ""), ("-", "#6b7280", "#fff"))
    return (f'<td style="{css_td}"><span style="background:{bg};color:{fg};padding:2px 7px;'
            f'border-radius:10px;font-size:12px;font-weight:600">{label}</span><br>'
            f'<span style="color:#6b7280;font-size:11px">{escape(b.get("trade_type_reason", ""))}</span></td>')


def build_html(buys: list[dict], clusters: dict, cfg: dict, run_date: dt.date) -> str:
    watch = {t.upper() for t in cfg["watchlist"]}
    total = sum(b["value"] for b in buys)
    css_td = "padding:6px 10px;border-bottom:1px solid #e5e7eb;font-size:13px;"
    css_th = css_td + "text-align:left;background:#f3f4f6;font-weight:600;"

    parts = [
        '<div style="font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#111827;max-width:900px">',
        f'<h2 style="margin:0 0 4px">Insider buys: {run_date:%a %b %d, %Y}</h2>',
        f'<p style="margin:0 0 16px;color:#6b7280;font-size:13px">{len(buys)} open-market purchases '
        f'≥ {fmt_money(cfg["min_value"])} · {fmt_money(total)} total'
        f'{" · 10b5-1 plan trades excluded" if cfg["exclude_10b5_1"] else ""}</p>',
    ]
    sheet_id = os.environ.get("GOOGLE_SHEET_ID", "").strip()
    if sheet_id:
        parts.append(f'<p style="margin:0 0 16px;font-size:13px">📊 <a href="{_sheet_link(sheet_id)}">'
                     "Open the full Insider Buys sheet</a> to sort and filter every buy so far.</p>")

    active = {b["issuer_cik"] for b in buys}
    hot = [c for cik, c in clusters.items() if cik in active]
    if hot:
        parts.append('<h3 style="margin:16px 0 6px">🔥 Cluster buying '
                     f'({cfg["cluster_min_insiders"]}+ insiders, last {cfg["cluster_window_days"]} days)</h3>')
        parts.append('<table style="border-collapse:collapse;width:100%">')
        parts.append(f'<tr><th style="{css_th}">Ticker</th><th style="{css_th}">Company</th>'
                     f'<th style="{css_th}">Insiders</th><th style="{css_th}">Total</th></tr>')
        for c in sorted(hot, key=lambda c: -c["total"]):
            parts.append(
                f'<tr><td style="{css_td}"><b>{escape(c["ticker"])}</b></td>'
                f'<td style="{css_td}">{escape(c["issuer"])}</td>'
                f'<td style="{css_td}">{c["buyers"]}: {escape(", ".join(c["insiders"]))}</td>'
                f'<td style="{css_td}">{fmt_money(c["total"])}</td></tr>')
        parts.append("</table>")

    if buys:
        parts.append('<h3 style="margin:20px 0 6px">All qualifying buys</h3>')
        parts.append('<table style="border-collapse:collapse;width:100%">')
        classified = any("trade_type" in b for b in buys)
        hdr = ["Ticker", "Insider", "Role"] + (["Type"] if classified else []) + \
              ["Value", "Shares @ Avg", "Stake +", "Traded", ""]
        badge = {
            "opportunistic": ("Opportunistic", "#065f46", "#d1fae5"),
            "routine": ("Routine", "#374151", "#e5e7eb"),
            "unclassified": ("Unclassified", "#92400e", "#fef3c7"),
        }
        parts.append("<tr>" + "".join(f'<th style="{css_th}">{h}</th>' for h in hdr) + "</tr>")
        for b in buys:
            tags = []
            if b["issuer_cik"] in clusters:
                tags.append("🔥")
            if b["top_exec"]:
                tags.append("⭐")
            if b["ticker"] in watch:
                tags.append("👀")
            if b.get("joint_filing"):
                tags.append("🤝")
            stake = f'{b["pct_increase"]:.0f}%' if b["pct_increase"] is not None else "new"
            parts.append(
                "<tr>"
                f'<td style="{css_td}"><b>{escape(b["ticker"] or "?")}</b> {"".join(tags)}<br>'
                f'<span style="color:#6b7280;font-size:12px">{escape(b["issuer"])}</span></td>'
                f'<td style="{css_td}">{escape(b["insider"])}</td>'
                f'<td style="{css_td}">{escape(b["role"])}</td>'
                + (type_cell(b, badge, css_td) if classified else "") +
                f'<td style="{css_td}"><b>{fmt_money(b["value"])}</b></td>'
                f'<td style="{css_td}">{b["shares"]:,.0f} @ ${b["avg_price"]:,.2f}</td>'
                f'<td style="{css_td}">{stake}</td>'
                f'<td style="{css_td}">{b["trade_date"]}</td>'
                f'<td style="{css_td}"><a href="{b["url"]}">Filing</a></td>'
                "</tr>")
        parts.append("</table>")
        parts.append('<p style="color:#6b7280;font-size:12px;margin-top:12px">'
                     "🔥 cluster · ⭐ CEO/CFO/President/Chair · 👀 watchlist · 🤝 joint filing · "
                     "Stake + = shares bought as % of prior holdings"
                     + ("<br>Routine = insider bought in the same calendar month in each of the prior "
                        f'{cfg["classify_lookback_years"]} years · Opportunistic = bought each of those years with no '
                        "repeating month · Unclassified = not enough history" if classified else "")
                     + "</p>")
    else:
        parts.append("<p>No qualifying insider purchases in this window.</p>")

    parts.append("</div>")
    return "\n".join(parts)


def send_email(html: str, subject: str) -> None:
    user = os.environ.get("GMAIL_USER")
    pw = os.environ.get("GMAIL_APP_PASSWORD")
    to = os.environ.get("EMAIL_TO") or user
    if not (user and pw):
        print("GMAIL_USER / GMAIL_APP_PASSWORD not set - skipping email.")
        return
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    msg.attach(MIMEText(html, "html"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(user, pw)
        s.sendmail(user, [a.strip() for a in to.split(",")], msg.as_string())
    print(f"Email sent to {to}")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="don't send email")
    ap.add_argument("--days", type=int, help="override lookback_days")
    args = ap.parse_args()

    cfg = {**DEFAULT_CONFIG, **load_json(CONFIG_PATH, {})}
    if args.days:
        cfg["lookback_days"] = args.days

    ua = os.environ.get("SEC_USER_AGENT", "").strip()
    if not ua or "@" not in ua:
        print("Set SEC_USER_AGENT to 'Your Name your@email.com' (SEC requirement).", file=sys.stderr)
        return 1

    state = load_json(STATE_PATH, {"seen": {}, "buys": []})
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=-5))).date()

    # 1. discover filings
    filings = []
    for i in range(cfg["lookback_days"], -1, -1):
        day = today - dt.timedelta(days=i)
        if day.weekday() >= 5:
            continue
        idx = sec_get(daily_index_url(day), ua)
        if idx is None:
            print(f"{day}: no index (not published yet, or market holiday)")
            continue
        found = parse_daily_index(idx, cfg["include_amendments"])
        new = [f for f in found if f["accession"] not in state["seen"]]
        print(f"{day}: {len(found)} Form 4s, {len(new)} new")
        filings.extend(new)
    filings = filings[: cfg["max_filings_per_run"]]

    # 2. fetch + parse each filing
    new_buys, all_buys = [], []
    for n, f in enumerate(filings, 1):
        if n % 100 == 0:
            print(f"  parsed {n}/{len(filings)}")
        text = sec_get(SEC_ARCHIVES + f["path"], ua)
        if text is None:
            continue  # leave unseen, retry next run
        state["seen"][f["accession"]] = f["filed"]
        xml = extract_xml(text)
        doc = parse_form4(xml) if xml else None
        if not doc:
            continue
        buy = summarize_buy(doc, f)
        if buy:
            all_buys.append(buy)
            if passes_filters(buy, cfg):
                new_buys.append(buy)

    # 2b. routine vs opportunistic, judged against history BEFORE today's buys
    if cfg["classify_trades"]:
        hist = load_history(cfg["classify_per_issuer"])
        if not hist:
            print("No insider history found - run export_history.py to enable classification.")
        for b in new_buys:
            b["trade_type"], b["trade_type_reason"] = classify(
                b["owner_cik"], b["issuer_cik"], b["trade_date"], hist, cfg)
        if cfg["opportunistic_only"]:
            new_buys = [b for b in new_buys if b["trade_type"] == "opportunistic"]
        elif not cfg["show_unclassified"]:
            new_buys = [b for b in new_buys if b["trade_type"] != "unclassified"]
        append_live_history(all_buys)  # every P buy, not just filtered ones

    # 3. joint filings, clusters, output
    mark_joint(new_buys, all_buys + state["buys"])
    state["buys"].extend(new_buys)
    clusters = find_clusters(state["buys"], cfg, today)
    type_rank = {"opportunistic": 0, "unclassified": 1, "routine": 2}
    new_buys.sort(key=lambda b: (b["issuer_cik"] not in clusters,
                                 type_rank.get(b.get("trade_type", ""), 1),
                                 not b["top_exec"], -b["value"]))

    print(f"{len(new_buys)} qualifying buys, {len(clusters)} active clusters")
    html = build_html(new_buys, clusters, cfg, today)
    DIGEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    DIGEST_PATH.write_text(html, encoding="utf-8")
    # industry codes: today's buys first, then backfill older CSV rows a batch at a time
    industry_cache = load_json(INDUSTRY_CACHE, {})
    lookup_industries([b["issuer_cik"] for b in new_buys], ua, industry_cache)
    for b in new_buys:
        b.update(industry_cache.get(b["issuer_cik"].lstrip("0"), {}))
    rows = [output_row(b, clusters) for b in sorted(new_buys, key=lambda b: b["trade_date"], reverse=True)]
    append_csv(rows)
    if CSV_PATH.exists():
        with CSV_PATH.open(encoding="utf-8-sig", newline="") as f:
            old_ciks = [r.get("issuer_cik", "") for r in csv.DictReader(f) if not r.get("sic")]
        n = lookup_industries(old_ciks, ua, industry_cache, limit=cfg["industry_backfill_per_run"])
        filled = backfill_csv_industry(industry_cache)
        if n or filled:
            print(f"Industry codes: looked up {n} issuers, filled {filled} older rows")
    INDUSTRY_CACHE.parent.mkdir(parents=True, exist_ok=True)
    INDUSTRY_CACHE.write_text(json.dumps(industry_cache, indent=0, sort_keys=True), encoding="utf-8")
    if args.dry_run:
        print("Dry run - not touching the Google Sheet.")
    else:
        pending = state.get("sheet_pending", []) + rows
        state["sheet_pending"] = [] if sync_to_sheet(pending) else pending
    save_state(state, today, cfg)

    if args.dry_run:
        print(f"Dry run - digest written to {DIGEST_PATH}")
    elif new_buys or cfg["send_empty_digest"]:
        n_cl = sum(1 for b in new_buys if b["issuer_cik"] in clusters)
        subject = f"Insider buys {today:%b %d}: {len(new_buys)} buys" + (f", {n_cl} in clusters 🔥" if n_cl else "")
        send_email(html, subject)
    return 0


if __name__ == "__main__":
    sys.exit(main())
