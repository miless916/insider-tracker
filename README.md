# Insider Buy Tracker

Emails you a clean digest every weekday morning of **open-market insider purchases** pulled from SEC Form 4 filings.

Built by Miles Nienstadt (Lafayette College, Math-Economics '27). It runs automatically on GitHub Actions and surfaced the CEO buying behind my [Matador Resources (MTDR) initiation report](https://github.com/miless916/mtdr-equity-research).

**What it does**
- Reads EDGAR's daily index of every Form 4 filed (about 1,000–1,500 a day).
- Parses each filing's XML and keeps only code **P** (open-market purchase). Grants, option exercises, gifts and sales are dropped.
- Filters by dollar size, insider role and 10b5-1 plan trades.
- Flags 🔥 **cluster buys**: 2+ different insiders at the same company buying within 30 days, worth $100K+ combined.
- Marks ⭐ CEO/CFO/President/Chair buys and 👀 watchlist tickers, and shows how much the insider grew their stake.
- Appends every qualifying buy to `data/insider_buys.csv`, which builds a dataset you can backtest later.

## Setup (about 10 minutes)

1. **Create a GitHub repo** (private is fine) and upload all of these files, keeping the folder structure (`.github/workflows/insider-tracker.yml` has to be at that exact path).

2. **Make a Gmail app password.** Turn on 2-Step Verification for your Google account, go to *Google Account → Security → App passwords*, create one called "insider tracker" and copy the 16-character code.

3. **Add repo secrets.** Go to *Settings → Secrets and variables → Actions → New repository secret*:

   | Secret | Value |
   |---|---|
   | `SEC_USER_AGENT` | `Your Name youremail@example.com` (the SEC requires a name and email) |
   | `GMAIL_USER` | the Gmail address that sends the digest |
   | `GMAIL_APP_PASSWORD` | the 16-character app password |
   | `EMAIL_TO` | where the digest goes (can be the same address; separate several with commas) |

4. **Test it.** Open the *Actions* tab → *Insider buy tracker* → **Run workflow**. The first run checks about the last 4 days, so it takes roughly 10–15 minutes. After that it runs on its own Mon–Fri at 6:30am ET (7:30am during daylight time).

## Google Sheet (all buys in one place)

Every qualifying buy is added as a row to a Google Sheet. The first run sets it up: the header row is frozen, every column has filter/sort dropdowns, $ amounts are formatted, the filing links are clickable and trade types are color-coded. The daily email links to the sheet.

Columns: `trade_date · ticker · company · insider · role_group · title · trade_type · reason · value · shares · avg_price · stake_increase_pct · joint_filing · joint_with · cluster · filing · filed · owner_cik · issuer_cik · accession · sic · industry`

`sic` and `industry` are the company's SEC Standard Industrial Classification code and its description (for example `1311`, `Crude Petroleum & Natural Gas`), read from SEC's submissions API and cached in `data/issuer_industry.json`. Older rows are filled in automatically, up to `industry_backfill_per_run` companies per run (default 1000). In the Google Sheet the two columns are added to the header, but rows written before this change stay blank there; the CSV is backfilled.

- **role_group** standardizes titles and is numbered by seniority so it sorts correctly: `1 CEO`, `2 CFO`, `3 Chair`, `4 President/COO`, `5 Other officer`, `6 Director`, `7 10% owner`. Someone with several roles gets the most senior one.
- **joint_filing** marks one purchase reported by related insiders, e.g. an executive and their trust. Joint filers count as one buyer for 🔥 clusters.

Setup: create a Google service account, share the sheet with it and add two secrets, `GOOGLE_SHEET_ID` and `GOOGLE_SERVICE_ACCOUNT_JSON`. The setup guide walks through it. If those secrets aren't set, the tracker skips the sheet. If a sync fails, the rows are queued and retried on the next run.

The same rows are saved to `data/insider_buys.csv`, which opens correctly in Excel.

## Tuning (`config.json`)

| Setting | Default | Meaning |
|---|---|---|
| `min_value` | 50000 | Minimum dollar size of a buy |
| `exclude_10b5_1` | true | Drop pre-scheduled plan trades |
| `include_officers` / `include_directors` | true | Which insider roles count |
| `include_ten_pct_owners_only` | false | Include funds and big holders who aren't officers or directors |
| `cluster_window_days` / `cluster_min_insiders` / `cluster_min_value` | 30 / 2 / 100000 | Cluster definition |
| `watchlist` | [] | Tickers to tag with 👀, e.g. `["NVDA","AAPL"]` |
| `watchlist_only` | false | Only report watchlist tickers |
| `send_empty_digest` | false | Send an email even on days with no qualifying buys |
| `lookback_days` | 4 | Days of indexes to check each run (already-seen filings are skipped) |

## Routine vs. opportunistic labels

Each buy in the digest gets a label based on the insider's own buying history, using only **prior calendar years** (no look-ahead). The method follows Cohen, Malloy & Pomorski (2012), "Decoding Inside Information," *Journal of Finance* 67(3), which found that opportunistic insider trades predict future returns and routine ones do not:

- **Routine**: bought in the same calendar month in each of the 3 prior years (e.g. every March).
- **Opportunistic**: bought in each of the 3 prior years, with no repeating month.
- **Unclassified**: didn't buy in all 3 prior years, which includes first-time buyers.

Only buys count toward the pattern; sales don't. Opportunistic buys sort to the top of the digest.

**One-time setup:** the history comes from a historical Form 4 dataset. This repo's file was built from the SEC's free, public [Insider Transactions Data Sets](https://www.sec.gov/data-research/sec-markets-data/insider-transactions-data-sets). To rebuild it, run this on your own computer:

```bash
pip install pandas
python export_history.py path/to/your_form4_trades.dta     # .csv, .csv.gz and .parquet also work
```

This writes `data/insider_history.csv.gz`, a compact file with one row per insider, company, month and direction. Commit it to the repo. The script finds the owner CIK, issuer CIK, transaction date and transaction code columns automatically; if your names differ, pass them in with `--owner-col`, `--issuer-col`, `--date-col` or `--code-col`.

After that, the tracker appends every new open-market buy to `data/insider_history_live.csv`, so the history stays current without re-exporting.

| Setting | Default | Meaning |
|---|---|---|
| `classify_trades` | true | Turn labelling on or off |
| `classify_lookback_years` | 3 | Prior years examined |
| `classify_per_issuer` | false | false = insider-level, as in Cohen, Malloy & Pomorski; true = insider × company |
| `opportunistic_only` | false | Only email opportunistic buys |
| `show_unclassified` | true | Include buys without enough history |

## Running locally

```bash
export SEC_USER_AGENT="Your Name you@example.com"
python insider_tracker.py --dry-run      # writes digests/latest.html and sends no email
python tests/test_tracker.py             # offline test with fake filings
```

The core tracker uses only the Python standard library. Google Sheet sync needs `pip install gspread`.

## Notes
- EDGAR publishes each day's index in the evening, so a morning run covers the previous business day's filings.
- Form 4 is due within 2 business days of the trade, so "Traded" can be a day or two before "Filed".
- `state.json` remembers which filings were already processed and recent buys for cluster detection. The workflow commits it back to the repo after each run.
- This is a research and educational tool, not investment advice. All data comes from public SEC filings; check the linked filing before relying on any row.
