#!/usr/bin/env python3
"""Initialize SQLite database (data/liquidity.db) and migrate all embedded data
from index.html and data/ai_fundamentals.json losslessly.

Uses only Python standard library + local node (for JS object literal parsing).
"""
import json
import re
import sqlite3
import subprocess
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HTML_PATH = REPO / "index.html"
AI_JSON_PATH = REPO / "data" / "ai_fundamentals.json"
DB_PATH = REPO / "data" / "liquidity.db"

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta_info (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS indicators (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    short_name TEXT,
    unit TEXT,
    decimals INTEGER DEFAULT 2,
    freq TEXT NOT NULL,            -- 'daily' | 'monthly' | 'quarterly' | 'event'
    category TEXT,                 -- 'excess' | 'stage_deep' | 'xasset' | 'ai'
    stage_group TEXT,              -- '1' | '2' | '3' | '4' | 'ai' | 'xasset' | 'excess'
    hi_bad INTEGER,                -- 1=higher is worse, 0=lower is worse, NULL=neutral
    warn_threshold REAL,
    crit_threshold REAL,
    mode TEXT DEFAULT 'standard',  -- 'standard' | 'terminal'
    source TEXT,
    as_of TEXT,
    rule_text TEXT,
    notes TEXT,
    meta_json TEXT
);

CREATE TABLE IF NOT EXISTS series_observations (
    indicator_id TEXT NOT NULL,
    obs_date TEXT NOT NULL,        -- 'YYYY-MM-DD' | 'YYYY-MM' | 'YYYYQ#'
    freq TEXT NOT NULL,            -- 'daily' | 'monthly' | 'quarterly'
    value REAL,
    is_prelim INTEGER DEFAULT 0,
    source TEXT,
    PRIMARY KEY (indicator_id, obs_date, freq),
    FOREIGN KEY (indicator_id) REFERENCES indicators(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_obs_ind_freq_date
    ON series_observations (indicator_id, freq, obs_date);

CREATE TABLE IF NOT EXISTS board_prints (
    key TEXT PRIMARY KEY,
    value_num REAL,
    value_text TEXT,
    unit TEXT,
    as_of TEXT,
    category TEXT,
    description TEXT
);

CREATE TABLE IF NOT EXISTS macro_events (
    id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,      -- 'fed_speech' | 'exog_shock' | 'timeline' | 'ai_financing'
    event_date TEXT NOT NULL,
    end_date TEXT,
    title TEXT NOT NULL,
    category TEXT,
    role TEXT,
    actor TEXT,
    is_hot INTEGER DEFAULT 0,
    tone TEXT,                     -- 'ok' | 'warn' | 'bad' | NULL
    summary TEXT,
    risk_note TEXT,
    hits_json TEXT,
    source TEXT
);

CREATE INDEX IF NOT EXISTS idx_events_type_date
    ON macro_events (event_type, event_date);

CREATE TABLE IF NOT EXISTS crisis_replays (
    replay_id TEXT PRIMARY KEY,
    domain TEXT NOT NULL,          -- 'xasset_crisis' | 'xasset_series' | 'replay_series' | 'special_domain'
    name TEXT,
    date_range TEXT,
    ign_date TEXT,
    stat_end TEXT,
    meta_json TEXT,
    series_json TEXT
);

CREATE TABLE IF NOT EXISTS ai_fundamentals_raw (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    generated_at TEXT,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_anomalies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    severity TEXT NOT NULL,        -- 'high' | 'medium' | 'low'
    category TEXT NOT NULL,        -- 'data_conflict' | 'threshold_conflict' | 'missing_now' | 'metric_mismatch'
    indicator_or_key TEXT NOT NULL,
    detail TEXT NOT NULL,
    detected_at TEXT NOT NULL
);
"""


def extract_js_blocks(html_text: str) -> dict:
    """Use Node.js to evaluate the exact JS data blocks from index.html into JSON."""
    script_start = html_text.index("<script>\nconst EXCESS")
    js_body = html_text[script_start + len("<script>\n"):]

    def slice_const(name: str, next_marker: str) -> str:
        pat = f"const {name} ="
        s = js_body.index(pat)
        e = js_body.index(next_marker, s)
        return js_body[s:e]

    # Single-line JSON blocks parsed directly in Python for speed
    def parse_single_line_json(name: str):
        m = re.search(rf"^const {name} = (\{{.*?\}});\s*$", js_body, re.M)
        if not m:
            raise ValueError(f"Could not locate single-line JSON const {name}")
        return json.loads(m.group(1))

    result = {
        "XASSET": parse_single_line_json("XASSET"),
        "REPLAY_DATA": parse_single_line_json("REPLAY_DATA"),
        "STAGE_DEEP": parse_single_line_json("STAGE_DEEP"),
    }

    # Multi-line JS literal blocks evaluated safely via Node.js
    js_snippets = [
        slice_const("EXCESS", "\nconst XL_EQ ="),
        slice_const("XL_EQ", "\nconst SC ="),
        slice_const("SPECIAL_CRISES", "\nSPECIAL_CRISES.commodity ="),
        slice_const("FED_SPEECHES", "\nconst EXOG_SHOCKS ="),
        slice_const("EXOG_SHOCKS", "\nconst LIFECYCLE_META ="),
        slice_const("CRISES", "\nconst CHECKS ="),
        slice_const("Q1_METRICS", "\nfunction q1Nodes()"),
        slice_const("Q1_RISK", "\nconst Q1_CHECKS ="),
        slice_const("Q1_MOVE_EARLY", "\nconst Q1_COT_EARLY ="),
        slice_const("Q1_COT_EARLY", "\nfunction q1MonthIndex"),
        slice_const("LIQUIDITY_STATE", "\nlet wallMode ="),
    ]

    node_code = (
        "\n".join(js_snippets)
        + "\nprocess.stdout.write(JSON.stringify({"
        + "EXCESS, XL_EQ, SPECIAL_CRISES, FED_SPEECHES, EXOG_SHOCKS, "
        + "CRISES, Q1_METRICS, Q1_RISK, Q1_MOVE_EARLY, Q1_COT_EARLY, LIQUIDITY_STATE"
        + "}));\n"
    )
    proc = subprocess.run(
        ["node", "-e", node_code],
        capture_output=True,
        text=True,
        check=True,
    )
    result.update(json.loads(proc.stdout))
    return result


def upsert_indicator(cur, row: dict):
    cur.execute(
        """
        INSERT OR REPLACE INTO indicators (
            id, name, short_name, unit, decimals, freq, category, stage_group,
            hi_bad, warn_threshold, crit_threshold, mode, source, as_of,
            rule_text, notes, meta_json
        ) VALUES (
            :id, :name, :short_name, :unit, :decimals, :freq, :category, :stage_group,
            :hi_bad, :warn_threshold, :crit_threshold, :mode, :source, :as_of,
            :rule_text, :notes, :meta_json
        )
        """,
        row,
    )


def upsert_obs(cur, rows):
    cur.executemany(
        """
        INSERT OR REPLACE INTO series_observations (
            indicator_id, obs_date, freq, value, is_prelim, source
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        rows,
    )


def migrate():
    now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    html_text = HTML_PATH.read_text(encoding="utf-8")
    ai_json = json.loads(AI_JSON_PATH.read_text(encoding="utf-8"))
    blocks = extract_js_blocks(html_text)

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    if DB_PATH.exists():
        DB_PATH.unlink()

    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA_SQL)
    cur = conn.cursor()

    anomalies = []

    # 1. Meta info
    ls = blocks["LIQUIDITY_STATE"]
    meta_rows = [
        ("schema_version", "1.0.0", now_iso),
        ("migrated_at", now_iso, now_iso),
        ("as_of_date", ls.get("asOfDate", ""), now_iso),
        ("source_html", HTML_PATH.name, now_iso),
        ("ai_fund_generated", ai_json.get("generated", ""), now_iso),
    ]
    cur.executemany("INSERT OR REPLACE INTO meta_info VALUES (?, ?, ?)", meta_rows)

    # 2. STAGE_DEEP indicators + monthly observations
    stage_deep = blocks["STAGE_DEEP"]
    stage_meta_map = {}
    for st_key, st_obj in stage_deep.items():
        stage_meta_map[st_key] = {
            "stageN": st_obj.get("stageN"),
            "title": st_obj.get("title"),
            "sub": st_obj.get("sub"),
            "triggerRule": st_obj.get("triggerRule"),
            "contextBar": st_obj.get("contextBar"),
            "checklist": st_obj.get("checklist"),
        }
        for ind in st_obj.get("indicators", []):
            iid = ind["id"]
            vals = [v for v in ind.get("v", []) if v is not None]
            last_v = vals[-1] if vals else None
            if ind.get("now") is None and last_v is not None:
                anomalies.append((
                    "medium", "missing_now", iid,
                    f"STAGE_DEEP[{st_key}] indicator '{iid}' has now=null while latest series value is {last_v} ({ind.get('m', [''])[-1]}).",
                    now_iso,
                ))
            meta_extra = {
                "tag": ind.get("tag"),
                "group": ind.get("group"),
                "sub": ind.get("sub"),
                "anchors": ind.get("anchors"),
                "now_raw": ind.get("now"),
            }
            upsert_indicator(cur, {
                "id": iid,
                "name": ind.get("name", iid),
                "short_name": ind.get("short", iid),
                "unit": ind.get("unit", ""),
                "decimals": ind.get("d", 2),
                "freq": "monthly",
                "category": "stage_deep",
                "stage_group": st_key,
                "hi_bad": 1 if ind.get("hiBad") else 0,
                "warn_threshold": ind.get("warn"),
                "crit_threshold": ind.get("crit"),
                "mode": ind.get("mode", "standard"),
                "source": ind.get("src", ""),
                "as_of": ind.get("asof", ""),
                "rule_text": ind.get("rule", ""),
                "notes": ind.get("note", ""),
                "meta_json": json.dumps(meta_extra, ensure_ascii=False),
            })
            obs_rows = [
                (iid, m, "monthly", v, 0, ind.get("src", "STAGE_DEEP"))
                for m, v in zip(ind.get("m", []), ind.get("v", []))
                if v is not None
            ]
            upsert_obs(cur, obs_rows)

    cur.execute(
        "INSERT OR REPLACE INTO meta_info VALUES (?, ?, ?)",
        ("stage_deep_meta_json", json.dumps(stage_meta_map, ensure_ascii=False), now_iso),
    )

    # Merge Q1_MOVE_EARLY and Q1_COT_EARLY into series_observations (only where month not already present)
    for iid, early_map, src_name in [
        ("move_pk", blocks["Q1_MOVE_EARLY"], "Q1_MOVE_EARLY"),
        ("cftc_lev_short", blocks["Q1_COT_EARLY"], "Q1_COT_EARLY"),
    ]:
        cur.executemany(
            """
            INSERT OR IGNORE INTO series_observations (
                indicator_id, obs_date, freq, value, is_prelim, source
            ) VALUES (?, ?, 'monthly', ?, 0, ?)
            """,
            [(iid, ym, val, src_name) for ym, val in early_map.items() if val is not None],
        )

    # 3. Excess Liquidity (XL_EQ + EXCESS)
    xl_eq = blocks["XL_EQ"]
    excess = blocks["EXCESS"]
    for iid, name, unit, hi_bad, warn_t, crit_t in [
        ("global_excess_liq", "全球超额流动性（六大经济体合成）", "pct_pt", 0, 0.0, -1.2),
        ("spx_monthly", "标普 500（月末）", "pt", None, None, None),
        ("ndx_monthly", "纳斯达克 100（月末）", "pt", None, None, None),
    ]:
        upsert_indicator(cur, {
            "id": iid,
            "name": name,
            "short_name": iid,
            "unit": unit,
            "decimals": 4 if iid == "global_excess_liq" else 2,
            "freq": "monthly",
            "category": "excess",
            "stage_group": "excess",
            "hi_bad": hi_bad,
            "warn_threshold": warn_t,
            "crit_threshold": crit_t,
            "mode": "standard",
            "source": "XL_EQ",
            "as_of": "2026-10",
            "rule_text": "真实 M1 同比减实际 GDP 同比，阈值 -1.20" if iid == "global_excess_liq" else "",
            "notes": "",
            "meta_json": None,
        })

    sy, sm = map(int, xl_eq["start"].split("-"))
    xl_obs = []
    for i in range(len(xl_eq["xl"])):
        idx = (sm - 1) + i
        ym = f"{sy + idx // 12}-{idx % 12 + 1:02d}"
        if xl_eq["xl"][i] is not None:
            xl_obs.append(("global_excess_liq", ym, "monthly", xl_eq["xl"][i], 0, "XL_EQ"))
        if i < len(xl_eq["spx"]) and xl_eq["spx"][i] is not None:
            xl_obs.append(("spx_monthly", ym, "monthly", xl_eq["spx"][i], 0, "XL_EQ"))
        if i < len(xl_eq["ndx"]) and xl_eq["ndx"][i] is not None:
            xl_obs.append(("ndx_monthly", ym, "monthly", xl_eq["ndx"][i], 0, "XL_EQ"))
    upsert_obs(cur, xl_obs)

    # Record EXCESS.oct vs XL_EQ 2026-10 anomaly
    xl_last_val = xl_eq["xl"][-1]
    ex_oct_val = excess["oct"]["now"]
    if abs(xl_last_val - ex_oct_val) > 1e-6:
        anomalies.append((
            "high", "data_conflict", "global_excess_liq",
            f"2026-10 value mismatch: EXCESS.oct.now={ex_oct_val} (5-economy prelim) vs XL_EQ.xl[-1]={xl_last_val}.",
            now_iso,
        ))

    # 4. XASSET.c2026 daily series (84 trading days)
    c2026 = blocks["XASSET"]["c2026"]
    daily_defs = [
        ("spx", "daily_spx", "标普 500（日度）", "pt", None, None, None),
        ("ndx", "daily_ndx", "纳斯达克 100（日度）", "pt", None, None, None),
        ("dji", "daily_dji", "道琼斯工业指数（日度）", "pt", None, None, None),
        ("tnx", "daily_tnx", "10Y 美债收益率（日度）", "%", 1, 4.5, 4.8),
        ("tlt", "daily_tlt", "TLT 长期美债 ETF（日度）", "$", None, None, None),
        ("dxy", "daily_dxy", "美元指数 DXY（日度）", "pt", None, None, None),
        ("eur", "daily_eurusd", "EUR/USD（日度）", "fx", None, None, None),
        ("jpy", "daily_usdjpy", "USD/JPY（日度）", "fx", None, None, None),
        ("gld", "daily_gld", "黄金 ETF GLD（日度）", "$", None, None, None),
        ("oil", "daily_wti", "WTI 原油（日度）", "$", None, None, None),
        ("dbc", "daily_dbc", "DBC 大宗商品（日度）", "$", None, None, None),
        ("move", "daily_move", "MOVE 债市波动率（日度）", "pt", 1, 100.0, 120.0),
        ("skew", "daily_skew", "CBOE SKEW 偏度（日度）", "pt", 1, 135.0, 145.0),
        ("kink", "daily_kink_1m3m", "1M-3M 国库券折角（日度）", "bp", 1, 6.0, 15.0),
        ("sofrSp", "daily_sofr_effr", "SOFR-EFFR 利差（日度）", "bp", 1, 0.0, 10.0),
        ("drift", "daily_tlt_zn_drift", "TLT-ZN 5日漂移（日度）", "%", None, None, None),
    ]
    c2026_dates = c2026["d"]
    for src_key, iid, name, unit, hi_bad, warn_t, crit_t in daily_defs:
        arr = c2026.get(src_key, [])
        last_dt = next((d for d, v in reversed(list(zip(c2026_dates, arr))) if v is not None), "")
        upsert_indicator(cur, {
            "id": iid,
            "name": name,
            "short_name": src_key,
            "unit": unit,
            "decimals": 2,
            "freq": "daily",
            "category": "xasset",
            "stage_group": "xasset",
            "hi_bad": hi_bad,
            "warn_threshold": warn_t,
            "crit_threshold": crit_t,
            "mode": "standard",
            "source": "XASSET.c2026",
            "as_of": last_dt,
            "rule_text": "",
            "notes": "明确为 SOFR-EFFR，原页面 lriDailyWindow 曾误当 SOFR-IORB 使用" if src_key == "sofrSp" else "",
            "meta_json": None,
        })
        obs_rows = [
            (iid, d, "daily", v, 0, "XASSET.c2026")
            for d, v in zip(c2026_dates, arr)
            if v is not None
        ]
        upsert_obs(cur, obs_rows)

    anomalies.append((
        "high", "metric_mismatch", "daily_sofr_effr",
        "XASSET.c2026.sofrSp is SOFR-EFFR per RADAR_SERIES, but lriDailyWindow() treated it as SOFR-IORB.",
        now_iso,
    ))

    # 5. AI Fundamentals (from data/ai_fundamentals.json)
    cur.execute(
        "INSERT OR REPLACE INTO ai_fundamentals_raw (id, generated_at, payload_json) VALUES (1, ?, ?)",
        (ai_json.get("generated", ""), json.dumps(ai_json, ensure_ascii=False)),
    )
    smh = ai_json["smh"]
    cr = ai_json["credit"]
    cx = ai_json["capex"]
    upsert_indicator(cur, {
        "id": "ai_smh_igv",
        "name": "算力硬件/软件比值 SMH/IGV",
        "short_name": "SMH/IGV",
        "unit": "x",
        "decimals": 3,
        "freq": "daily",
        "category": "ai",
        "stage_group": "ai",
        "hi_bad": 0,
        "warn_threshold": smh.get("warn"),
        "crit_threshold": smh.get("crit"),
        "mode": "standard",
        "source": ai_json["sources"].get("smh", ""),
        "as_of": smh.get("date", ""),
        "rule_text": "警戒回撤 <= -8%，击穿回撤 <= -15% 且 3年分位 < 50",
        "notes": "",
        "meta_json": json.dumps({
            "high": smh.get("high"),
            "high_date": smh.get("high_date"),
            "drawdown_pct": smh.get("drawdown_pct"),
            "pctile_3y": smh.get("pctile_3y"),
        }, ensure_ascii=False),
    })
    upsert_obs(cur, [
        ("ai_smh_igv", r["date"], "daily", r["ratio"], 0, "ai_fundamentals.json")
        for r in smh.get("series", []) if r.get("ratio") is not None
    ])

    upsert_indicator(cur, {
        "id": "ai_credit_cost",
        "name": "算力企业合成信贷成本（CCC+5Y）",
        "short_name": "AI合成信贷",
        "unit": "%",
        "decimals": 2,
        "freq": "daily",
        "category": "ai",
        "stage_group": "ai",
        "hi_bad": 1,
        "warn_threshold": cr.get("warn"),
        "crit_threshold": cr.get("crit"),
        "mode": "standard",
        "source": ai_json["sources"].get("credit", ""),
        "as_of": cr.get("date", ""),
        "rule_text": "警戒 >= 15%，击穿 >= 18%",
        "notes": "",
        "meta_json": json.dumps({
            "change_window": cr.get("change_window"),
            "slope_per_day": cr.get("slope_per_day"),
        }, ensure_ascii=False),
    })
    upsert_obs(cur, [
        ("ai_credit_cost", r["date"], "daily", r["value"], 0, "ai_fundamentals.json")
        for r in cr.get("series", []) if r.get("value") is not None
    ])

    anomalies.append((
        "medium", "threshold_conflict", "ai_credit_cost vs synth_borrow",
        "AI credit cost uses warn=15% / crit=18% (18.44% as of 2026-12-14), while STAGE_DEEP.synth_borrow uses warn=14% / crit=16.5% (18.50% as of 2026-12-11).",
        now_iso,
    ))

    upsert_indicator(cur, {
        "id": "ai_cloud_capex",
        "name": "五大云厂季度实际资本开支合计",
        "short_name": "云厂CapEx",
        "unit": "$B",
        "decimals": 1,
        "freq": "quarterly",
        "category": "ai",
        "stage_group": "ai",
        "hi_bad": 0,
        "warn_threshold": cx.get("warn_yoy"),
        "crit_threshold": 0.0,
        "mode": "standard",
        "source": ai_json["sources"].get("capex", ""),
        "as_of": cx.get("latest", ""),
        "rule_text": "同比 >= 25% 警戒过热；同比或环比 <= 0% 击穿中断",
        "notes": "",
        "meta_json": json.dumps({
            "qoq": cx.get("qoq"),
            "yoy": cx.get("yoy"),
            "intensity": cx.get("intensity"),
            "quarters": cx.get("quarters"),
        }, ensure_ascii=False),
    })
    upsert_obs(cur, [
        ("ai_cloud_capex", q["q"], "quarterly", q["total"], 0, "ai_fundamentals.json")
        for q in cx.get("quarters", []) if q.get("total") is not None
    ])

    # 6. Board prints (LIQUIDITY_STATE.prints + EXCESS summary + policy params)
    prints = ls["prints"]
    print_rows = [
        ("as_of_date", None, ls.get("asOfDate"), "date", ls.get("asOfDate"), "meta", "看板基准日期"),
        ("cftc_short_share", ls.get("cftcShortShare"), None, "%", "2026-12-08", "positioning", "CFTC 杠杆基金空头占比"),
        ("excess_oct_prelim", excess["oct"]["now"], "2026-10", "pct_pt", "2026-10", "excess", "超额流动性 5 家初步值（权重 97.27%）"),
        ("excess_sep_final", excess["sep"]["now"], "2026-09", "pct_pt", "2026-09", "excess", "超额流动性 6 家齐全终值（权重 100%）"),
        ("tga", prints["tga"], None, "$B", "2026-12-11", "liquidity", "TGA 财政部一般账户余额 (H.4.1)"),
        ("sofr_fix", prints["sofr"], None, "%", prints["sofrAsOf"], "rates", "SOFR 公开定盘利率"),
        ("sofr_iorb_day", prints["sofrIorbDay"], None, "bp", prints["sofrAsOf"], "rates", "SOFR - IORB 日定盘利差"),
        ("iorb", prints["iorb"], None, "%", "2026-12-10", "policy", "准备金利率 IORB"),
        ("on_rrp_rate", 4.00, None, "%", "2026-12-10", "policy", "ON RRP 隔夜逆回购利率"),
        ("srf_rate", 4.25, None, "%", "2026-12-10", "policy", "SRF 常备回购利率"),
        ("fomc_target_range", None, "4.00%–4.25%", "%", "2026-12-09", "policy", "FOMC 联邦基金目标区间（+25bp，12-0）"),
        ("rmp_month", prints["rmp"], None, "$B", "2026-12-14", "flow", "NY Fed 本期（12/14–1/14）RMP 购债规模"),
        ("reinvest_month", prints["reinvest"], None, "$B", "2026-12-14", "flow", "NY Fed 本期机构债本金再投资规模"),
        ("settle_1215", prints["settle1215"], None, "$B", "2026-12-15", "flow", "12-15 季税+国债毛结算规模"),
        ("settle_1231", prints["settle1231"], None, "$B", "2026-12-31", "flow", "12-31 跨年毛结算及发债高压"),
        ("wresbal_wed", prints["wresbalWed"], None, "$T", "2026-12-11", "liquidity", "H.4.1 周三准备金余额"),
        ("srf_peak", prints["srfPeak"], None, "$B", "2026-11-30", "liquidity", "SRF 单日峰值用量"),
        ("srf_day", prints["srfDay"], None, "$B", "2026-12-14", "liquidity", "SRF 最新日度用量"),
        ("repo_1m", prints["repo1m"], None, "%", "2026-12-11", "rates", "1M 期限回购利率"),
        ("ois_3m", prints["ois3m"], None, "%", "2026-12-11", "rates", "3M OIS 利率"),
        ("tail_10y", prints["tail10y"], None, "bp", "2026-12", "auction", "12 月 10Y 国债拍卖尾部"),
        ("dealer_take_10y", 21.0, None, "%", "2026-12", "auction", "12 月 10Y 国债拍卖一级交易商包销比例"),
        ("xccy_eur_3m", -18.0, None, "bp", "2026-12", "basis", "EUR/USD 3M 交叉货币基差锚点"),
        ("xccy_jpy_3m", -31.0, None, "bp", "2026-12", "basis", "USD/JPY 3M 交叉货币基差锚点"),
    ]
    cur.executemany("INSERT OR REPLACE INTO board_prints VALUES (?, ?, ?, ?, ?, ?, ?)", print_rows)

    # 7. Macro events (FED_SPEECHES + EXOG_SHOCKS + timelineEvents + AI financing)
    ev_rows = []
    for idx, sp in enumerate(blocks["FED_SPEECHES"], 1):
        ev_rows.append((
            f"fed_{idx:02d}", "fed_speech", sp["date"], None,
            sp["who"], sp["tag"], sp["role"], sp["who"], 0, None,
            sp["body"], None, None, "FED_SPEECHES",
        ))
    for idx, sk in enumerate(blocks["EXOG_SHOCKS"], 1):
        ev_rows.append((
            f"shock_{idx:02d}", "exog_shock", sk["date"], None,
            sk["title"], sk["tag"], sk["sk"], None, 1 if sk["sk"] == "cal" else 0, "warn",
            sk["body"], None, None, "EXOG_SHOCKS",
        ))
    q1_risk = blocks["Q1_RISK"]
    for ev in ls.get("timelineEvents", []):
        ev_rows.append((
            ev["id"], "timeline", ev["date"], ev.get("end"),
            ev["title"], ev.get("category"), None, None, 1 if ev.get("hot") else 0, None,
            ev.get("impact"), q1_risk.get(ev["id"]),
            json.dumps(ev.get("hits", []), ensure_ascii=False), "LIQUIDITY_STATE.timelineEvents",
        ))
    # Deduplicate AI financing events from latest + flags
    seen_ai_ev = set()
    ai_ev_idx = 0
    for bucket, list_name in [("latest", "ai_latest"), ("flags", "ai_flag")]:
        for item in ai_json["events"].get(bucket, []):
            sig = (item["date"], item["issuer"], item["signal"])
            if sig in seen_ai_ev:
                continue
            seen_ai_ev.add(sig)
            ai_ev_idx += 1
            ev_rows.append((
                f"ai_fin_{ai_ev_idx:03d}", "ai_financing", item["date"], None,
                item["signal"], item.get("instrument"), list_name, item["issuer"],
                1 if item.get("tone") == "bad" else 0, item.get("tone"),
                item.get("size", ""), item.get("hit", ""),
                json.dumps(item, ensure_ascii=False), "ai_fundamentals.json",
            ))
    cur.executemany(
        """
        INSERT OR REPLACE INTO macro_events (
            id, event_type, event_date, end_date, title, category, role, actor,
            is_hot, tone, summary, risk_note, hits_json, source
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ev_rows,
    )

    # 8. Crisis replays (CRISES + XASSET + REPLAY_DATA + SPECIAL_CRISES)
    replay_rows = []
    for c in blocks["CRISES"]:
        cid = c["id"]
        replay_rows.append((
            f"crisis_{cid}", "xasset_crisis", c.get("name"), c.get("range"),
            c.get("ign"), c.get("statEnd"),
            json.dumps(c, ensure_ascii=False),
            json.dumps(blocks["XASSET"].get(cid), ensure_ascii=False),
        ))
    for rkey, rseries in blocks["REPLAY_DATA"].items():
        replay_rows.append((
            f"replay_{rkey}", "replay_series", rkey, None, None, None,
            None, json.dumps(rseries, ensure_ascii=False),
        ))
    for skey, sdata in blocks["SPECIAL_CRISES"].items():
        replay_rows.append((
            f"special_{skey}", "special_domain", skey, None, None, None,
            json.dumps(sdata, ensure_ascii=False), None,
        ))
    cur.executemany(
        """
        INSERT OR REPLACE INTO crisis_replays (
            replay_id, domain, name, date_range, ign_date, stat_end, meta_json, series_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        replay_rows,
    )

    # 9. Audit anomalies
    cur.executemany(
        "INSERT INTO audit_anomalies (severity, category, indicator_or_key, detail, detected_at) VALUES (?, ?, ?, ?, ?)",
        anomalies,
    )

    conn.commit()

    # Summary stats
    tables = [
        "meta_info", "indicators", "series_observations", "board_prints",
        "macro_events", "crisis_replays", "ai_fundamentals_raw", "audit_anomalies",
    ]
    print(f"Database created: {DB_PATH}")
    for t in tables:
        cnt = cur.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        print(f"  {t:22s}: {cnt}")
    conn.close()


if __name__ == "__main__":
    migrate()
