#!/usr/bin/env python3
"""Backfill full-history daily series (2006-01 -> latest) into data/liquidity.db.

Uses INSERT OR IGNORE so existing live daily prints (e.g. 2026-08-18..latest) are preserved.
Sources:
  1. CBOE official daily CSVs: SKEW, VIX, VIX3M -> daily_skew, daily_vix, daily_vix_term
  2. NY Fed Markets API: SOFR & EFFR (2018-04 -> latest) -> daily_sofr_effr
  3. Yahoo Finance 20y 1d chart API: ^MOVE, ^GSPC, ^NDX, GLD, DX-Y.NYB, ^TNX, TLT, ZN=F
  4. US Treasury Daily Yield Curve CSVs (2006..current year): daily_kink_1m3m, daily_spread_10y2y, daily_tnx
"""
import csv
import io
import json
import sqlite3
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "liquidity.db"
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}


def http_get(url: str, timeout: int = 25) -> bytes:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def parse_num(s):
    if s is None:
        return None
    s = str(s).strip()
    if not s or s in ("N/A", "NA", ".", "null", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_date_any(s: str):
    s = s.strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None


def ensure_indicator(cur, iid, name, short_name, unit, decimals, source):
    cur.execute(
        """INSERT OR IGNORE INTO indicators
        (id, name, short_name, unit, decimals, freq, category, stage_group, hi_bad, mode, source, as_of)
        VALUES (?, ?, ?, ?, ?, 'daily', 'daily_hist', '0', 1, 'standard', ?, '')""",
        (iid, name, short_name, unit, decimals, source),
    )


def insert_many_ignore(cur, iid: str, rows: list[tuple[str, float]], source: str) -> int:
    before = cur.execute("SELECT COUNT(*) FROM series_observations WHERE indicator_id=?", (iid,)).fetchone()[0]
    cur.executemany(
        """INSERT OR IGNORE INTO series_observations
        (indicator_id, obs_date, freq, value, source, is_prelim)
        VALUES (?, ?, 'daily', ?, ?, 0)""",
        [(iid, d, v, source) for d, v in rows if d >= "2006-01-01" and v is not None],
    )
    after = cur.execute("SELECT COUNT(*) FROM series_observations WHERE indicator_id=?", (iid,)).fetchone()[0]
    return after - before


def fetch_cboe_daily(cur):
    print("[1/4] Fetching CBOE daily CSVs (SKEW, VIX, VIX3M)...")
    def load_csv(url, col):
        raw = http_get(url).decode("utf-8", errors="ignore")
        out = {}
        for row in csv.DictReader(io.StringIO(raw)):
            d = parse_date_any(row.get("DATE", ""))
            v = parse_num(row.get(col))
            if d and d >= "2006-01-01" and v is not None and v > 0:
                out[d] = v
        return out

    skew = load_csv("https://cdn.cboe.com/api/global/us_indices/daily_prices/SKEW_History.csv", "SKEW")
    vix = load_csv("https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv", "CLOSE")
    vix3m = load_csv("https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX3M_History.csv", "CLOSE")

    ensure_indicator(cur, "daily_vix", "VIX 恐慌指数（日度）", "VIX", "pt", 2, "CBOE CSV")
    ensure_indicator(cur, "daily_vix_term", "VIX/VIX3M 期限比（日度）", "VIX/VIX3M", "x", 3, "CBOE CSV")

    n_skew = insert_many_ignore(cur, "daily_skew", [(d, round(v, 2)) for d, v in skew.items()], "CBOE CSV")
    n_vix = insert_many_ignore(cur, "daily_vix", [(d, round(v, 2)) for d, v in vix.items()], "CBOE CSV")
    term_rows = [(d, round(vix[d] / vix3m[d], 3)) for d in sorted(vix3m.keys()) if d in vix and vix3m[d] > 0]
    n_term = insert_many_ignore(cur, "daily_vix_term", term_rows, "CBOE CSV")
    print(f"  +daily_skew: {n_skew}, +daily_vix: {n_vix}, +daily_vix_term: {n_term}")


def fetch_nyfed_daily(cur):
    print("[2/4] Fetching NY Fed daily SOFR & EFFR (2018-04 -> latest)...")
    sofr_map, effr_map = {}, {}
    for year in range(2018, datetime.now().year + 1):
        sd = f"{year}-01-01"
        ed = f"{year}-12-31"
        try:
            j1 = json.loads(http_get(f"https://markets.newyorkfed.org/api/rates/secured/sofr/search.json?startDate={sd}&endDate={ed}"))
            for r in j1.get("refRates", []):
                d, v = r.get("effectiveDate"), parse_num(r.get("percentRate"))
                if d and v is not None:
                    sofr_map[d] = v
        except Exception as e:
            print(f"  [WARN] SOFR {year}: {e}")
        try:
            j2 = json.loads(http_get(f"https://markets.newyorkfed.org/api/rates/unsecured/effr/search.json?startDate={sd}&endDate={ed}"))
            for r in j2.get("refRates", []):
                d, v = r.get("effectiveDate"), parse_num(r.get("percentRate"))
                if d and v is not None:
                    effr_map[d] = v
        except Exception as e:
            print(f"  [WARN] EFFR {year}: {e}")
    rows = [(d, round((sofr_map[d] - effr_map[d]) * 100.0, 1)) for d in sorted(sofr_map.keys()) if d in effr_map]
    n_sp = insert_many_ignore(cur, "daily_sofr_effr", rows, "NYFed API")
    print(f"  +daily_sofr_effr: {n_sp} (matched {len(rows)} days)")


def fetch_yahoo_series(sym: str) -> dict[str, float]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.request.quote(sym)}?range=22y&interval=1d"
    j = json.loads(http_get(url))
    res = j["chart"]["result"][0]
    ts = res.get("timestamp") or []
    closes = res["indicators"]["quote"][0].get("close") or []
    out = {}
    for t, c in zip(ts, closes):
        if c is None:
            continue
        d = datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d")
        if d >= "2006-01-01":
            out[d] = float(c)
    return out


def fetch_yahoo_daily(cur):
    print("[3/4] Fetching Yahoo Finance 20y daily series...")
    specs = [
        ("^MOVE", "daily_move", 2),
        ("^GSPC", "daily_spx", 2),
        ("^NDX", "daily_ndx", 2),
        ("GLD", "daily_gld", 2),
        ("DX-Y.NYB", "daily_dxy", 2),
        ("^TNX", "daily_tnx", 3),
        ("TLT", "daily_tlt", 2),
    ]
    fetched = {}
    for sym, iid, prec in specs:
        try:
            mp = fetch_yahoo_series(sym)
            fetched[iid] = mp
            n = insert_many_ignore(cur, iid, [(d, round(v, prec)) for d, v in mp.items()], f"Yahoo {sym}")
            print(f"  +{iid:16s} ({sym:8s}): {n:4d} (total fetched {len(mp)})")
        except Exception as e:
            print(f"  [WARN] Yahoo {sym}: {e}")

    # Compute TLT vs ZN=F 20-day rolling relative drift (%)
    try:
        zn = fetch_yahoo_series("ZN=F")
        tlt = fetched.get("daily_tlt", {})
        common = sorted(set(tlt.keys()) & set(zn.keys()))
        drift_rows = []
        for i in range(20, len(common)):
            d0, d1 = common[i - 20], common[i]
            if tlt[d0] > 0 and zn[d0] > 0:
                r_tlt = (tlt[d1] / tlt[d0] - 1.0) * 100.0
                r_zn = (zn[d1] / zn[d0] - 1.0) * 100.0
                drift_rows.append((d1, round(r_tlt - r_zn, 2)))
        n_dr = insert_many_ignore(cur, "daily_tlt_zn_drift", drift_rows, "Yahoo TLT/ZN=F")
        print(f"  +daily_tlt_zn_drift: {n_dr:4d}")
    except Exception as e:
        print(f"  [WARN] TLT-ZN drift: {e}")


def fetch_treasury_daily(cur):
    print("[4/4] Fetching US Treasury daily yield curve CSVs (2006 -> current)...")
    ensure_indicator(cur, "daily_spread_10y2y", "10Y-2Y 期限利差（日度）", "2s10s", "bp", 1, "US Treasury CSV")
    kink_rows, sp_rows, tnx_rows = [], [], []
    cur_year = datetime.now().year
    for year in range(2006, cur_year + 1):
        url = (
            f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
            f"daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve&field_tdr_date_value={year}&page&_format=csv"
        )
        try:
            raw = http_get(url, timeout=18).decode("utf-8", errors="ignore")
            for row in csv.DictReader(io.StringIO(raw)):
                d = parse_date_any(row.get("Date", ""))
                if not d:
                    continue
                m1 = parse_num(row.get("1 Mo"))
                m3 = parse_num(row.get("3 Mo"))
                y2 = parse_num(row.get("2 Yr"))
                y10 = parse_num(row.get("10 Yr"))
                if m1 is not None and m3 is not None:
                    kink_rows.append((d, round((m1 - m3) * 100.0, 1)))
                if y10 is not None and y2 is not None:
                    sp_rows.append((d, round((y10 - y2) * 100.0, 1)))
                if y10 is not None:
                    tnx_rows.append((d, round(y10, 3)))
        except Exception as e:
            print(f"  [WARN] Treasury {year}: {e}")
    n_k = insert_many_ignore(cur, "daily_kink_1m3m", kink_rows, "US Treasury CSV")
    n_s = insert_many_ignore(cur, "daily_spread_10y2y", sp_rows, "US Treasury CSV")
    n_t = insert_many_ignore(cur, "daily_tnx", tnx_rows, "US Treasury CSV")
    print(f"  +daily_kink_1m3m: {n_k}, +daily_spread_10y2y: {n_s}, +daily_tnx(fill): {n_t}")


def main():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    fetch_cboe_daily(cur)
    conn.commit()
    fetch_nyfed_daily(cur)
    conn.commit()
    fetch_yahoo_daily(cur)
    conn.commit()
    fetch_treasury_daily(cur)
    conn.commit()
    conn.close()
    print("Backfill complete!")


if __name__ == "__main__":
    main()
