#!/usr/bin/env python3
"""Read the four local AI CSVs and write data/ai_fundamentals.json.

Search is by folder name, so a small move of the parent directory still matches.
Only the Python standard library is used.
"""
import csv
import json
import os
import re
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
OUT = REPO / "data" / "ai_fundamentals.json"
HTML = REPO / "index.html"

NEEDLES = {
    "smh": ("SMH_IGV比值", "SMH_IGV_ratio_daily.csv"),
    "credit": ("合成信贷成本", "credit_oas_daily.csv"),
    "capex": ("云厂资本开支", "五季_实际CapEx.csv"),
    "events": ("AI数据中心融资事件", "融资事件.csv"),
}
SKIP_DIR = {"Library", "Containers", "node_modules", ".git", "Applications", "Pictures", "Movies", "Music"}
# 高风险只认原文里的断融、延期、募不满、折价甩售、去杠杆、为保现金终止。
# 不用「delay」做子串：delayed_draw 是递延提款，不是延期。
# 不用单独的「高收益」「未提」「待定」：投资级债的对照句、已签未提、发行待定价留在观察档。
BAD_WORDS = (
    "融资链断点", "融不到", "financing_not_secured", "pausing", "暂停",
    "出现延期", "deadline_pushed", "募不满", "priced_downsized",
    "折价甩", "不可抗力", "去杠杆", "保现金", "流动性收紧",
)
WARN_WORDS = (
    "折价", "变窄", "待定", "not_priced", "更贵", "高利差", "托管",
    "溢价收窄", "尚未财务关闭", "缩量", "提款仍附条件",
    "要退", "未提", "大跌",
)
CAPEX_PARTS = (
    ("AMZN", "AMZN_PPE净_十亿美元"),
    ("MSFT", "MSFT_PPE现金_十亿美元"),
    ("GOOGL", "GOOGL_PPE购置_十亿美元"),
    ("META", "META_公司CapEx_PPE加租赁本金_十亿美元"),
    ("ORCL", "ORCL_Capex_十亿美元"),
)


def roots():
    home = Path.home()
    found = [REPO, home / "Desktop" / "MacroInsights", home / "AI公共数据库", home / "Desktop"]
    out, seen = [], set()
    for p in found:
        try:
            rp = p.resolve()
        except OSError:
            continue
        if rp in seen or not rp.exists():
            continue
        seen.add(rp)
        out.append(rp)
    return out


def walk_files(root, depth=6):
    root = str(root)
    base = root.rstrip(os.sep).count(os.sep)
    for dirpath, dirnames, filenames in os.walk(root):
        rel_depth = dirpath.count(os.sep) - base
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR and not d.startswith(".")]
        if rel_depth > depth:
            dirnames[:] = []
            continue
        if "Containers" in dirpath or "/Library/" in dirpath:
            dirnames[:] = []
            continue
        for name in filenames:
            yield Path(dirpath) / name


def locate():
    hits = {k: [] for k in NEEDLES}
    for root in roots():
        for path in walk_files(root):
            for key, (folder, filename) in NEEDLES.items():
                if path.name != filename:
                    continue
                if folder not in str(path.parent):
                    continue
                hits[key].append(path)
    chosen = {}
    for key, paths in hits.items():
        if not paths:
            raise SystemExit("找不到 " + NEEDLES[key][0] + "/" + NEEDLES[key][1])
        paths.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        chosen[key] = paths[0]
    return chosen


def read_csv(path):
    with path.open(newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def num(text):
    if text is None:
        return None
    s = str(text).strip().replace(",", "").replace("%", "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def rnd(v, d):
    if v is None:
        return None
    return round(v, d)


def slope(vals):
    n = len(vals)
    if n < 2:
        return None
    mx = (n - 1) / 2
    my = sum(vals) / n
    nume = 0.0
    deno = 0.0
    for i, y in enumerate(vals):
        dx = i - mx
        nume += dx * (y - my)
        deno += dx * dx
    if deno == 0:
        return None
    return nume / deno


def tone_of(row):
    blob = " ".join([
        row.get("appetite_signal") or "",
        row.get("status") or "",
        row.get("instrument") or "",
    ]).lower()
    for word in BAD_WORDS:
        if word.lower() in blob:
            return "bad", word
    for word in WARN_WORDS:
        if word in blob:
            return "warn", word
    return "ok", ""


def short(text, n):
    s = re.sub(r"\s+", " ", text or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def build_smh(rows):
    pts = []
    pctile = None
    for row in rows:
        v = num(row.get("SMH_IGV_ratio"))
        if row.get("date") and v is not None:
            pts.append({"date": row["date"], "ratio": rnd(v, 5)})
            p = num(row.get("ratio_pctile_3y"))
            if p is not None:
                pctile = p
    tail = pts[-90:]
    if not tail:
        raise SystemExit("SMH/IGV 没有可用比值")
    last = tail[-1]
    high = max(tail, key=lambda p: p["ratio"])
    dd = (last["ratio"] / high["ratio"] - 1) * 100
    return {
        "date": last["date"],
        "ratio": last["ratio"],
        "high": high["ratio"],
        "high_date": high["date"],
        "drawdown_pct": rnd(dd, 2),
        "pctile_3y": rnd(pctile, 1) if pctile is not None else None,
        "n": len(tail),
        "warn": -8,
        "crit": -15,
        "series": tail,
    }


def build_credit(rows):
    pts = []
    for row in rows:
        v = num(row.get("CCC_plus_DGS5"))
        if row.get("date") and v is not None:
            pts.append({"date": row["date"], "value": rnd(v, 2)})
    tail = pts[-30:]
    if not tail:
        raise SystemExit("合成信贷成本没有可用读数")
    last = tail[-1]
    chg = last["value"] - tail[0]["value"]
    return {
        "date": last["date"],
        "value": last["value"],
        "change_window": rnd(chg, 2),
        "slope_per_day": rnd(slope([p["value"] for p in tail]), 4),
        "n": len(tail),
        "warn": 15,
        "crit": 18,
        "series": tail,
    }


def build_capex(rows):
    quarters = []
    for row in rows:
        q = (row.get("期间_日历近似") or "").strip()
        if not re.fullmatch(r"20\d\dQ[1-4]", q):
            continue
        parts = {}
        for name, col in CAPEX_PARTS:
            v = num(row.get(col))
            if v is not None:
                parts[name] = rnd(v, 3)
        if len(parts) < 5:
            continue
        quarters.append({
            "q": q,
            "total": rnd(sum(parts.values()), 3),
            "parts": parts,
            "note": short(row.get("标签") or "", 24),
        })
    quarters.sort(key=lambda x: x["q"])
    keep = [q for q in quarters if "2025Q3" <= q["q"] <= "2026Q3"]
    if not keep:
        raise SystemExit("云厂资本开支没有 2025Q3–2026Q3")
    by_q = {q["q"]: q["total"] for q in keep}
    for i, q in enumerate(keep):
        prev = keep[i - 1]["total"] if i else None
        yoy_q = q["q"][:4] and q["q"]
        prior_year = str(int(q["q"][:4]) - 1) + q["q"][4:]
        q["qoq"] = rnd((q["total"] / prev - 1) * 100, 1) if prev else None
        q["yoy"] = rnd((q["total"] / by_q[prior_year] - 1) * 100, 1) if prior_year in by_q else None
    last = keep[-1]
    return {
        "latest": last["q"],
        "total": last["total"],
        "qoq": last["qoq"],
        "yoy": last["yoy"],
        "intensity": rnd(last["total"] / (sum(q["total"] for q in keep) / len(keep)), 2),
        "warn_yoy": 25,
        "crit_yoy": 60,
        "quarters": keep,
    }


def build_events(rows):
    cleaned = []
    for row in rows:
        if not row.get("date"):
            continue
        tone, hit = tone_of(row)
        cleaned.append({
            "date": row["date"],
            "issuer": short(row.get("issuer") or "", 48),
            "instrument": short(row.get("instrument") or "", 42),
            "size": short(row.get("size") or "", 72),
            "signal": short(row.get("appetite_signal") or "", 42),
            "tone": tone,
            "hit": hit,
        })
    cleaned.sort(key=lambda r: r["date"])
    flags = [r for r in cleaned if r["tone"] == "bad"]
    return {
        "n": len(cleaned),
        "latest_date": cleaned[-1]["date"] if cleaned else "",
        "bad_n": len(flags),
        "warn_n": sum(1 for r in cleaned if r["tone"] == "warn"),
        "rule": "高风险只认原文里的断融或停工、银团延期、募不满、折价甩售、去杠杆、为保现金终止。折价重开、渠道变窄、待定价、递延提款、已签未提放在观察档。",
        "latest": list(reversed(cleaned[-10:])),
        "flags": flags,
    }


def main():
    paths = locate()
    payload = {
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "sources": {k: str(v) for k, v in paths.items()},
        "smh": build_smh(read_csv(paths["smh"])),
        "credit": build_credit(read_csv(paths["credit"])),
        "capex": build_capex(read_csv(paths["capex"])),
        "events": build_events(read_csv(paths["events"])),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    refresh_fallback(payload)
    smh, cr, cx, ev = payload["smh"], payload["credit"], payload["capex"], payload["events"]
    print("wrote", OUT)
    print("SMH", smh["date"], smh["ratio"], "high", smh["high"], smh["high_date"], "dd", smh["drawdown_pct"])
    print("credit", cr["date"], cr["value"], "chg", cr["change_window"], "slope", cr["slope_per_day"])
    print("capex", cx["latest"], cx["total"], "yoy", cx["yoy"], "qoq", cx["qoq"])
    print("events", ev["n"], "bad", ev["bad_n"], "warn", ev["warn_n"], "latest", ev["latest_date"])


def refresh_fallback(payload):
    if not HTML.exists():
        return
    text = HTML.read_text(encoding="utf-8")
    start, end = "/* AI_FUND_FALLBACK_START */", "/* AI_FUND_FALLBACK_END */"
    if start not in text or end not in text:
        return
    block = start + "\nconst AI_FUND_FALLBACK = " + json.dumps(payload, ensure_ascii=False) + ";\n" + end
    HTML.write_text(text[: text.index(start)] + block + text[text.index(end) + len(end):], encoding="utf-8")
    print("refreshed fallback in index.html")


if __name__ == "__main__":
    main()
