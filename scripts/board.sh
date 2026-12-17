#!/bin/zsh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
PYTHON="/opt/homebrew/bin/python3"
LABEL="com.macroinsights.usd-liquidity-fetch"
PLIST_SRC="$SCRIPT_DIR/$LABEL.plist"
PLIST_DST="$HOME/Library/LaunchAgents/$LABEL.plist"
UID_NUM="$(id -u)"

usage() {
  cat <<'EOF'
美元流动性危机传导监控 · 本地运维脚本 (scripts/board.sh)

用法: ./scripts/board.sh <命令>

  fetch           立刻前台拉取最新数据并重新导出 data/live_board.json
  export          仅从 data/liquidity.db 重新导出 JSON（不联网）
  serve [port]    启动本地 HTTP 服务（默认 8765）并在浏览器打开看板
  sync            从 GitHub 拉取云端最新 DB 与 JSON（本地改动前先运行）
  kick            通过 macOS launchd 后台立即触发一次抓取任务
  status          查看 launchd 定时任务状态与当前数据最新日期/LRI
  logs            查看最近一次后台抓取日志
  enable          安装并启用每日 09:30 & 21:30 定时抓取任务
  disable         停用并卸载定时抓取任务
EOF
}

cmd="${1:-help}"
case "$cmd" in
  fetch)
    "$PYTHON" "$SCRIPT_DIR/fetch_live_data.py"
    ;;
  export)
    "$PYTHON" "$SCRIPT_DIR/export_board_json.py"
    ;;
  serve)
    PORT="${2:-8765}"
    echo "启动本地看板服务: http://127.0.0.1:${PORT}/index.html （按 Ctrl+C 停止）"
    (sleep 1 && open "http://127.0.0.1:${PORT}/index.html") &
    cd "$REPO"
    "$PYTHON" -m http.server "$PORT" --bind 127.0.0.1
    ;;
  sync)
    cd "$REPO"
    git pull --rebase origin main
    ;;
  kick)
    launchctl kickstart -k "gui/${UID_NUM}/${LABEL}"
    echo "已触发后台任务 ${LABEL}，约 15 秒后可用 './scripts/board.sh logs' 查看结果。"
    ;;
  status)
    echo "=== launchd 定时任务 ==="
    launchctl list | grep "$LABEL" || echo "未加载（可运行 ./scripts/board.sh enable 启用）"
    echo ""
    echo "=== live_board.json 摘要 ==="
    "$PYTHON" - "$REPO/data/live_board.json" <<'PY'
import json, sys
b = json.load(open(sys.argv[1], encoding="utf-8"))
m = b["meta"]
lri = b["lri"]["live_daily"]
st = b["stage_state"]["active_stage"]
print(f"生成时间 : {m['generated_at']}")
print(f"基准日期 : {m['as_of_date']}")
print(f"LRI 日度 : {lri['score']}/100 ({lri['date']})")
print(f"当前阶段 : {st['code']} · {st['name']}")
PY
    ;;
  logs)
    echo "=== logs/launchd_stdout.log (最近 40 行) ==="
    tail -n 40 "$REPO/logs/launchd_stdout.log" 2>/dev/null || echo "(暂无)"
    echo ""
    echo "=== logs/launchd_stderr.log (最近 20 行) ==="
    tail -n 20 "$REPO/logs/launchd_stderr.log" 2>/dev/null || echo "(暂无)"
    ;;
  enable)
    mkdir -p "$HOME/Library/LaunchAgents" "$REPO/logs"
    cp "$PLIST_SRC" "$PLIST_DST"
    plutil -lint "$PLIST_DST"
    launchctl bootout "gui/${UID_NUM}" "$PLIST_DST" 2>/dev/null || true
    launchctl bootstrap "gui/${UID_NUM}" "$PLIST_DST"
    launchctl list | grep "$LABEL"
    echo "已启用定时任务（每日 09:30 & 21:30）。"
    ;;
  disable)
    launchctl bootout "gui/${UID_NUM}" "$PLIST_DST" 2>/dev/null || true
    echo "已停用定时任务 ${LABEL}。"
    ;;
  *)
    usage
    ;;
esac
