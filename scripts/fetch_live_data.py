#!/usr/bin/env python3
"""Fetch latest market & Fed liquidity data into data/liquidity.db and re-export live_board.json.

Sources (all free, public, no API key, no Yahoo 429 rate-limit):
  1. NY Fed Markets API (SOFR, EFFR, ON RRP, SRF)
  2. US Treasury Daily Yield Curve CSV (1M, 3M, 2Y, 10Y -> kink, 2s10s, 10y-3m)
  3. CNBC Batch Quote API (SPX, NDX, DJI, MOVE, VIX, DXY, US10Y, WTI, EURUSD, USDJPY, TLT, GLD, DBC, SMH, IGV)
  4. CBOE Official History CSVs (SKEW, VIX, VIX3M -> VIX/VIX3M)

Uses only Python standard library.
"""
import csv
import io
import json
import sqlite3
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DB_PATH = REPO / "data" / "liquidity.db"
EXPORT_SCRIPT = REPO / "scripts" / "export_board_json.py"

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def http_get(url: str, timeout: int = 15) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json,text/csv,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def http_json(url: str, timeout: int = 15):
    return json.loads(http_get(url, timeout=timeout).decode("utf-8"))


def parse_num(s) -> float | None:
    if s is None:
        return None
    txt = str(s).strip().replace(",", "").replace("%", "")
    if not txt or txt in ("None", "--", "N/A"):
        return None
    try:
        return float(txt)
    except ValueError:
        return None


def upsert_obs(cur, indicator_id: str, obs_date: str, freq: str, value: float, source: str, is_prelim: int = 0):
    cur.execute(
        """
        INSERT INTO series_observations (indicator_id, obs_date, freq, value, is_prelim, source)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(indicator_id, obs_date, freq) DO UPDATE SET
            value = excluded.value,
            is_prelim = excluded.is_prelim,
            source = excluded.source
        """,
        (indicator_id, obs_date, freq, value, is_prelim, source),
    )


def update_indicator_asof(cur, indicator_id: str, as_of: str):
    cur.execute("UPDATE indicators SET as_of = ? WHERE id = ?", (as_of, indicator_id))


def update_print(cur, key: str, value_num=None, value_text=None, as_of=None):
    if value_num is not None:
        cur.execute(
            "UPDATE board_prints SET value_num = ?, as_of = COALESCE(?, as_of) WHERE key = ?",
            (value_num, as_of, key),
        )
    elif value_text is not None:
        cur.execute(
            "UPDATE board_prints SET value_text = ?, as_of = COALESCE(?, as_of) WHERE key = ?",
            (value_text, as_of, key),
        )


def fetch_nyfed(cur, report: list):
    sofr_map, effr_map = {}, {}
    sofr_vols, sofr_disps = {}, {}
    try:
        j_sofr = http_json("https://markets.newyorkfed.org/api/rates/secured/sofr/last/10.json")
        for r in j_sofr.get("refRates", []):
            d, v = r.get("effectiveDate"), r.get("percentRate")
            if d and v is not None:
                sofr_map[d] = float(v)
            if d and r.get("volumeInBillions") is not None:
                sofr_vols[d] = float(r["volumeInBillions"]) / 1000.0
            if d and r.get("percentPercentile99") is not None and r.get("percentPercentile1") is not None:
                sofr_disps[d] = round((float(r["percentPercentile99"]) - float(r["percentPercentile1"])) * 100.0, 1)
    except Exception as e:
        report.append(f"[WARN] NYFed SOFR failed: {e}")

    try:
        j_effr = http_json("https://markets.newyorkfed.org/api/rates/unsecured/effr/last/10.json")
        for r in j_effr.get("refRates", []):
            d, v = r.get("effectiveDate"), r.get("percentRate")
            if d and v is not None:
                effr_map[d] = float(v)
    except Exception as e:
        report.append(f"[WARN] NYFed EFFR failed: {e}")

    iorb_row = cur.execute("SELECT value_num FROM board_prints WHERE key = 'iorb'").fetchone()
    iorb = float(iorb_row[0]) if iorb_row and iorb_row[0] is not None else 4.15

    if sofr_map:
        ld = max(sofr_map.keys())
        lv = sofr_map[ld]
        day_sp = round((lv - iorb) * 100.0, 1)
        update_print(cur, "sofr_fix", value_num=lv, as_of=ld)
        update_print(cur, "sofr_iorb_day", value_num=day_sp, as_of=ld)
        ym = ld[:7]
        cur_pk_row = cur.execute(
            "SELECT value FROM series_observations WHERE indicator_id='sofr_iorb' AND obs_date=?",
            (ym,),
        ).fetchone()
        month_sps = [round((v - iorb) * 100.0, 1) for d, v in sofr_map.items() if d.startswith(ym)]
        if month_sps:
            new_pk = max(month_sps)
            if cur_pk_row is None or new_pk > float(cur_pk_row[0]):
                upsert_obs(cur, "sofr_iorb", ym, "monthly", new_pk, "NYFed API")
                update_indicator_asof(cur, "sofr_iorb", ld)
        report.append(f"[NYFed] SOFR {ld} = {lv:.2f}% (SOFR-IORB = {day_sp:+.1f}bp)")
        if ld in sofr_vols:
            vol_t = round(sofr_vols[ld], 2)
            upsert_obs(cur, "sofr_vol", ym, "monthly", vol_t, "NYFed SOFR API")
            update_indicator_asof(cur, "sofr_vol", ld)
            report.append(f"[NYFed] SOFR Vol {ld} = ${vol_t:.2f}T")
        month_disps = [v for d, v in sofr_disps.items() if d.startswith(ym)]
        if month_disps:
            pk_disp = max(month_disps)
            cur_d_row = cur.execute(
                "SELECT value FROM series_observations WHERE indicator_id='sofr_disp' AND obs_date=?",
                (ym,),
            ).fetchone()
            if cur_d_row is None or pk_disp > float(cur_d_row[0]):
                upsert_obs(cur, "sofr_disp", ym, "monthly", pk_disp, "NYFed SOFR API")
                update_indicator_asof(cur, "sofr_disp", ld)
            report.append(f"[NYFed] SOFR P99-P1 {ld} = {sofr_disps.get(ld, pk_disp):.1f}bp (month peak {max(pk_disp, float(cur_d_row[0]) if cur_d_row else 0):.1f}bp)")

    if effr_map:
        ld = max(effr_map.keys())
        lv = effr_map[ld]
        upsert_obs(cur, "effr", ld[:7], "monthly", lv, "NYFed API")
        update_indicator_asof(cur, "effr", ld)
        report.append(f"[NYFed] EFFR {ld} = {lv:.2f}%")

    common_dates = sorted(set(sofr_map.keys()) & set(effr_map.keys()))
    for d in common_dates:
        if d >= "2026-12-10":
            sp = round((sofr_map[d] - effr_map[d]) * 100.0, 1)
            upsert_obs(cur, "daily_sofr_effr", d, "daily", sp, "NYFed API")
    if common_dates:
        ld = common_dates[-1]
        update_indicator_asof(cur, "daily_sofr_effr", ld)
        report.append(f"[NYFed] SOFR-EFFR {ld} = {(sofr_map[ld]-effr_map[ld])*100:+.1f}bp")

    # ON RRP
    try:
        j_rrp = http_json("https://markets.newyorkfed.org/api/rp/reverserepo/all/results/last/5.json")
        ops = j_rrp.get("repo", {}).get("operations", [])
        if ops:
            ld = max(o["operationDate"] for o in ops if o.get("operationDate"))
            day_ops = [o for o in ops if o.get("operationDate") == ld]
            total_b = round(sum(float(o.get("totalAmtAccepted", 0)) for o in day_ops) / 1e9, 3)
            upsert_obs(cur, "on_rrp", ld[:7], "monthly", round(total_b, 2), "NYFed RRP API")
            update_indicator_asof(cur, "on_rrp", ld)
            report.append(f"[NYFed] ON RRP {ld} = ${total_b:.3f}B")
    except Exception as e:
        report.append(f"[WARN] NYFed ON RRP failed: {e}")

    # SRF (last 90 operations -> daily series + latest print)
    try:
        j_repo = http_json("https://markets.newyorkfed.org/api/rp/repo/all/results/last/90.json")
        ops = j_repo.get("repo", {}).get("operations", [])
        if ops:
            by_day = {}
            for o in ops:
                d = o.get("operationDate")
                if not d:
                    continue
                by_day[d] = by_day.get(d, 0.0) + float(o.get("totalAmtAccepted", 0) or 0)
            for d, amt in sorted(by_day.items()):
                upsert_obs(cur, "daily_srf", d, "daily", round(amt / 1e9, 3), "NYFed SRF API")
            ld = max(by_day.keys())
            total_b = round(by_day[ld] / 1e9, 3)
            cur.execute(
                """
                INSERT INTO indicators (id, name, short_name, unit, decimals, freq, category, stage_group, hi_bad, warn_threshold, crit_threshold, mode, source, as_of, rule_text)
                VALUES ('daily_srf', 'SRF 常备回购用量（日度）', 'SRF 用量', '$B', 2, 'daily', 'stage2', '3', 1, 15.0, 40.0, 'standard', 'NY Fed Markets API', ?, '警戒 ≥ $15B · 击穿 ≥ $40B')
                ON CONFLICT(id) DO UPDATE SET
                    as_of = excluded.as_of,
                    source = excluded.source,
                    warn_threshold = excluded.warn_threshold,
                    crit_threshold = excluded.crit_threshold,
                    rule_text = excluded.rule_text
                """,
                (ld,),
            )
            update_print(cur, "srf_day", value_num=total_b, as_of=ld)
            pk_row = cur.execute("SELECT value_num FROM board_prints WHERE key = 'srf_peak'").fetchone()
            if pk_row and pk_row[0] is not None and total_b > float(pk_row[0]):
                update_print(cur, "srf_peak", value_num=total_b, as_of=ld)
            report.append(f"[NYFed] SRF {ld} = ${total_b:.3f}B ({len(by_day)}d series)")
    except Exception as e:
        report.append(f"[WARN] NYFed SRF failed: {e}")


def fetch_treasury(cur, report: list):
    year = datetime.now().year
    url = (
        f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
        f"daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve&field_tdr_date_value={year}&page&_format=csv"
    )
    try:
        raw = http_get(url, timeout=20).decode("utf-8-sig")
        rows = []
        for r in csv.DictReader(io.StringIO(raw)):
            dt_str = (r.get("Date") or "").strip()
            if not dt_str:
                continue
            try:
                iso = datetime.strptime(dt_str, "%m/%d/%Y").strftime("%Y-%m-%d")
            except ValueError:
                continue
            rows.append((iso, r))
        rows.sort(key=lambda x: x[0])
        monthly_kink = {}
        for iso, r in rows:
            m1_k, m3_k = parse_num(r.get("1 Mo")), parse_num(r.get("3 Mo"))
            if m1_k is not None and m3_k is not None:
                kv = round((m1_k - m3_k) * 100.0, 1)
                ym_k = iso[:7]
                if ym_k not in monthly_kink or abs(kv) > abs(monthly_kink[ym_k]):
                    monthly_kink[ym_k] = kv
            if iso >= "2026-08-18":
                y30 = parse_num(r.get("30 Yr"))
                if y30 is not None:
                    upsert_obs(cur, "daily_tyx", iso, "daily", round(y30, 3), "US Treasury CMT")
        for ym_k, kv in sorted(monthly_kink.items()):
            upsert_obs(cur, "kink_1m3m", ym_k, "monthly", kv, "US Treasury CSV")
        if rows:
            update_indicator_asof(cur, "kink_1m3m", rows[-1][0])
        recent = [(iso, r) for iso, r in rows if iso >= "2026-12-10"]
        for iso, r in recent:
            m1, m3 = parse_num(r.get("1 Mo")), parse_num(r.get("3 Mo"))
            if m1 is not None and m3 is not None:
                upsert_obs(cur, "daily_kink_1m3m", iso, "daily", round((m1 - m3) * 100.0, 1), "US Treasury CSV")
            y10 = parse_num(r.get("10 Yr"))
            if y10 is not None and iso >= "2026-12-16":
                upsert_obs(cur, "daily_tnx", iso, "daily", round(y10, 3), "US Treasury CMT")
                update_indicator_asof(cur, "daily_tnx", iso)
        if recent:
            update_indicator_asof(cur, "daily_tyx", recent[-1][0])
        if recent:
            ld, lr = recent[-1]
            update_indicator_asof(cur, "daily_kink_1m3m", ld)
            ym = ld[:7]
            y10, y2, m3, m1 = parse_num(lr.get("10 Yr")), parse_num(lr.get("2 Yr")), parse_num(lr.get("3 Mo")), parse_num(lr.get("1 Mo"))
            if y10 is not None:
                upsert_obs(cur, "tsy_dur_10y", ym, "monthly", round(y10, 2), "US Treasury CSV")
                update_indicator_asof(cur, "tsy_dur_10y", ld)
            if y10 is not None and y2 is not None:
                upsert_obs(cur, "spread_10y2y", ym, "monthly", round((y10 - y2) * 100.0, 1), "US Treasury CSV")
                update_indicator_asof(cur, "spread_10y2y", ld)
            if y10 is not None and m3 is not None:
                upsert_obs(cur, "curve_10_3m", ym, "monthly", round((y10 - m3) * 100.0, 1), "US Treasury CSV")
                update_indicator_asof(cur, "curve_10_3m", ld)
            kink_s = f"{(m1-m3)*100:+.1f}bp" if (m1 is not None and m3 is not None) else "n/a"
            sp_s = f"{(y10-y2)*100:+.0f}bp" if (y10 is not None and y2 is not None) else "n/a"
            report.append(f"[Treasury] {ld}: 10Y={y10}%, 2Y={y2}% (2s10s={sp_s}), 1M-3M={kink_s}")
    except Exception as e:
        report.append(f"[WARN] US Treasury CSV failed: {e}")


def fetch_cnbc_batch(cur, report: list) -> dict:
    syms = ".MOVE|.DXY|.DJI|.SPX|.NDX|@CL.1|US10Y|EUR=|JPY=|GBP=|TLT|GLD|DBC|SMH|IGV|HYG|LQD|.VIX"
    url = (
        f"https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"
        f"?symbols={urllib.request.quote(syms)}&requestMethod=itv&noform=1&partnerId=2&fund=1&exthrs=1&output=json&events=1"
    )
    out = {}
    try:
        j = http_json(url, timeout=15)
        quotes = j.get("FormattedQuoteResult", {}).get("FormattedQuote", [])
        mapping = {
            ".SPX": ("daily_spx", 2),
            ".NDX": ("daily_ndx", 2),
            ".DJI": ("daily_dji", 2),
            ".MOVE": ("daily_move", 2),
            ".DXY": ("daily_dxy", 2),
            "@CL.1": ("daily_wti", 2),
            "EUR=": ("daily_eurusd", 4),
            "JPY=": ("daily_usdjpy", 3),
            "GBP=": ("daily_gbpusd", 4),
            "TLT": ("daily_tlt", 2),
            "GLD": ("daily_gld", 2),
            "DBC": ("daily_dbc", 2),
        }
        smh_v, igv_v, smh_d = None, None, None
        hyg_v, lqd_v, hyg_d = None, None, None
        for q in quotes:
            sym = q.get("symbol")
            val = parse_num(q.get("last"))
            lt = str(q.get("last_time") or "")
            obs_d = lt[:10] if len(lt) >= 10 and lt[4] == "-" else None
            if not obs_d or val is None:
                continue
            out[sym] = (obs_d, val)
            if sym in mapping:
                ind_id, dec = mapping[sym]
                upsert_obs(cur, ind_id, obs_d, "daily", round(val, dec), f"CNBC {sym}")
                update_indicator_asof(cur, ind_id, obs_d)
                report.append(f"[CNBC] {sym:6s} ({ind_id}) {obs_d} = {round(val, dec)}")
            if sym == ".MOVE":
                upsert_obs(cur, "move_pk", obs_d[:7], "monthly", round(val, 1), "CNBC .MOVE")
                update_indicator_asof(cur, "move_pk", obs_d)
            if sym == ".VIX":
                upsert_obs(cur, "vix", obs_d[:7], "monthly", round(val, 2), "CNBC .VIX")
                update_indicator_asof(cur, "vix", obs_d)
                report.append(f"[CNBC] .VIX   (vix) {obs_d} = {round(val, 2)}")
            if sym == "SMH":
                smh_v, smh_d = val, obs_d
            if sym == "IGV":
                igv_v = val
            if sym == "HYG":
                hyg_v, hyg_d = val, obs_d
            if sym == "LQD":
                lqd_v = val
        if smh_v and igv_v and smh_d:
            ratio = round(smh_v / igv_v, 3)
            upsert_obs(cur, "ai_smh_igv", smh_d, "daily", ratio, "CNBC SMH/IGV")
            update_indicator_asof(cur, "ai_smh_igv", smh_d)
            report.append(f"[CNBC] SMH/IGV {smh_d} = {ratio:.3f} ({smh_v}/{igv_v})")
        if hyg_v and lqd_v and hyg_d:
            hl = round(hyg_v / lqd_v, 3)
            upsert_obs(cur, "hyg_lqd", hyg_d[:7], "monthly", hl, "CNBC HYG/LQD")
            update_indicator_asof(cur, "hyg_lqd", hyg_d)
            report.append(f"[CNBC] HYG/LQD {hyg_d} = {hl:.3f} ({hyg_v}/{lqd_v})")
    except Exception as e:
        report.append(f"[WARN] CNBC batch failed: {e}")
    return out


def fetch_cboe_csv(url: str, val_col: str) -> dict:
    raw = http_get(url, timeout=15).decode("utf-8-sig")
    out = {}
    for r in csv.DictReader(io.StringIO(raw)):
        d = (r.get("DATE") or "").strip()
        v = parse_num(r.get(val_col))
        if not d or v is None:
            continue
        try:
            iso = datetime.strptime(d, "%m/%d/%Y").strftime("%Y-%m-%d")
            out[iso] = v
        except ValueError:
            continue
    return out


def fetch_cboe(cur, cnbc_out: dict, report: list):
    # SKEW
    try:
        skew_map = fetch_cboe_csv("https://cdn.cboe.com/api/global/us_indices/daily_prices/SKEW_History.csv", "SKEW")
        if skew_map:
            for d, v in sorted(skew_map.items()):
                if d >= "2026-12-15":
                    upsert_obs(cur, "daily_skew", d, "daily", round(v, 2), "CBOE CSV")
            ld = max(skew_map.keys())
            upsert_obs(cur, "cboe_skew", ld[:7], "monthly", round(skew_map[ld], 2), "CBOE CSV")
            update_indicator_asof(cur, "daily_skew", ld)
            update_indicator_asof(cur, "cboe_skew", ld)
            report.append(f"[CBOE] SKEW {ld} = {round(skew_map[ld], 2)}")
    except Exception as e:
        report.append(f"[WARN] CBOE SKEW failed: {e}")

    # VIX & VIX3M -> VIX/VIX3M term structure
    try:
        vix_map = fetch_cboe_csv("https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv", "CLOSE")
        vix3m_map = fetch_cboe_csv("https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX3M_History.csv", "CLOSE")
        if ".VIX" in cnbc_out:
            cd, cv = cnbc_out[".VIX"]
            vix_map[cd] = cv
        common = sorted(set(vix_map.keys()) & set(vix3m_map.keys()))
        if common:
            ld = common[-1]
            ratio = round(vix_map[ld] / vix3m_map[ld], 3)
            upsert_obs(cur, "vix_term", ld[:7], "monthly", ratio, "CBOE/CNBC VIX/VIX3M")
            update_indicator_asof(cur, "vix_term", ld)
            report.append(f"[CBOE] VIX/VIX3M {ld} = {ratio:.3f} (VIX {vix_map[ld]:.2f} / VIX3M {vix3m_map[ld]:.2f})")
    except Exception as e:
        report.append(f"[WARN] CBOE VIX/VIX3M failed: {e}")


def fetch_treasurydirect_auctions(cur, report: list):
    """Fetch 10Y/20Y/30Y nominal Treasury auction dealer take % & bid-to-cover from TreasuryDirect."""
    try:
        rows = []
        for sec_type in ("Bond", "Note"):
            url = f"https://www.treasurydirect.gov/TA_WS/securities/auctioned?type={sec_type}&days=365&format=json"
            arr = http_json(url)
            for x in arr:
                orig = str(x.get("originalSecurityTerm") or x.get("securityTerm") or "")
                if not any(orig.startswith(t) for t in ("10-Year", "20-Year", "30-Year")):
                    continue
                if x.get("tips") == "Yes" or x.get("floatingRate") == "Yes":
                    continue
                ad = (x.get("competitiveAuctionCloseDate") or x.get("issueDate") or "")[:10]
                pd_a = x.get("primaryDealersCompetitiveParAwarded")
                dir_a = x.get("directBiddersCompetitiveParAwarded")
                ind_a = x.get("indirectBiddersCompetitiveParAwarded")
                btc = x.get("bidToCoverRatio")
                hy = x.get("highYield")
                if not (ad and pd_a and dir_a and ind_a and btc):
                    continue
                pd_f, dir_f, ind_f = float(pd_a), float(dir_a), float(ind_a)
                tot = pd_f + dir_f + ind_f
                if tot <= 0:
                    continue
                pd_pct = round(pd_f / tot * 100.0, 1)
                btc_f = round(float(btc), 2)
                hy_f = round(float(hy), 3) if hy else None
                term_short = orig.split("-")[0] + "Y"
                rows.append((ad, term_short, pd_pct, btc_f, hy_f))

        if not rows:
            report.append("[WARN] TreasuryDirect returned 0 long-end nominal auctions")
            return

        rows.sort(key=lambda r: (r[0], r[1]))
        # Deduplicate same auction date if multiple maturities settle same day (keep longer term)
        by_date = {}
        for r in rows:
            by_date[r[0]] = r
        # Clear legacy non-event tail(bp) placeholder points so series is pure PD take %
        cur.execute("DELETE FROM series_observations WHERE indicator_id = 'auction_tail' AND freq != 'event'")
        for ad, term_short, pd_pct, btc_f, hy_f in sorted(by_date.values()):
            upsert_obs(cur, "auction_tail", ad, "event", pd_pct, f"TreasuryDirect {term_short}")

        latest = sorted(by_date.values())[-1]
        ad, term_short, pd_pct, btc_f, hy_f = latest
        disp = f"包销 {pd_pct:.1f}% · BTC {btc_f:.2f}x"
        hy_str = f" HY {hy_f:.3f}% ·" if hy_f is not None else ""
        src_str = f"US TreasuryDirect 实时接口（{ad[5:]} {term_short}{hy_str} BTC {btc_f:.2f}x · 包销 {pd_pct:.1f}%）"
        cur.execute(
            """
            INSERT INTO indicators (id, name, short_name, unit, decimals, freq, category, stage_group, hi_bad, warn_threshold, crit_threshold, mode, source, as_of, rule_text)
            VALUES ('auction_tail', '美债长端拍卖包销比与认购倍数', '拍卖包销/BTC', '%', 1, 'event', 'stage1', '1', 1, 15.0, 20.0, 'standard', ?, ?, '警戒 > 15%（或 BTC < 2.3x）· 危机 > 20%')
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                short_name = excluded.short_name,
                unit = excluded.unit,
                decimals = excluded.decimals,
                hi_bad = excluded.hi_bad,
                warn_threshold = excluded.warn_threshold,
                crit_threshold = excluded.crit_threshold,
                mode = excluded.mode,
                source = excluded.source,
                as_of = excluded.as_of,
                rule_text = excluded.rule_text
            """,
            (src_str, ad),
        )
        cur.execute(
            """
            INSERT INTO board_prints (key, value_text, unit, as_of, category, description)
            VALUES ('auction_latest_display', ?, '%', ?, 'auction', '最新长端美债拍卖包销比与认购倍数')
            ON CONFLICT(key) DO UPDATE SET value_text = excluded.value_text, as_of = excluded.as_of
            """,
            (disp, ad),
        )
        report.append(f"[TreasuryDirect] {len(by_date)} auctions; latest {ad} {term_short}: {disp} (HY {hy_f}%)")
    except Exception as e:
        report.append(f"[WARN] TreasuryDirect auctions failed: {e}")


def main():
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    report = []

    # Ensure optional daily indicators exist in indicators table
    for iid, name, unit, dec, src in [
        ("daily_tyx", "30Y 美债收益率（日度）", "%", 3, "US Treasury CMT"),
        ("daily_gbpusd", "GBP/USD 汇率（日度）", "", 4, "CNBC GBP="),
    ]:
        cur.execute(
            """
            INSERT OR IGNORE INTO indicators (id, name, short_name, unit, decimals, freq, category, stage_group, mode, source)
            VALUES (?, ?, ?, ?, ?, 'daily', 'cross_asset', 'daily', 'standard', ?)
            """,
            (iid, name, name, unit, dec, src),
        )

    fetch_nyfed(cur, report)
    fetch_treasury(cur, report)
    fetch_treasurydirect_auctions(cur, report)
    cnbc_out = fetch_cnbc_batch(cur, report)
    fetch_cboe(cur, cnbc_out, report)

    # Update as_of_date to latest SPX trading date
    row = cur.execute("SELECT MAX(obs_date) FROM series_observations WHERE indicator_id = 'daily_spx'").fetchone()
    latest_mkt = row[0] if row and row[0] else datetime.now().strftime("%Y-%m-%d")
    update_print(cur, "as_of_date", value_text=latest_mkt, as_of=latest_mkt)
    cur.execute(
        "INSERT OR REPLACE INTO meta_info (key, value, updated_at) VALUES ('as_of_date', ?, ?)",
        (latest_mkt, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )

    con.commit()
    con.close()

    print(f"=== Fetch Summary ({datetime.now().strftime('%Y-%m-%d %H:%M:%S')}) ===")
    for line in report:
        print(" ", line)
    print(f"  [Meta] as_of_date -> {latest_mkt}")

    print("\n=== Re-exporting live_board.json ===")
    subprocess.run([sys.executable, str(EXPORT_SCRIPT)], check=True)


if __name__ == "__main__":
    main()
