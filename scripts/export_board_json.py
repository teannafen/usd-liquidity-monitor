#!/usr/bin/env python3
"""Export standardized static JSON bundles from data/liquidity.db.

Outputs:
  - data/live_board.json       (live dashboard single source of truth)
  - data/history_replays.json  (historical crises & special replay archives)

Uses only Python standard library.
"""
import json
import sqlite3
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DB_PATH = REPO / "data" / "liquidity.db"
LIVE_OUT = REPO / "data" / "live_board.json"
REPLAY_OUT = REPO / "data" / "history_replays.json"


def lri_clamp(v: float) -> float:
    return max(0.0, min(100.0, v))


def lri_zone(score: float) -> str:
    return "ok" if score < 40 else ("warn" if score < 70 else "bad")


def lri_sofr(bp: float) -> float:
    return lri_clamp(40.0 + 2.0 * bp)


def lri_move(m: float) -> float:
    if m < 100:
        return lri_clamp(m / 100.0 * 40.0)
    if m < 120:
        return 40.0 + (m - 100.0) / 20.0 * 30.0
    return lri_clamp(70.0 + (m - 120.0) / 40.0 * 30.0)


def lri_term(t: float) -> float:
    if t < 0.92:
        return lri_clamp(t / 0.92 * 40.0)
    if t < 1.0:
        return 40.0 + (t - 0.92) / 0.08 * 30.0
    return lri_clamp(70.0 + (t - 1.0) / 0.2 * 30.0)


def lri_skew(s: float) -> float:
    if s < 135:
        return lri_clamp(s / 135.0 * 40.0)
    if s < 145:
        return 40.0 + (s - 135.0) / 10.0 * 30.0
    return lri_clamp(70.0 + (s - 145.0) / 25.0 * 30.0)


def lri_basis(eur, jpy):
    legs = [x for x in (eur, jpy) if x is not None]
    if not legs:
        return None
    def leg(b):
        if b >= 0:
            return lri_clamp(40.0 - b)
        if b >= -30:
            return 40.0 + (-b)
        return lri_clamp(70.0 + (-30.0 - b) * 2.0)
    return max(leg(b) for b in legs)


def lri_cp(cp: float) -> float:
    if cp <= 0:
        return 0.0
    if cp < 15:
        return lri_clamp(cp / 15.0 * 40.0)
    if cp < 25:
        return 40.0 + (cp - 15.0) / 10.0 * 30.0
    return lri_clamp(70.0 + (cp - 25.0) / 15.0 * 30.0)


def compute_lri(sofr, move, term, skew, eur, jpy, cp):
    eq_score = 0.7 * lri_term(term) + 0.3 * lri_skew(skew)
    xccy_score = lri_basis(eur, jpy)
    parts = [
        {"id": "sofr", "name": "在岸短端", "w": 0.15, "score": round(lri_sofr(sofr), 1), "raw": sofr},
        {"id": "move", "name": "债市保证金", "w": 0.25, "score": round(lri_move(move), 1), "raw": move},
        {"id": "eq", "name": "股市保证金", "w": 0.25, "score": round(eq_score, 1), "raw": {"term": term, "skew": skew}},
        {"id": "cp", "name": "实体信用", "w": 0.15, "score": round(lri_cp(cp), 1), "raw": cp},
    ]
    if xccy_score is not None:
        parts.insert(3, {"id": "xccy", "name": "离岸美元", "w": 0.20, "score": round(xccy_score, 1), "raw": {"eur": eur, "jpy": jpy}})
    wsum = sum(p["w"] for p in parts)
    wmean = sum((p["w"] / wsum) * p["score"] for p in parts)
    worst = max(p["score"] for p in parts)
    score = round(0.70 * wmean + 0.30 * worst)
    return {
        "score": score,
        "zone": lri_zone(score),
        "wmean": round(wmean, 2),
        "worst": round(worst, 1),
        "parts": parts,
    }


def eval_tone(val, hi_bad, warn_t, crit_t, mode="standard"):
    if mode == "terminal":
        return "term"
    if mode == "info":
        return "ok"
    if val is None or hi_bad is None:
        return "ok"
    if mode == "abs":
        val = abs(val)
    if hi_bad == 1:
        if crit_t is not None and val >= crit_t:
            return "bad"
        if warn_t is not None and val >= warn_t:
            return "warn"
    else:
        if crit_t is not None and val <= crit_t:
            return "bad"
        if warn_t is not None and val <= warn_t:
            return "warn"
    return "ok"


def pct_rank(vals, x):
    if not vals or x is None:
        return None
    le = sum(1 for v in vals if v <= x)
    return round(le / len(vals) * 100.0, 1)


def evaluate_cross_market_risk(move, skew, vix_term):
    move_st = "bad" if move >= 120 else ("warn" if move >= 100 else "ok")
    skew_st = "bad" if skew >= 145 else ("warn" if skew >= 135 else "ok")
    term_st = "bad" if vix_term >= 1.0 else ("warn" if vix_term >= 0.92 else "ok")
    ch_a = move_st == "bad"
    ch_b = term_st == "bad"
    circuit_breaker = ch_a or ch_b
    if circuit_breaker:
        code, label = "MARGIN_CIRCUIT_BREAKER", "保证金强平熔断激活"
    elif skew_st == "bad":
        code, label = "EQUITY_LEFT_SKEW_ALERT", "股市左侧偏度预警"
    elif "warn" in (move_st, skew_st, term_st):
        code, label = "CROSS_MARKET_WATCH", "双通道观察警戒（熔断未触发）"
    else:
        code, label = "NORMAL", "双通道常态运行"
    return {
        "code": code,
        "label": label,
        "circuit_breaker": circuit_breaker,
        "channel_a_move": ch_a,
        "channel_b_vix_term": ch_b,
        "metrics": {
            "move": {"value": move, "tone": move_st},
            "skew": {"value": skew, "tone": skew_st},
            "vix_term": {"value": vix_term, "tone": term_st},
        },
    }


def export_all():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    meta = {r["key"]: r["value"] for r in cur.execute("SELECT key, value FROM meta_info")}
    prints_rows = cur.execute("SELECT * FROM board_prints").fetchall()
    prints = {
        r["key"]: {
            "value": r["value_num"] if r["value_num"] is not None else r["value_text"],
            "unit": r["unit"],
            "as_of": r["as_of"],
            "category": r["category"],
            "description": r["description"],
        }
        for r in prints_rows
    }
    pval = lambda k: prints[k]["value"]

    # Load all indicators & series
    ind_rows = cur.execute("SELECT * FROM indicators ORDER BY category, stage_group, id").fetchall()
    obs_by_ind = {}
    for r in cur.execute("SELECT indicator_id, obs_date, freq, value FROM series_observations ORDER BY obs_date"):
        obs_by_ind.setdefault(r["indicator_id"], []).append((r["obs_date"], r["value"]))

    indicators = {}
    for r in ind_rows:
        iid = r["id"]
        pts = obs_by_ind.get(iid, [])
        vals = [v for _, v in pts if v is not None]
        latest_date, latest_val = pts[-1] if pts else (None, None)
        tone = eval_tone(latest_val, r["hi_bad"], r["warn_threshold"], r["crit_threshold"], r["mode"])
        indicators[iid] = {
            "id": iid,
            "name": r["name"],
            "short_name": r["short_name"],
            "unit": r["unit"],
            "decimals": r["decimals"],
            "freq": r["freq"],
            "category": r["category"],
            "stage_group": r["stage_group"],
            "hi_bad": None if r["hi_bad"] is None else bool(r["hi_bad"]),
            "warn": r["warn_threshold"],
            "crit": r["crit_threshold"],
            "mode": r["mode"],
            "source": r["source"],
            "as_of": r["as_of"] or latest_date,
            "rule": r["rule_text"],
            "latest": {"date": latest_date, "value": latest_val, "tone": tone, "pct_rank": pct_rank(vals, latest_val)},
            "series": {"dates": [d for d, _ in pts], "values": [v for _, v in pts]},
        }
        if iid == "auction_tail" and "auction_latest_display" in prints:
            indicators[iid]["display_val"] = prints["auction_latest_display"]["value"]

    # Excess liquidity bundle
    xl_pts = obs_by_ind.get("global_excess_liq", [])
    spx_m = dict(obs_by_ind.get("spx_monthly", []))
    ndx_m = dict(obs_by_ind.get("ndx_monthly", []))
    ex_oct = pval("excess_oct_prelim")
    ex_sep = pval("excess_sep_final")
    excess_bundle = {
        "threshold": -1.2,
        "prelim": {"month": "2026-10", "value": ex_oct, "gap_to_threshold": round(ex_oct - (-1.2), 4), "coverage_pct": 97.27, "economies": 5},
        "final": {"month": "2026-09", "value": ex_sep, "gap_to_threshold": round(ex_sep - (-1.2), 4), "coverage_pct": 100.0, "economies": 6},
        "monthly_series": {
            "dates": [d for d, _ in xl_pts],
            "xl": [v for _, v in xl_pts],
            "spx": [spx_m.get(d) for d, _ in xl_pts],
            "ndx": [ndx_m.get(d) for d, _ in xl_pts],
        },
    }

    # 30-day liquidity flow summary
    inject_total = round(pval("rmp_month") + pval("reinvest_month"), 1)
    drain_total = pval("settle_1231")
    flow_sum = inject_total + drain_total
    flow_30d = {
        "inject_total": inject_total,
        "rmp": pval("rmp_month"),
        "reinvest": pval("reinvest_month"),
        "drain_total": drain_total,
        "drain_label": "12-31 跨年毛结算及发债高压",
        "inject_share_pct": round(inject_total / flow_sum * 100, 1) if flow_sum else 0,
        "drain_share_pct": round(drain_total / flow_sum * 100, 1) if flow_sum else 0,
        "tone": "warn" if drain_total > inject_total else "ok",
    }

    # Core valves derived strictly from indicators + prints
    latest_v = lambda iid: indicators[iid]["latest"]["value"]
    latest_asof = lambda iid: indicators[iid]["as_of"]
    valves_spec = [
        ("ON RRP", latest_v("on_rrp"), "$B", False, 300, 100, latest_asof("on_rrp"), "on_rrp"),
        ("SRF", pval("srf_peak"), "$B", True, 40, 40, prints["srf_peak"]["as_of"], "board_prints.srf_peak"),
        ("交易商持仓", latest_v("fr2004_ust"), "$B", True, 350, 450, latest_asof("fr2004_ust"), "fr2004_ust"),
        ("JPY基差", pval("xccy_jpy_3m"), "bp", False, -30, -30, prints["xccy_jpy_3m"]["as_of"], "board_prints.xccy_jpy_3m"),
        ("EUR基差", pval("xccy_eur_3m"), "bp", False, -30, -30, prints["xccy_eur_3m"]["as_of"], "board_prints.xccy_eur_3m"),
        ("月末准备金", latest_v("wresbal"), "$T", False, 3.0, 2.85, latest_asof("wresbal"), "wresbal"),
        ("CP-OIS", latest_v("cp_ois"), "bp", True, 15, 25, latest_asof("cp_ois"), "cp_ois"),
        ("SKEW", latest_v("daily_skew"), "pt", True, 140, 145, latest_asof("daily_skew"), "daily_skew"),
        ("MOVE", latest_v("daily_move"), "pt", True, 100, 120, latest_asof("daily_move"), "daily_move"),
        ("VIX/VIX3M", latest_v("vix_term"), "x", True, 0.92, 1.0, latest_asof("vix_term"), "vix_term"),
    ]
    valves = [
        {
            "key": k, "value": v, "unit": u, "hi_bad": hb, "warn": w, "crit": c,
            "tone": eval_tone(v, 1 if hb else 0, w, c), "as_of": a, "source": src,
        }
        for k, v, u, hb, w, c, a, src in valves_spec
    ]

    # LRI calculations (explicitly separating monthly_peak vs live_daily)
    eur_v, jpy_v = pval("xccy_eur_3m"), pval("xccy_jpy_3m")
    term_map = dict(obs_by_ind.get("vix_term", []))
    cp_map = dict(obs_by_ind.get("cp_ois", []))
    d_move = dict(obs_by_ind.get("daily_move", []))
    d_skew = dict(obs_by_ind.get("daily_skew", []))
    d_sofr_effr = dict(obs_by_ind.get("daily_sofr_effr", []))
    all_daily_dates = sorted({d for d, _ in obs_by_ind.get("daily_spx", [])})

    daily_lri_series = []
    sofr_carry = None
    skew_carry = None
    for dt in all_daily_dates:
        if dt in d_sofr_effr:
            sofr_carry = d_sofr_effr[dt]
        if dt in d_skew:
            skew_carry = d_skew[dt]
        ym = dt[:7]
        if sofr_carry is None or dt not in d_move or skew_carry is None or ym not in term_map or ym not in cp_map:
            daily_lri_series.append({"date": dt, "score": None})
            continue
        res = compute_lri(sofr_carry, d_move[dt], term_map[ym], skew_carry, eur_v, jpy_v, cp_map[ym])
        res["date"] = dt
        res["sofr_carried"] = dt not in d_sofr_effr
        res["skew_carried"] = dt not in d_skew
        daily_lri_series.append(res)

    scored_days = [p for p in daily_lri_series if p.get("score") is not None]
    lri_live_daily = scored_days[-1] if scored_days else None
    lri_peak_day = max(scored_days, key=lambda x: x["score"]) if scored_days else None

    lri_monthly_peak = compute_lri(
        sofr=latest_v("sofr_iorb"),
        move=latest_v("move_pk"),
        term=latest_v("vix_term"),
        skew=latest_v("daily_skew"),
        eur=eur_v,
        jpy=jpy_v,
        cp=latest_v("cp_ois"),
    )
    lri_monthly_peak["as_of"] = latest_asof("daily_skew")

    # Cross-market risk & unified active stage
    cm_risk = evaluate_cross_market_risk(
        move=latest_v("daily_move"),
        skew=latest_v("daily_skew"),
        vix_term=latest_v("vix_term"),
    )
    if cm_risk["circuit_breaker"]:
        active_stage = {"id": 2, "code": "STAGE II", "name": "加速踩踏期 · 尾部熔断激活", "tone": "bad"}
    elif pval("rmp_month") > 0 and latest_v("vix_term") < 1.0 and latest_v("daily_move") < 100:
        active_stage = {"id": 3, "code": "STAGE III", "name": "政策拐点期（RMP 已启动 · 待跨年验证）", "tone": "warn"}
    else:
        active_stage = {"id": 1, "code": "STAGE I", "name": "裂缝启动期", "tone": "warn"}

    # Cross-asset 84-day daily stats (auto-computed, zero hardcoded drawdowns)
    daily_keys = [
        ("spx", "daily_spx"), ("ndx", "daily_ndx"), ("dji", "daily_dji"),
        ("tnx", "daily_tnx"), ("tyx", "daily_tyx"), ("tlt", "daily_tlt"),
        ("dxy", "daily_dxy"), ("eur", "daily_eurusd"), ("jpy", "daily_usdjpy"),
        ("gbp", "daily_gbpusd"), ("gld", "daily_gld"), ("oil", "daily_wti"),
        ("dbc", "daily_dbc"), ("move", "daily_move"), ("skew", "daily_skew"),
        ("sofr_effr", "daily_sofr_effr"), ("kink_1m3m", "daily_kink_1m3m"),
        ("tlt_zn_drift", "daily_tlt_zn_drift"),
    ]
    xasset_stats = {}
    xasset_series = {"dates": all_daily_dates}
    for short_k, iid in daily_keys:
        mp = dict(obs_by_ind.get(iid, []))
        xasset_series[short_k] = [mp.get(d) for d in all_daily_dates]
        pts = [(d, mp[d]) for d in all_daily_dates if d in mp]
        if pts:
            mx_d, mx_v = max(pts, key=lambda x: x[1])
            mn_d, mn_v = min(pts, key=lambda x: x[1])
            lt_d, lt_v = pts[-1]
            xasset_stats[short_k] = {
                "latest": {"date": lt_d, "value": lt_v},
                "max": {"date": mx_d, "value": mx_v},
                "min": {"date": mn_d, "value": mn_v},
                "drawdown_from_max_pct": round((lt_v / mx_v - 1) * 100, 2) if mx_v else None,
                "max_drawdown_pct": round((mn_v / mx_v - 1) * 100, 2) if mx_v else None,
            }

    # Events grouped by type
    events_grouped = {"fed_speech": [], "exog_shock": [], "timeline": [], "ai_financing": []}
    for r in cur.execute("SELECT * FROM macro_events ORDER BY event_type, event_date"):
        events_grouped.setdefault(r["event_type"], []).append({
            "id": r["id"],
            "date": r["event_date"],
            "end_date": r["end_date"],
            "title": r["title"],
            "category": r["category"],
            "role": r["role"],
            "actor": r["actor"],
            "is_hot": bool(r["is_hot"]),
            "tone": r["tone"],
            "summary": r["summary"],
            "risk_note": r["risk_note"],
            "hits": json.loads(r["hits_json"]) if r["hits_json"] else [],
        })

    ai_raw = cur.execute("SELECT payload_json FROM ai_fundamentals_raw WHERE id = 1").fetchone()
    ai_fund = json.loads(ai_raw["payload_json"]) if ai_raw else None
    if ai_fund and ai_fund.get("smh") and obs_by_ind.get("ai_smh_igv"):
        smh_block = ai_fund["smh"]
        existing = {p["date"]: p["ratio"] for p in smh_block.get("series", []) if p.get("date")}
        for dt, val in obs_by_ind["ai_smh_igv"]:
            if val is not None:
                existing[dt] = val
        merged = [{"date": d, "ratio": existing[d]} for d in sorted(existing.keys())]
        if merged:
            latest_pt = merged[-1]
            high_pt = max(merged[-90:], key=lambda x: x["ratio"])
            smh_block["series"] = merged[-90:]
            smh_block["date"] = latest_pt["date"]
            smh_block["ratio"] = round(latest_pt["ratio"], 5)
            smh_block["high"] = round(high_pt["ratio"], 5)
            smh_block["high_date"] = high_pt["date"]
            smh_block["drawdown_pct"] = round((latest_pt["ratio"] / high_pt["ratio"] - 1.0) * 100.0, 2)
            smh_block["n"] = len(smh_block["series"])

    anomalies = [
        dict(r) for r in cur.execute("SELECT id, severity, category, indicator_or_key, detail, detected_at FROM audit_anomalies ORDER BY id")
    ]

    live_board = {
        "meta": {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "schema_version": meta.get("schema_version"),
            "as_of_date": pval("as_of_date") or meta.get("as_of_date"),
            "db_file": DB_PATH.name,
        },
        "excess_liquidity": excess_bundle,
        "prints": prints,
        "flow_30d": flow_30d,
        "valves": valves,
        "lri": {
            "live_daily": lri_live_daily,
            "monthly_peak": lri_monthly_peak,
            "daily_peak": {"date": lri_peak_day["date"], "score": lri_peak_day["score"]} if lri_peak_day else None,
            "daily_window_days": len(all_daily_dates),
            "daily_series": [{"date": p["date"], "score": p["score"]} for p in daily_lri_series],
            "note": "live_daily 使用 XASSET.c2026 日度 SOFR-EFFR 与日度 MOVE；monthly_peak 使用月度 SOFR-IORB 月峰(+12bp)与月度 MOVE(94.2)。两套口径已显式区分。",
            "scale": [
                {"label": "2008 雷曼", "score": 96},
                {"label": "2019-09 回购", "score": 56},
                {"label": "2020-03 美元荒", "score": 94},
                {"label": "2024-08 套息平仓", "score": 76},
            ],
        },
        "stage_state": {
            "active_stage": active_stage,
            "cross_market_risk": cm_risk,
            "stage_deep_meta": json.loads(meta.get("stage_deep_meta_json", "{}")),
        },
        "cross_asset_daily": {
            "stats": xasset_stats,
            "series": xasset_series,
        },
        "indicators": indicators,
        "events": events_grouped,
        "ai_fundamentals": ai_fund,
        "anomalies": anomalies,
    }

    LIVE_OUT.write_text(json.dumps(live_board, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    # Export historical replays bundle
    replays_bundle = {"crises": [], "xasset": {}, "replay_data": {}, "special_crises": {}}
    for r in cur.execute("SELECT * FROM crisis_replays ORDER BY domain, replay_id"):
        if r["domain"] == "xasset_crisis":
            c_obj = json.loads(r["meta_json"])
            replays_bundle["crises"].append(c_obj)
            replays_bundle["xasset"][c_obj["id"]] = json.loads(r["series_json"])
        elif r["domain"] == "replay_series":
            replays_bundle["replay_data"][r["name"]] = json.loads(r["series_json"])
        elif r["domain"] == "special_domain":
            replays_bundle["special_crises"][r["name"]] = json.loads(r["meta_json"])

    REPLAY_OUT.write_text(json.dumps(replays_bundle, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    conn.close()

    print(f"Exported {LIVE_OUT.name}: {LIVE_OUT.stat().st_size / 1024:.1f} KB")
    print(f"Exported {REPLAY_OUT.name}: {REPLAY_OUT.stat().st_size / 1024:.1f} KB")
    print(f"  LRI live_daily   = {lri_live_daily['score']} ({lri_live_daily['date']}) | peak = {lri_peak_day['score']} ({lri_peak_day['date']})")
    print(f"  LRI monthly_peak = {lri_monthly_peak['score']} ({lri_monthly_peak['as_of']})")
    print(f"  Active stage     = {active_stage['code']} · {active_stage['name']}")
    print(f"  Auto stats 2026  = SPX dd {xasset_stats['spx']['drawdown_from_max_pct']}%, NDX dd {xasset_stats['ndx']['drawdown_from_max_pct']}% (max {xasset_stats['ndx']['max_drawdown_pct']}%)")
    print(f"  Logged anomalies = {len(anomalies)}")


if __name__ == "__main__":
    export_all()
