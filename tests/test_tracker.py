"""Offline test: fakes EDGAR responses and runs the full pipeline.

Run with:  python tests/test_tracker.py
"""
import datetime as dt
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import insider_tracker as it  # noqa: E402


def form4(ticker, issuer, cik, owner, *, owner_cik=1, officer=True, director=False, title="Chief Executive Officer",
          code="P", shares=10000, price=25.0, after=50000, plan=False, ten_pct=False):
    return f"""<SEC-DOCUMENT>
<DOCUMENT><TYPE>4<TEXT>
<XML>
<?xml version="1.0"?>
<ownershipDocument>
  <schemaVersion>X0508</schemaVersion>
  <documentType>4</documentType>
  <aff10b5One>{1 if plan else 0}</aff10b5One>
  <issuer><issuerCik>{cik:010d}</issuerCik><issuerName>{issuer}</issuerName>
    <issuerTradingSymbol>{ticker}</issuerTradingSymbol></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerCik>{owner_cik:010d}</rptOwnerCik><rptOwnerName>{owner}</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship>
      <isDirector>{1 if director else 0}</isDirector><isOfficer>{1 if officer else 0}</isOfficer>
      <isTenPercentOwner>{1 if ten_pct else 0}</isTenPercentOwner><isOther>0</isOther>
      <officerTitle>{title if officer else ""}</officerTitle>
    </reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>2026-11-10</value></transactionDate>
      <transactionCoding><transactionFormType>4</transactionFormType>
        <transactionCode>{code}</transactionCode><equitySwapInvolved>0</equitySwapInvolved></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>{shares}</value></transactionShares>
        <transactionPricePerShare><value>{price}</value><footnoteId id="F1"/></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>{after}</value>
        </sharesOwnedFollowingTransaction></postTransactionAmounts>
      <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
  <footnotes><footnote id="F1">Weighted average price.</footnote></footnotes>
</ownershipDocument>
</XML>
</TEXT></DOCUMENT></SEC-DOCUMENT>"""


FILINGS = {
    # path: (submission text)
    "edgar/data/1001/0001-26-000001.txt": form4("ACME", "ACME CORP", 1001, "Smith John", owner_cik=101, shares=20000, price=12.5),
    "edgar/data/1001/0001-26-000002.txt": form4("ACME", "ACME CORP", 1001, "Doe Jane", owner_cik=102, officer=False, director=True,
                                                shares=8000, price=12.6, after=8000),
    "edgar/data/1002/0001-26-000003.txt": form4("BIGCO", "BIG CO INC", 1002, "Lee Ann", title="SVP Sales",
                                                shares=1000, price=30.0),  # $30K - under threshold
    "edgar/data/1003/0001-26-000004.txt": form4("SELL", "SELLER INC", 1003, "Ray Bob", code="S"),  # a sale
    "edgar/data/1004/0001-26-000005.txt": form4("PLAN", "PLANNED INC", 1004, "Kim Sue", plan=True),  # 10b5-1
    "edgar/data/1005/0001-26-000006.txt": form4("FUND", "FUNDED INC", 1005, "Big Fund LP", officer=False,
                                                ten_pct=True, shares=100000, price=5.0),  # 10% owner only
    "edgar/data/1006/0001-26-000007.txt": form4("NVTX", "NOVATEX INC", 1006, "Patel Raj", owner_cik=107, title="Chief Financial Officer",
                                                shares=5000, price=40.0, after=15000),
    # Joint filing: one purchase reported separately by an exec and his trust.
    # Two names, but ONE buyer -> must NOT create a cluster on its own.
    "edgar/data/1007/0001-26-000008.txt": form4("JNT", "JOINT CO", 1007, "Gray Tom", owner_cik=201,
                                                title="President and CEO", shares=30000, price=3.5),
    "edgar/data/1007/0001-26-000009.txt": form4("JNT", "JOINT CO", 1007, "Gray Family Trust", owner_cik=202,
                                                officer=False, director=True, shares=30000, price=3.5),
}


def fake_index(day):
    header = ("Description:           Daily Index of EDGAR Dissemination Feed by Form Type\n"
              "Form Type   Company Name                                                  CIK         Date Filed  File Name\n"
              + "-" * 140 + "\n")
    rows = []
    for path in FILINGS:
        cik = path.split("/")[2]
        # each Form 4 appears twice (issuer + reporting owner) in the real index
        rows.append(f"4           SOME COMPANY NAME                                             {cik}        {day:%Y%m%d}    {path}")
        rows.append(f"4           SOME INSIDER NAME                                             9999999     {day:%Y%m%d}    {path}")
    rows.append(f"10-K        UNRELATED CO                                                  12345       {day:%Y%m%d}    edgar/data/12345/x.txt")
    return header + "\n".join(rows)


def test_role_groups():
    def g(title, officer=True, director=False, ten=False):
        return it.role_group([{"officer_title": title, "is_officer": officer,
                               "is_director": director, "is_ten_pct": ten}])
    cases = {
        "Chief Executive Officer": "1 CEO", "PRESIDENT & CEO": "1 CEO", "Founder & CEO": "1 CEO",
        "Co-CEO": "1 CEO", "Chairman and CEO": "1 CEO", "EVP & Chief Financial Officer": "2 CFO",
        "CFO": "2 CFO", "Executive Chairman": "3 Chair", "Chairman of the Board": "3 Chair",
        "President": "4 President/COO", "Chief Operating Officer": "4 President/COO",
        "Senior Vice President, Sales": "5 Other officer", "Vice-President": "5 Other officer",
        "General Counsel": "5 Other officer",
    }
    for title, want in cases.items():
        assert g(title) == want, (title, g(title), want)
    assert g("", officer=False, director=True) == "6 Director"
    assert g("", officer=False, ten=True) == "7 10% owner"
    print("role groups OK")


def test_sheet_sync(rows):
    """Fake gspread to check the sheet gets a header, formatting and rows."""
    import types
    log = {"updates": [], "batch": [], "appended": []}

    class WS:
        id = 0
        def __init__(self):
            self.spreadsheet = types.SimpleNamespace(batch_update=lambda body: log["batch"].append(body))
        def row_values(self, i):
            return log["updates"][0][0] if log["updates"] else []
        def update(self, values, rng):
            log["updates"].append(values)
        def append_rows(self, values, value_input_option, table_range):
            assert value_input_option == "USER_ENTERED"
            log["appended"].extend(values)

    ws = WS()
    fake = types.ModuleType("gspread")
    fake.service_account_from_dict = lambda d: types.SimpleNamespace(
        open_by_key=lambda k: types.SimpleNamespace(sheet1=ws))
    sys.modules["gspread"] = fake
    os.environ["GOOGLE_SHEET_ID"] = "abc123"
    os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"] = '{"type": "service_account"}'
    out_rows = [{k: r[k] for k in it.OUTPUT_FIELDS} for r in rows]
    assert it.sync_to_sheet(out_rows)
    assert log["updates"] == [[it.OUTPUT_FIELDS]], "header written once"
    assert len(log["batch"]) == 1 and len(log["batch"][0]["requests"]) > 5, "formatting applied"
    assert len(log["appended"]) == len(out_rows)
    assert log["appended"][0][it.OUTPUT_FIELDS.index("filing")].startswith('=HYPERLINK("https://www.sec.gov')
    # second sync: header already there -> no re-format
    assert it.sync_to_sheet(out_rows[:1]) and len(log["batch"]) == 1
    # a sheet with an older, shorter header gets the new columns added to the header
    log["updates"][:] = [[it.OUTPUT_FIELDS[:-2]]]
    assert it.sync_to_sheet(out_rows[:1]) and log["updates"][-1] == [it.OUTPUT_FIELDS]
    # failure path returns False instead of crashing
    fake.service_account_from_dict = lambda d: (_ for _ in ()).throw(RuntimeError("auth failed"))
    assert it.sync_to_sheet(out_rows) is False
    del os.environ["GOOGLE_SHEET_ID"], os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]
    print("sheet sync OK")


def test_csv_migration(tmp):
    """An existing CSV without the industry columns is upgraded in place, then backfilled."""
    old_fields = it.OUTPUT_FIELDS[:-2]
    it.CSV_PATH = tmp / "migrate" / "insider_buys.csv"
    it.CSV_PATH.parent.mkdir(parents=True)
    with it.CSV_PATH.open("w", newline="", encoding="utf-8-sig") as f:
        f.write(",".join(old_fields) + "\n")
        f.write(",".join("7" if k == "issuer_cik" else "x" for k in old_fields) + "\n")
    it.append_csv([])
    import csv as _csv
    with it.CSV_PATH.open(encoding="utf-8-sig", newline="") as f:
        rows = list(_csv.DictReader(f))
    assert list(rows[0].keys()) == it.OUTPUT_FIELDS and rows[0]["sic"] == "" and rows[0]["ticker"] == "x"
    assert not list(it.CSV_PATH.parent.glob("insider_buys_old_*")), "old rows must not be set aside"
    assert it.backfill_csv_industry({"7": {"sic": "1311", "industry": "Crude Petroleum & Natural Gas"}}) == 1
    with it.CSV_PATH.open(encoding="utf-8-sig", newline="") as f:
        assert next(_csv.DictReader(f))["industry"] == "Crude Petroleum & Natural Gas"


def main():
    tmp = Path(tempfile.mkdtemp())
    it.STATE_PATH = tmp / "state.json"
    it.CSV_PATH = tmp / "data" / "insider_buys.csv"
    it.DIGEST_PATH = tmp / "digests" / "latest.html"
    it.REQUEST_PAUSE = 0
    it.HISTORY_BASE = tmp / "data" / "insider_history.csv.gz"
    it.HISTORY_LIVE = tmp / "data" / "insider_history_live.csv"
    it.INDUSTRY_CACHE = tmp / "data" / "issuer_industry.json"

    # Fake historical dataset in SEC-data-set style, then run the real exporter on it
    import subprocess, pandas as pd
    hist = pd.DataFrame([
        # Smith (101): buys every March 2023-2025 -> routine
        ("0000000101", "1001", "15-MAR-2023", "P"), ("0000000101", "1001", "02-MAR-2024", "P"),
        ("0000000101", "1001", "20-MAR-2025", "P"),
        # Doe (102): buys each year, different months -> opportunistic
        ("0000000102", "1001", "10-FEB-2023", "P"), ("0000000102", "1001", "11-JUN-2024", "P"),
        ("0000000102", "1001", "05-SEP-2025", "P"),
        # Doe's March SALES every year must NOT make her routine (same-direction only)
        ("0000000102", "1001", "01-MAR-2023", "S"), ("0000000102", "1001", "01-MAR-2024", "S"),
        ("0000000102", "1001", "01-MAR-2025", "S"),
        # Patel (107): only one old buy -> unclassified
        ("0000000107", "1006", "01-JAN-2021", "P"),
    ], columns=["RPTOWNERCIK", "ISSUERCIK", "TRANS_DATE", "TRANS_CODE"])
    hist.to_csv(tmp / "raw_history.csv", index=False)
    root = Path(__file__).resolve().parents[1]
    subprocess.run([sys.executable, str(root / "export_history.py"), str(tmp / "raw_history.csv"),
                    "--out", str(it.HISTORY_BASE)], check=True)

    calls = []
    served_index = []

    def fake_get(url, ua, retries=4):
        calls.append(url)
        if "daily-index" in url:
            if served_index:   # only serve one day's index
                return None
            served_index.append(url)
            # filed "yesterday", so state pruning and the cluster window behave as in a live run
            return fake_index(dt.datetime.now(dt.timezone(dt.timedelta(hours=-5))).date() - dt.timedelta(days=1))
        if "data.sec.gov/submissions/" in url:
            return '{"sic": "2834", "sicDescription": "Pharmaceutical Preparations"}'
        return FILINGS.get(url.replace(it.SEC_ARCHIVES, ""))

    it.sec_get = fake_get
    os.environ["SEC_USER_AGENT"] = "Test User test@example.com"
    sys.argv = ["insider_tracker.py", "--dry-run"]
    assert it.main() == 0

    import csv as _csv
    raw = it.CSV_PATH.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "CSV should have a UTF-8 BOM for Excel"
    with it.CSV_PATH.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(_csv.DictReader(fh))
    for r in rows:
        print({k: r[k] for k in ("trade_date", "ticker", "insider", "role_group", "trade_type", "value",
                                 "avg_price", "joint_filing", "joint_with", "cluster")})
    assert list(rows[0].keys()) == it.OUTPUT_FIELDS
    assert sorted(r["ticker"] for r in rows) == ["ACME", "ACME", "JNT", "JNT", "NVTX"]
    by = {r["insider"]: r for r in rows}
    assert {k: by[k]["trade_type"] for k in ("Smith John", "Doe Jane", "Patel Raj")} == \
        {"Smith John": "routine", "Doe Jane": "opportunistic", "Patel Raj": "unclassified"}
    assert by["Smith John"]["role_group"] == "1 CEO"
    assert by["Patel Raj"]["role_group"] == "2 CFO"
    assert by["Doe Jane"]["role_group"] == "6 Director"
    assert by["Gray Tom"]["joint_filing"] == "yes" and by["Gray Tom"]["joint_with"] == "Gray Family Trust"
    assert by["Gray Family Trust"]["joint_filing"] == "yes"
    assert by["Smith John"]["cluster"] == "yes", "ACME has 2 separate buyers -> cluster"
    assert by["Gray Tom"]["cluster"] == "", "joint filers are one buyer -> no cluster"
    assert by["Smith John"]["value"] == "250000" and by["Patel Raj"]["avg_price"] == "40.0"
    assert "-" in by["Smith John"]["reason"] and "\u2013" not in by["Smith John"]["reason"]
    assert all(r["sic"] == "2834" and r["industry"] == "Pharmaceutical Preparations" for r in rows)
    sub_calls = [c for c in calls if "data.sec.gov" in c]
    assert len(sub_calls) == len({r["issuer_cik"] for r in rows}), "one industry lookup per issuer"
    filing_fetches = [c for c in calls if "daily-index" not in c and "data.sec.gov" not in c]
    assert len(filing_fetches) == len(FILINGS), "duplicates in index should be fetched once"

    html = it.DIGEST_PATH.read_text(encoding="utf-8")
    assert "Cluster buying" in html and "ACME" in html and "🔥" in html and "🤝" in html
    assert "SELL" not in html and "PLAN" not in html and "FUND" not in html
    assert "Opportunistic" in html and "Routine" in html
    assert it.HISTORY_LIVE.exists() and "101" in it.HISTORY_LIVE.read_text(encoding="utf-8")

    # second run: nothing new should be fetched (state dedupes)
    calls.clear(); served_index.clear()
    assert it.main() == 0
    assert not [c for c in calls if "daily-index" not in c], "already-seen filings were re-fetched"

    test_role_groups()
    test_sheet_sync(rows)
    test_csv_migration(tmp)

    # copy digest out for preview
    out = Path(__file__).resolve().parents[1] / "tests" / "sample_digest.html"
    out.write_text(html, encoding="utf-8")
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
