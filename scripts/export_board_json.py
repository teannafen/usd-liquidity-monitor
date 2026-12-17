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


def lri_kink(bp: float) -> float:
    a = abs(bp)
    if a < 10:
        return lri_clamp(a / 10.0 * 40.0)
    if a < 18:
        return 40.0 + (a - 10.0) / 8.0 * 30.0
    return lri_clamp(70.0 + (a - 18.0) / 22.0 * 30.0)


def lri_srf(v: float) -> float:
    if v <= 0:
        return 0.0
    if v < 15:
        return lri_clamp(v / 15.0 * 40.0)
    if v < 40:
        return 40.0 + (v - 15.0) / 25.0 * 30.0
    return lri_clamp(70.0 + (v - 40.0) / 25.0 * 30.0)


def lri_funding_fast(sofr_bp: float, srf_b: float = 0.0) -> float:
    a = lri_sofr(sofr_bp)
    b = lri_srf(srf_b)
    return lri_clamp(max(a, b) + 0.20 * min(a, b)) if b > 0 else a


def lri_drift(v: float) -> float:
    a = abs(v)
    if a < 1.0:
        return lri_clamp(a / 1.0 * 40.0)
    if a < 2.0:
        return 40.0 + (a - 1.0) / 1.0 * 30.0
    return lri_clamp(70.0 + (a - 2.0) / 1.5 * 30.0)


def compute_lri_fast_point(dt, sofr=None, srf=0.0, kink=None, drift=None, move=None, skew=None):
    parts = []
    if sofr is not None:
        s_f = lri_funding_fast(sofr, srf or 0.0)
        srf_txt = f" / SRF ${srf:.1f}B" if (srf or 0.0) >= 0.5 else ""
        parts.append({"id": "fund", "name": "资金管道", "w": 0.30, "score": round(s_f, 1), "text": f"SOFR-EFFR {sofr:+.0f}bp{srf_txt}"})
    if kink is not None:
        parts.append({"id": "kink", "name": "短端折角", "w": 0.20, "score": round(lri_kink(kink), 1), "text": f"1M-3M {kink:+.0f}bp"})
    if drift is not None:
        parts.append({"id": "drift", "name": "基差漂移", "w": 0.20, "score": round(lri_drift(drift), 1), "text": f"TLT-ZN {drift:+.2f}%"})
    if move is not None and skew is not None:
        vol_s = 0.60 * lri_move(move) + 0.40 * lri_skew(skew)
        parts.append({"id": "vol", "name": "跨市波动", "w": 0.30, "score": round(vol_s, 1), "text": f"MOVE {move:.1f} / SKEW {skew:.1f}"})
    elif move is not None:
        parts.append({"id": "vol", "name": "跨市波动", "w": 0.30, "score": round(lri_move(move), 1), "text": f"MOVE {move:.1f}"})
    if not parts:
        return {"date": dt, "score": None, "ema": None, "parts": []}
    wsum = sum(p["w"] for p in parts)
    wmean = sum((p["w"] / wsum) * p["score"] for p in parts)
    ranked = sorted((p["score"] for p in parts), reverse=True)
    top1 = ranked[0]
    top2 = ranked[1] if len(ranked) > 1 else top1
    raw = 0.50 * wmean + 0.30 * top1 + 0.20 * top2
    return {
        "date": dt,
        "score": round(raw),
        "raw": round(raw, 2),
        "zone": lri_zone(raw),
        "wmean": round(wmean, 2),
        "worst": round(top1, 1),
        "parts": parts,
    }


def lri_vix(v: float) -> float:
    if v < 20:
        return lri_clamp(v / 20.0 * 40.0)
    if v < 30:
        return 40.0 + (v - 20.0) / 10.0 * 30.0
    return lri_clamp(70.0 + (v - 30.0) / 20.0 * 30.0)


def lri_hyg(r: float) -> float:
    if r >= 0.78:
        return 10.0
    if r >= 0.74:
        return lri_clamp(10.0 + (0.78 - r) / 0.04 * 30.0)
    if r >= 0.70:
        return 40.0 + (0.74 - r) / 0.04 * 30.0
    return lri_clamp(70.0 + (0.70 - r) / 0.08 * 30.0)


def compute_lri_monthly_point(ym, sofr=None, kink=None, move=None, term=None, vix=None, skew=None, eur=None, jpy=None, cp=None, hyg=None):
    parts = []
    if sofr is not None:
        parts.append({"id": "sofr", "name": "在岸短端", "w": 0.15, "score": round(lri_sofr(sofr), 1), "text": f"SOFR-IORB {sofr:+.0f}bp"})
    elif kink is not None:
        parts.append({"id": "sofr", "name": "在岸短端(折角代理)", "w": 0.15, "score": round(lri_kink(kink), 1), "text": f"1M-3M {kink:+.0f}bp"})

    if move is not None:
        parts.append({"id": "move", "name": "债市保证金", "w": 0.25, "score": round(lri_move(move), 1), "text": f"MOVE {move:.1f}"})

    if term is not None and skew is not None:
        eq_s = 0.7 * lri_term(term) + 0.3 * lri_skew(skew)
        parts.append({"id": "eq", "name": "股市保证金", "w": 0.25, "score": round(eq_s, 1), "text": f"期限 {term:.2f} / SKEW {skew:.1f}"})
    elif vix is not None and skew is not None:
        eq_s = 0.7 * lri_vix(vix) + 0.3 * lri_skew(skew)
        parts.append({"id": "eq", "name": "股市保证金(VIX代理)", "w": 0.25, "score": round(eq_s, 1), "text": f"VIX {vix:.1f} / SKEW {skew:.1f}"})
    elif vix is not None:
        parts.append({"id": "eq", "name": "股市保证金(VIX代理)", "w": 0.25, "score": round(lri_vix(vix), 1), "text": f"VIX {vix:.1f}"})

    xccy_s = lri_basis(eur, jpy)
    if xccy_s is not None:
        bits = "/".join(f"{x:.0f}" for x in (eur, jpy) if x is not None)
        parts.append({"id": "xccy", "name": "离岸美元", "w": 0.20, "score": round(xccy_s, 1), "text": f"基差 {bits}bp"})

    if cp is not None:
        parts.append({"id": "cp", "name": "实体信用", "w": 0.15, "score": round(lri_cp(cp), 1), "text": f"CP-OIS {cp:+.0f}bp"})
    elif hyg is not None:
        parts.append({"id": "cp", "name": "实体信用(HYG代理)", "w": 0.15, "score": round(lri_hyg(hyg), 1), "text": f"HYG/LQD {hyg:.3f}"})

    if not parts:
        return {"date": ym, "score": None, "parts": []}
    wsum = sum(p["w"] for p in parts)
    wmean = sum((p["w"] / wsum) * p["score"] for p in parts)
    worst = max(p["score"] for p in parts)
    score = round(0.70 * wmean + 0.30 * worst)
    return {
        "date": ym,
        "score": score,
        "zone": lri_zone(score),
        "wmean": round(wmean, 2),
        "worst": round(worst, 1),
        "parts": parts,
    }


LRI_HISTORICAL_EVENTS = [
    {"month": "2008-09", "cat": "liq", "label": "08.09 雷曼危机", "detail": "货币基金破面、商票与离岸美元冻结，全球流动性踩踏"},
    {"month": "2011-11", "cat": "liq", "label": "11.11 欧债美元荒", "detail": "欧元区银行美元融资中断，EUR/USD 基差深跌，六大央行联合互换降息"},
    {"month": "2013-05", "cat": "basis", "label": "13.05 缩减恐慌", "detail": "伯南克释放 Taper 信号，长端美债抛售与债市波动率飙升"},
    {"month": "2016-04", "cat": "cmd", "label": "16.04 黑色系贴水", "detail": "中国黑色系期货深度贴水与保证金/手续费上调引发商品流动性收缩"},
    {"month": "2016-10", "cat": "basis", "label": "16.10 货基改革", "detail": "美国货币市场基金监管改革导致离岸银行商业票据与美元拆借骤紧"},
    {"month": "2018-08", "cat": "basis", "label": "18.08 土耳其里拉", "detail": "新兴市场汇率危机向欧洲银行美元融资外溢，SKEW 飙升"},
    {"month": "2018-11", "cat": "cmd", "label": "18.11 美天然气逼仓", "detail": "美国天然气跨期逼仓触发对冲基金爆仓与保证金连锁平仓"},
    {"month": "2019-09", "cat": "liq", "label": "19.09 回购钱荒", "detail": "缴税+国债结算叠加准备金触底，SOFR-IORB 脉冲 +315bp，联储重启回购与扩表"},
    {"month": "2020-03", "cat": "liq", "label": "20.03 疫情美元荒", "detail": "全资产无差别抛售换现金、美债基差平仓与黄金跨大西洋 EFP 交割撕裂"},
    {"month": "2020-04", "cat": "cmd", "label": "20.04 WTI负油价", "detail": "库欣库容告急引发 WTI 近月合约跌至 -$37.63，商品交割流动性失灵"},
    {"month": "2022-03", "cat": "cmd", "label": "22.03 LME镍逼仓", "detail": "伦镍史诗级逼仓停牌与取消交易，大宗商品保证金追缴冲击金融管道"},
    {"month": "2022-09", "cat": "basis", "label": "22.09 英国LDI", "detail": "英债暴跌引发养老金 LDI 衍生品保证金连环强平，MOVE 冲破 150"},
    {"month": "2023-03", "cat": "liq", "label": "23.03 硅谷银行", "detail": "美国区域银行挤兑触发 BTFP 紧急流动性工具，MOVE 创 182.6 高点"},
    {"month": "2024-08", "cat": "basis", "label": "24.08 日元套息", "detail": "日央行加息引爆全球日元套息交易平仓，VIX 盘中暴涨、SKEW 冲至 159"},
    {"month": "2025-04", "cat": "basis", "label": "25.04 关税去杠杆", "detail": "关税冲击触发美债基差交易去杠杆与长端收益率跳升，MOVE 逼近 140"},
    {"month": "2026-09", "cat": "liq", "label": "26.09 AI流动性冲击", "detail": "联储重启加息叠加高利率融资约束，AI 算力链与回购管道同步承压"},
]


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
        pts_out = [(d, v) for d, v in pts if d >= "2026-08-18"] if r["freq"] == "daily" else pts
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
            "series": {"dates": [d for d, _ in pts_out], "values": [v for _, v in pts_out]},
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
        ("SRF", pval("srf_peak"), "$B", True, 15, 40, prints["srf_peak"]["as_of"], "board_prints.srf_peak"),
        ("交易商持仓", latest_v("fr2004_ust"), "$B", True, 350, 450, latest_asof("fr2004_ust"), "fr2004_ust"),
        ("JPY基差", pval("xccy_jpy_3m"), "bp", False, -20, -30, prints["xccy_jpy_3m"]["as_of"], "board_prints.xccy_jpy_3m"),
        ("EUR基差", pval("xccy_eur_3m"), "bp", False, -20, -30, prints["xccy_eur_3m"]["as_of"], "board_prints.xccy_eur_3m"),
        ("月末准备金", latest_v("wresbal"), "$T", False, 3.0, 2.85, latest_asof("wresbal"), "wresbal"),
        ("CP-OIS", latest_v("cp_ois"), "bp", True, 15, 25, latest_asof("cp_ois"), "cp_ois"),
        ("SKEW", latest_v("daily_skew"), "pt", True, 135, 145, latest_asof("daily_skew"), "daily_skew"),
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
    full_daily_dates = sorted({d for d, _ in obs_by_ind.get("daily_spx", []) if d >= "2006-01-01"})
    all_daily_dates = [d for d in full_daily_dates if d >= "2026-08-18"]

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

    # High-frequency daily Fast Line (LRI-Fast): 4 pure-daily channels + Top-2 amplification + 3d EWMA
    d_srf = dict(obs_by_ind.get("daily_srf", []))
    d_kink = dict(obs_by_ind.get("daily_kink_1m3m", []))
    d_drift = dict(obs_by_ind.get("daily_tlt_zn_drift", []))
    slow_by_dt = {p["date"]: p.get("score") for p in daily_lri_series}
    fast_daily_series = []
    f_sofr = f_move = f_skew = f_kink = f_drift = None
    f_ema = None
    for dt in all_daily_dates:
        if dt in d_sofr_effr:
            f_sofr = d_sofr_effr[dt]
        if dt in d_move:
            f_move = d_move[dt]
        if dt in d_skew:
            f_skew = d_skew[dt]
        if dt in d_kink:
            f_kink = d_kink[dt]
        if dt in d_drift:
            f_drift = d_drift[dt]
        srf_v = d_srf.get(dt, 0.0)
        fp = compute_lri_fast_point(dt, sofr=f_sofr, srf=srf_v, kink=f_kink, drift=f_drift, move=f_move, skew=f_skew)
        if fp["score"] is not None:
            f_ema = fp["raw"] if f_ema is None else (0.60 * fp["raw"] + 0.40 * f_ema)
            fp["ema"] = round(f_ema)
            sl = slow_by_dt.get(dt)
            fp["delta"] = (fp["score"] - sl) if sl is not None else None
        fast_daily_series.append(fp)

    scored_fast = [p for p in fast_daily_series if p.get("score") is not None]
    lri_fast_live = scored_fast[-1] if scored_fast else None
    lri_fast_peak = max(scored_fast, key=lambda x: x["score"]) if scored_fast else None
    if lri_fast_live:
        dl = lri_fast_live.get("delta")
        lri_fast_live["regime"] = (
            "边际加速抽水" if (dl is not None and dl >= 8)
            else ("边际缓释" if (dl is not None and dl <= -8) else "快慢共振")
        )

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

    # Extended monthly LRI history (2006-01 -> latest, covering liquidity + basis + commodity crises)
    sofr_m = dict(obs_by_ind.get("sofr_iorb", []))
    kink_m = dict(obs_by_ind.get("kink_1m3m", []))
    move_m = dict(obs_by_ind.get("move_pk", []))
    skew_m = dict(obs_by_ind.get("cboe_skew", []))
    vix_m = dict(obs_by_ind.get("vix", []))
    hyg_m = dict(obs_by_ind.get("hyg_lqd", []))
    xccy_m = dict(obs_by_ind.get("xccy_eur_jpy", []))
    all_months = sorted({
        m for mp in (sofr_m, kink_m, move_m, term_map, skew_m, vix_m, cp_map, hyg_m)
        for m in mp.keys() if m >= "2006-01" and len(m) == 7
    })
    monthly_lri_series = []
    for ym in all_months:
        is_cur = (ym == all_months[-1])
        eur_in = eur_v if is_cur else None
        jpy_in = jpy_v if is_cur else xccy_m.get(ym)
        monthly_lri_series.append(compute_lri_monthly_point(
            ym,
            sofr=sofr_m.get(ym),
            kink=kink_m.get(ym),
            move=move_m.get(ym),
            term=term_map.get(ym),
            vix=vix_m.get(ym),
            skew=skew_m.get(ym),
            eur=eur_in,
            jpy=jpy_in,
            cp=cp_map.get(ym),
            hyg=hyg_m.get(ym),
        ))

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
        ("sofr_effr", "daily_sofr_effr"), ("srf", "daily_srf"), ("kink_1m3m", "daily_kink_1m3m"),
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
            "fast_live": lri_fast_live,
            "fast_peak": {"date": lri_fast_peak["date"], "score": lri_fast_peak["score"]} if lri_fast_peak else None,
            "fast_daily_series": [
                {"date": p["date"], "score": p["score"], "ema": p.get("ema"), "delta": p.get("delta"), "parts": p.get("parts", [])}
                for p in fast_daily_series
            ],
            "monthly_series": monthly_lri_series,
            "events": LRI_HISTORICAL_EVENTS,
            "note": f"live_daily 使用 XASSET.c2026 日度 SOFR-EFFR 与日度 MOVE；monthly_peak 使用月度 SOFR-IORB 月峰({latest_v('sofr_iorb'):+.0f}bp)与月度 MOVE({latest_v('move_pk'):.1f})；monthly_series 延伸至 2006-01（共 {len(monthly_lri_series)} 个月），SOFR 诞生前用 1M-3M 折角代理、VIX3M 诞生前用 VIX 代理、缺项动态重加权。",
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

    # Export full-history daily bundle (2006-01 -> latest) for Tab 1 Fast Line & Layer 03 full daily charts
    d_tnx_all = dict(obs_by_ind.get("daily_tnx", []))
    d_sp_all = dict(obs_by_ind.get("daily_spread_10y2y", []))
    d_dxy_all = dict(obs_by_ind.get("daily_dxy", []))
    d_spx_all = dict(obs_by_ind.get("daily_spx", []))
    d_ndx_all = dict(obs_by_ind.get("daily_ndx", []))
    d_gld_all = dict(obs_by_ind.get("daily_gld", []))
    d_term_all = dict(obs_by_ind.get("daily_vix_term", []))

    hist_fast = []
    hist_fast_ema = []
    hf_sofr = hf_move = hf_skew = hf_kink = hf_drift = None
    hf_ema = None
    for dt in full_daily_dates:
        if dt in d_sofr_effr:
            hf_sofr = d_sofr_effr[dt]
        if dt in d_move:
            hf_move = d_move[dt]
        if dt in d_skew:
            hf_skew = d_skew[dt]
        if dt in d_kink:
            hf_kink = d_kink[dt]
        if dt in d_drift:
            hf_drift = d_drift[dt]
        srf_v = d_srf.get(dt, 0.0)
        fp = compute_lri_fast_point(dt, sofr=hf_sofr, srf=srf_v, kink=hf_kink, drift=hf_drift, move=hf_move, skew=hf_skew)
        sc = fp["score"]
        if sc is not None:
            hf_ema = fp["raw"] if hf_ema is None else (0.60 * fp["raw"] + 0.40 * hf_ema)
            hist_fast.append(sc)
            hist_fast_ema.append(round(hf_ema))
        else:
            hist_fast.append(None)
            hist_fast_ema.append(None)

    DAILY_HIST_OUT = LIVE_OUT.parent / "daily_history.json"
    daily_hist_bundle = {
        "d": full_daily_dates,
        "move": [d_move.get(d) for d in full_daily_dates],
        "tnx": [d_tnx_all.get(d) for d in full_daily_dates],
        "sp": [d_sp_all.get(d) for d in full_daily_dates],
        "dxy": [d_dxy_all.get(d) for d in full_daily_dates],
        "spx": [d_spx_all.get(d) for d in full_daily_dates],
        "ndx": [d_ndx_all.get(d) for d in full_daily_dates],
        "gld": [d_gld_all.get(d) for d in full_daily_dates],
        "skew": [d_skew.get(d) for d in full_daily_dates],
        "term": [d_term_all.get(d) for d in full_daily_dates],
        "lri_fast": hist_fast,
        "lri_fast_ema": hist_fast_ema,
    }
    DAILY_HIST_OUT.write_text(json.dumps(daily_hist_bundle, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    conn.close()

    print(f"Exported {LIVE_OUT.name}: {LIVE_OUT.stat().st_size / 1024:.1f} KB")
    print(f"Exported {REPLAY_OUT.name}: {REPLAY_OUT.stat().st_size / 1024:.1f} KB")
    print(f"Exported {DAILY_HIST_OUT.name}: {DAILY_HIST_OUT.stat().st_size / 1024:.1f} KB ({len(full_daily_dates)} trading days)")
    print(f"  LRI live_daily   = {lri_live_daily['score']} ({lri_live_daily['date']}) | peak = {lri_peak_day['score']} ({lri_peak_day['date']})")
    print(f"  LRI monthly_peak = {lri_monthly_peak['score']} ({lri_monthly_peak['as_of']})")
    print(f"  Active stage     = {active_stage['code']} · {active_stage['name']}")
    print(f"  Auto stats 2026  = SPX dd {xasset_stats['spx']['drawdown_from_max_pct']}%, NDX dd {xasset_stats['ndx']['drawdown_from_max_pct']}% (max {xasset_stats['ndx']['max_drawdown_pct']}%)")
    print(f"  Logged anomalies = {len(anomalies)}")


if __name__ == "__main__":
    export_all()
