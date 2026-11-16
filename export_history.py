#!/usr/bin/env python3
"""
One-time export: turn your historical Form 4 dataset into the compact
history file the tracker uses to label new buys as routine or opportunistic.

Run this ON YOUR OWN COMPUTER (where the big dataset lives), then commit the
output file data/insider_history.csv.gz to the tracker repo.

    pip install pandas pyarrow          # pyarrow only needed for .parquet
    python export_history.py path/to/your_insider_trades.dta
    python export_history.py trades.csv --owner-col rptownercik --issuer-col issuercik \
        --date-col trans_date --code-col trans_code

Works with .csv, .csv.gz, .parquet and Stata .dta files. Column names are
auto-detected when they match common SEC / WRDS names; otherwise pass them in.

Output: one row per (owner_cik, issuer_cik, year_month, direction) for
open-market purchases (P) and sales (S). Usually only a few MB.
"""
import argparse
import sys
from pathlib import Path

import pandas as pd

CANDIDATES = {
    "owner": ["rptownercik", "rptowner_cik", "owner_cik", "reporting_owner_cik", "insider_cik", "ownercik"],
    "issuer": ["issuercik", "issuer_cik", "cik", "company_cik"],
    "date": ["trans_date", "transaction_date", "trandate", "trade_date", "transdate", "date"],
    "code": ["trans_code", "transaction_code", "trancode", "transcode", "code"],
}


def pick(cols, kind, override):
    if override:
        if override not in cols:
            sys.exit(f"Column '{override}' not found. Columns are: {list(cols)}")
        return override
    lower = {c.lower(): c for c in cols}
    for cand in CANDIDATES[kind]:
        if cand in lower:
            return lower[cand]
    sys.exit(f"Couldn't find the {kind} column. Pass --{kind}-col. Columns are: {list(cols)}")


def read_any(path: Path) -> pd.DataFrame:
    s = "".join(path.suffixes).lower()
    if s.endswith(".dta"):
        return pd.read_stata(path, convert_categoricals=False)
    if s.endswith(".parquet"):
        return pd.read_parquet(path)
    return pd.read_csv(path, dtype=str, low_memory=False)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input")
    ap.add_argument("--owner-col"); ap.add_argument("--issuer-col")
    ap.add_argument("--date-col"); ap.add_argument("--code-col")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "data" / "insider_history.csv.gz"))
    a = ap.parse_args()

    df = read_any(Path(a.input))
    print(f"Loaded {len(df):,} rows")
    oc = pick(df.columns, "owner", a.owner_col)
    ic = pick(df.columns, "issuer", a.issuer_col)
    dc = pick(df.columns, "date", a.date_col)
    cc = pick(df.columns, "code", a.code_col)
    print(f"Using owner={oc}, issuer={ic}, date={dc}, code={cc}")

    out = pd.DataFrame({
        "owner_cik": df[oc].astype(str).str.replace(r"\.0$", "", regex=True).str.lstrip("0"),
        "issuer_cik": df[ic].astype(str).str.replace(r"\.0$", "", regex=True).str.lstrip("0"),
        "date": pd.to_datetime(df[dc], errors="coerce", format="mixed"),
        "direction": df[cc].astype(str).str.strip().str.upper(),
    })
    out = out[out["direction"].isin(["P", "S"]) & out["date"].notna() & (out["owner_cik"] != "")]
    out["year_month"] = out["date"].dt.strftime("%Y-%m")
    out = (out[["owner_cik", "issuer_cik", "year_month", "direction"]]
           .drop_duplicates().sort_values(["owner_cik", "year_month"]))

    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    out.to_csv(a.out, index=False, compression="gzip")
    n_buy = (out["direction"] == "P").sum()
    print(f"Wrote {len(out):,} rows ({n_buy:,} buy-months, {out['owner_cik'].nunique():,} insiders) -> {a.out}")
    print(f"Date range: {out['year_month'].min()} to {out['year_month'].max()}")


if __name__ == "__main__":
    main()
