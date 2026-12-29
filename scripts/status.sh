#!/usr/bin/env bash
# ==============================================================================
# Token Board 状态检查脚本
# Usage: bash scripts/status.sh
# ==============================================================================

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
PROXY_SERVICE_NAME="${TB_SERVICE_NAME:-token-proxy}"
MAINTENANCE_SERVICE_NAME="${TB_MAINTENANCE_SERVICE_NAME:-token-maintenance}"
PROXY_PORT="${TB_PROXY_PORT:-8800}"
DATA_DIR="${TB_DATA_DIR:-$SCRIPT_DIR/data}"
PROXY_PID_FILE="$DATA_DIR/token_proxy.pid"
MAINTENANCE_PID_FILE="$DATA_DIR/token-maintenance.pid"
MAINTENANCE_SOCKET="$DATA_DIR/token-maintenance.sock"
MAINTENANCE_HEALTH="$DATA_DIR/token-maintenance-health.json"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[0;33m'; NC='\033[0m'

ok()  { echo -e "  ${GREEN}✓${NC} $1"; }
fail(){ echo -e "  ${RED}✗${NC} $1"; }
warn(){ echo -e "  ${YELLOW}⚠${NC} $1"; }

USE_SYSTEMD=true
[ "${TB_NO_SYSTEMD:-0}" = "1" ] && USE_SYSTEMD=false
HAS_SYSTEMD=false
if $USE_SYSTEMD && command -v systemctl >/dev/null 2>&1 &&
   systemctl --user daemon-reload 2>/dev/null; then
    HAS_SYSTEMD=true
fi

select_status_python() {
    local candidate
    for candidate in "${TB_PYTHON_BIN:-}" \
                     "${VIRTUAL_ENV:+$VIRTUAL_ENV/bin/python}" \
                     "$SCRIPT_DIR/.venv/bin/python" \
                     "$SCRIPT_DIR/venv/bin/python" \
                     "$(command -v python3 2>/dev/null || true)"; do
        [ -n "$candidate" ] || continue
        [ -x "$candidate" ] || continue
        if "$candidate" -c 'import sqlite3' >/dev/null 2>&1; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

check_pid_file() {
    local label="$1" pid_file="$2"
    if [ -f "$pid_file" ]; then
        local pid
        pid="$(sed -n '1p' "$pid_file" 2>/dev/null || true)"
        if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
            ok "$label 运行中 (PID: $pid)"
        else
            warn "$label PID 文件存在但进程未运行 ($pid_file)"
        fi
    else
        warn "$label 未运行 ($pid_file 不存在)"
    fi
}

echo "============================================"
echo "  Token Board 状态检查"
echo "  $(date '+%Y-%m-%d %H:%M:%S')"
echo "============================================"
echo ""

# ── Proxy binary ──
echo "── 代理程序 ──"
PROXY_BIN="${TB_PROXY_BIN:-$SCRIPT_DIR/proxy/build/token_proxy}"
if [ -f "$PROXY_BIN" ]; then
    ok "二进制: $PROXY_BIN ($(du -h "$PROXY_BIN" | cut -f1))"
else
    fail "二进制未编译，运行 bash start.sh --all 自动构建"
fi

# ── Service / process status ──
if $HAS_SYSTEMD; then
    echo ""
    echo "── systemd 服务 ──"
    SERVICE_FILE="$SYSTEMD_USER_DIR/${PROXY_SERVICE_NAME}.service"
    if [ -f "$SERVICE_FILE" ]; then
        ok "服务文件存在"

        if systemctl --user is-active --quiet "$PROXY_SERVICE_NAME" 2>/dev/null; then
            ok "服务状态: 运行中"
        else
            warn "服务状态: 未运行 (systemctl --user start $PROXY_SERVICE_NAME)"
        fi

        if systemctl --user is-enabled --quiet "$PROXY_SERVICE_NAME" 2>/dev/null; then
            ok "开机自启: 已启用"
        else
            warn "开机自启: 未启用 (systemctl --user enable $PROXY_SERVICE_NAME)"
        fi
    else
        fail "systemd 服务未安装，运行 bash start.sh --all 自动安装"
    fi

    echo ""
    echo "── 后台维护服务 ──"
    MAINTENANCE_SERVICE_FILE="$SYSTEMD_USER_DIR/${MAINTENANCE_SERVICE_NAME}.service"
    if [ -f "$MAINTENANCE_SERVICE_FILE" ]; then
        ok "服务文件存在"
        if systemctl --user is-active --quiet "$MAINTENANCE_SERVICE_NAME" 2>/dev/null; then
            ok "服务状态: 运行中"
        else
            warn "服务状态: 未运行 (systemctl --user start $MAINTENANCE_SERVICE_NAME)"
        fi
        if systemctl --user is-enabled --quiet "$MAINTENANCE_SERVICE_NAME" 2>/dev/null; then
            ok "开机自启: 已启用"
        else
            warn "开机自启: 未启用 (systemctl --user enable $MAINTENANCE_SERVICE_NAME)"
        fi
    else
        fail "维护服务未安装，运行 bash start.sh --all 自动安装"
    fi
else
    echo ""
    echo "── 后台进程（非 systemd 模式）──"
    check_pid_file "代理进程 (token_proxy)" "$PROXY_PID_FILE"
    check_pid_file "维护进程 (token-maintenance)" "$MAINTENANCE_PID_FILE"
fi
if [ -S "$MAINTENANCE_SOCKET" ]; then
    ok "维护 socket: $MAINTENANCE_SOCKET"
else
    warn "维护 socket 不存在"
fi
if [ -f "$MAINTENANCE_HEALTH" ]; then
    ok "维护 health: $MAINTENANCE_HEALTH"
else
    warn "维护 health 不存在"
fi

# ── Proxy connectivity ──
echo ""
echo "── 代理连通性 ──"
if curl -s --max-time 3 "http://localhost:$PROXY_PORT/health" > /dev/null 2>&1; then
    HEALTH=$(curl -s "http://localhost:$PROXY_PORT/health")
    ok "端口 $PROXY_PORT 响应正常: $HEALTH"
else
    fail "端口 $PROXY_PORT 无响应"
fi

# ── Dashboard ──
echo ""
echo "── 仪表盘 ──"
PORT="${TB_DASHBOARD_PORT:-5000}"
if curl -s --max-time 3 "http://localhost:$PORT/api/summary" > /dev/null 2>&1; then
    ok "API 响应正常: http://localhost:$PORT"
else
    warn "API 无响应 (bash start.sh)"
fi

# ── Database ──
echo ""
echo "── 数据库 ──"
DB="$DATA_DIR/token-board.db"
if [ -f "$DB" ]; then
    SIZE=$(du -h "$DB" | cut -f1)
    REQUESTS="?"
    ACCOUNTS="?"
    KEYS="?"
    STATUS_PYTHON="$(select_status_python 2>/dev/null || true)"
    if [ -n "$STATUS_PYTHON" ]; then
        DB_COUNTS="$("$STATUS_PYTHON" - "$DB" <<'PY' 2>/dev/null || true
from pathlib import Path
import sqlite3
import sys

db_uri = Path(sys.argv[1]).resolve().as_uri() + "?mode=ro"
queries = (
    "SELECT COUNT(*) FROM request_log",
    "SELECT COUNT(*) FROM accounts WHERE account_kind='proxy'",
    "SELECT COUNT(*) FROM client_keys",
)
results = []
try:
    conn = sqlite3.connect(db_uri, uri=True, timeout=2.0)
    try:
        for query in queries:
            try:
                row = conn.execute(query).fetchone()
                results.append(str(row[0]) if row else "?")
            except sqlite3.Error:
                results.append("?")
    finally:
        conn.close()
except sqlite3.Error:
    results = ["?", "?", "?"]
print("\t".join(results))
PY
)"
        if [ -n "$DB_COUNTS" ]; then
            IFS=$'\t' read -r REQUESTS ACCOUNTS KEYS <<< "$DB_COUNTS"
        fi
    elif command -v sqlite3 >/dev/null 2>&1; then
        REQUESTS=$(sqlite3 "file:$DB?mode=ro" "SELECT COUNT(*) FROM request_log" 2>/dev/null || echo "?")
        ACCOUNTS=$(sqlite3 "file:$DB?mode=ro" "SELECT COUNT(*) FROM accounts WHERE account_kind='proxy'" 2>/dev/null || echo "?")
        KEYS=$(sqlite3 "file:$DB?mode=ro" "SELECT COUNT(*) FROM client_keys" 2>/dev/null || echo "?")
    fi
    REQUESTS="${REQUESTS:-?}"
    ACCOUNTS="${ACCOUNTS:-?}"
    KEYS="${KEYS:-?}"
    ok "数据库: $SIZE, 请求: $REQUESTS 条, 账户: $ACCOUNTS, 密钥: $KEYS"
else
    warn "数据库未创建（首次请求后自动生成）"
fi

echo ""
