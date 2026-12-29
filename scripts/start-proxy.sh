#!/usr/bin/env bash
# ==============================================================================
# Token Board 代理启动脚本
# Usage:
#   bash scripts/start-proxy.sh              # 前台启动（调试用）
#   bash scripts/start-proxy.sh --debug      # 暂停 systemd，前台详细调试
#   bash scripts/start-proxy.sh --daemon     # 后台启动
#   bash scripts/start-proxy.sh --install    # 安装为 systemd 用户服务（开机自启）
#   bash scripts/start-proxy.sh --uninstall  # 移除 systemd 服务
#   bash scripts/start-proxy.sh --verify-binary <path>  # 只校验产物不含崩溃标记后退出
# ==============================================================================
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PROXY_BIN="$SCRIPT_DIR/proxy/build/token_proxy"
TOKEN_BOARD_DB="$SCRIPT_DIR/data/token-board.db"
SCHEMA_DIR="${TB_SCHEMA_DIR:-$SCRIPT_DIR/schema}"
DASHBOARD_DB="$SCRIPT_DIR/data/dashboard.db"
PROXY_PID_FILE="$SCRIPT_DIR/data/token_proxy.pid"
PROXY_PORT="${TB_PROXY_PORT:-8800}"

SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SERVICE_NAME="${TB_SERVICE_NAME:-token-proxy}"
SERVICE_FILE="${TB_SERVICE_FILE:-$SYSTEMD_USER_DIR/${SERVICE_NAME}.service}"
DEBUG_SERVICE_WAS_ACTIVE=false

# ── Colors ──
RED='\033[0;31m'; GREEN='\033[0;32m'; CYAN='\033[0;36m'; NC='\033[0m'

# ── Artifact guard ──
# Only the test target (token_proxy_test) defines TB_ENABLE_TEST_CRASH, so a
# production artifact must never carry the injected marker. Every mode that
# executes or installs $PROXY_BIN runs this check first; --verify-binary exposes
# the same check as a standalone entry point (CTest case start_proxy_binary_guard).
CRASH_MARKER="TB_TEST_CRASH_AFTER_SPOOL_SYNC"

verify_binary() {
    local binary="$1"
    if [ ! -f "$binary" ]; then
        echo "[ERROR] 代理产物不存在: $binary" >&2
        return 1
    fi
    if ! command -v grep > /dev/null 2>&1; then
        echo "[ERROR] 未找到 grep，无法校验崩溃标记: $binary" >&2
        return 1
    fi
    if grep -q --binary-files=text "$CRASH_MARKER" "$binary"; then
        echo "[ERROR] $binary contains $CRASH_MARKER; refusing to start" >&2
        return 1
    fi
    return 0
}

if [ "${1:-}" = "--verify-binary" ]; then
    if [ -z "${2:-}" ]; then
        echo "Usage: bash scripts/start-proxy.sh --verify-binary <path>" >&2
        exit 2
    fi
    verify_binary "$2" || exit 1
    exit 0
fi

# ── Build if needed ──
if [ "${1:-}" != "--uninstall" ] && [ ! -f "$PROXY_BIN" ]; then
    echo "[INFO] 代理未编译，开始编译..."
    cd "$SCRIPT_DIR/proxy"
    # Production build only: the test suite (and its Python test-interpreter
    # check) is not needed here, so keep tests out of this configure.
    cmake -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF > /dev/null 2>&1
    BUILD_JOBS="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2)"
    cmake --build build -j"$BUILD_JOBS" > /dev/null 2>&1
    cd "$SCRIPT_DIR"
    echo "[INFO] 编译完成"
fi

# ── Artifact guard ──
# --uninstall only removes the unit file and never touches $PROXY_BIN, so it is
# the one mode that keeps running without an artifact check.
if [ "${1:-}" != "--uninstall" ]; then
    verify_binary "$PROXY_BIN" || exit 1
fi

# ── Functions ──

select_python() {
    local candidate
    if [ -n "${TB_PYTHON_BIN:-}" ]; then
        candidate="$TB_PYTHON_BIN"
        if [[ "$candidate" != /* ]] || [ ! -x "$candidate" ] ||
           ! "$candidate" -c 'import flask, requests' >/dev/null 2>&1; then
            echo "[ERROR] TB_PYTHON_BIN must be an absolute Python path with flask and requests: $candidate" >&2
            return 1
        fi
        printf '%s\n' "$candidate"
        return
    fi
    for candidate in "${VIRTUAL_ENV:+$VIRTUAL_ENV/bin/python}" \
                     "$SCRIPT_DIR/.venv/bin/python" \
                     "$SCRIPT_DIR/venv/bin/python" \
                     "$(command -v python3 2>/dev/null || true)"; do
        [ -n "$candidate" ] || continue
        [ -x "$candidate" ] || continue
        if [[ "$candidate" != /* ]]; then
            candidate="$(cd -P "$(dirname "$candidate")" && pwd)/$(basename "$candidate")"
        fi
        if "$candidate" -c 'import flask, requests' >/dev/null 2>&1; then
            printf '%s\n' "$candidate"
            return
        fi
    done
    echo "[ERROR] no Python interpreter with flask and requests was found" >&2
    echo "        Create a virtualenv at $SCRIPT_DIR/.venv (e.g. python3 -m venv .venv && .venv/bin/pip install -e .)" >&2
    echo "        or set TB_PYTHON_BIN=/absolute/path/to/python3 and retry." >&2
    return 1
}

process_command() {
    local pid="$1"
    if [ -r "/proc/$pid/cmdline" ]; then
        tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true
    else
        ps -p "$pid" -o command= 2>/dev/null || true
    fi
}

is_managed_proxy_pid() {
    local pid="$1" command
    command="$(process_command "$pid")"
    [[ "$command" == *"$PROXY_BIN"* ]]
}

stop_managed_proxy_pid() {
    local pid="$1"
    kill "$pid" 2>/dev/null || true
    for ((i = 1; i <= 15; i++)); do
        if ! kill -0 "$pid" 2>/dev/null; then
            return 0
        fi
        sleep 1
    done
    echo "[proxy] 进程未在 15 秒内退出，强制停止 (PID: $pid)" >&2
    kill -9 "$pid" 2>/dev/null || true
    for ((i = 1; i <= 5; i++)); do
        if ! kill -0 "$pid" 2>/dev/null; then
            return 0
        fi
        sleep 0.2
    done
    ! kill -0 "$pid" 2>/dev/null
}

verify_schema() {
    local python_bin
    python_bin="$(select_python)" || return 1
    PYTHONPATH="$SCRIPT_DIR${PYTHONPATH:+:$PYTHONPATH}" \
        "$python_bin" -c '
from app.db.schema_upgrade import verify_current_database
import sys
verify_current_database(sys.argv[1], "token-board", sys.argv[2])
' "$TOKEN_BOARD_DB" "$SCHEMA_DIR" || {
        echo "[ERROR] 数据库未处于当前 schema，请运行 bash start.sh --all" >&2
        return 1
    }
}

do_install() {
    echo -e "${CYAN}安装 Token Board 代理为 systemd 用户服务...${NC}"
    echo ""

    verify_schema

    mkdir -p "$(dirname "$SERVICE_FILE")"

    cat > "$SERVICE_FILE" << EOF
[Unit]
Description=Token Board API Proxy
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$SCRIPT_DIR
Environment=PYTHONPATH=$SCRIPT_DIR
ExecStart=$PROXY_BIN --db $TOKEN_BOARD_DB --host 127.0.0.1 --port $PROXY_PORT
Restart=always
RestartSec=5
# Keep info/debug out of the persistent journal; warnings/errors remain there.
StandardOutput=null
StandardError=journal

[Install]
WantedBy=default.target
EOF

    systemctl --user daemon-reload
    systemctl --user enable "$SERVICE_NAME"
    systemctl --user start "$SERVICE_NAME"

    echo ""
    echo -e "${GREEN}✓ 服务已安装并启动${NC}"
    echo ""
    echo "常用命令："
    echo "  systemctl --user status $SERVICE_NAME    # 查看状态"
    echo "  systemctl --user stop $SERVICE_NAME      # 停止代理"
    echo "  systemctl --user restart $SERVICE_NAME   # 重启代理"
    echo "  journalctl --user -u $SERVICE_NAME -f    # 查看 warning/error"
    echo "  bash scripts/start-proxy.sh --debug     # 终端查看完整 debug"
    echo ""
    echo "代理地址: http://localhost:$PROXY_PORT/v1"
}

do_uninstall() {
    echo -e "${CYAN}移除 systemd 服务...${NC}"
    systemctl --user stop "$SERVICE_NAME" 2>/dev/null || true
    systemctl --user disable "$SERVICE_NAME" 2>/dev/null || true
    rm -f "$SERVICE_FILE"
    systemctl --user daemon-reload
    echo -e "${GREEN}✓ 服务已移除${NC}"
}

do_start() {
    verify_schema
    echo -e "${CYAN}启动代理 (前台)...${NC}"
    echo "  端口: $PROXY_PORT"
    echo "  数据库: $TOKEN_BOARD_DB"
    echo "  按 Ctrl+C 停止"
    echo ""
    exec "$PROXY_BIN" --db "$TOKEN_BOARD_DB" --host 127.0.0.1 --port "$PROXY_PORT"
}

do_debug() {
    verify_schema

    cleanup_debug() {
        local status=$?
        trap - EXIT INT TERM
        if $DEBUG_SERVICE_WAS_ACTIVE; then
            echo -e "${CYAN}恢复 systemd 服务 $SERVICE_NAME...${NC}"
            if ! systemctl --user start "$SERVICE_NAME"; then
                echo -e "${RED}[ERROR] 无法恢复 systemd 服务 $SERVICE_NAME${NC}" >&2
                [ "$status" -eq 0 ] && status=1
            fi
        fi
        exit "$status"
    }
    trap cleanup_debug EXIT
    trap 'exit 130' INT TERM

    if command -v systemctl >/dev/null 2>&1 &&
       systemctl --user is-active --quiet "$SERVICE_NAME"; then
        DEBUG_SERVICE_WAS_ACTIVE=true
        echo -e "${CYAN}暂停 systemd 服务 $SERVICE_NAME，进入前台 debug...${NC}"
        systemctl --user stop "$SERVICE_NAME"
    fi

    echo "详细日志直接输出到当前终端；按 Ctrl+C 退出并恢复原服务状态。"
    "$PROXY_BIN" --db "$TOKEN_BOARD_DB" \
        --host 127.0.0.1 --port "$PROXY_PORT" --log-level debug
}

do_daemon() {
    verify_schema
    mkdir -p "$(dirname "$PROXY_PID_FILE")"
    if [ -f "$PROXY_PID_FILE" ]; then
        local existing_pid
        existing_pid="$(sed -n '1p' "$PROXY_PID_FILE" 2>/dev/null || true)"
        if [[ "$existing_pid" =~ ^[0-9]+$ ]] && kill -0 "$existing_pid" 2>/dev/null; then
            if ! is_managed_proxy_pid "$existing_pid"; then
                echo "[ERROR] token_proxy.pid 指向非本项目进程，拒绝停止: $existing_pid" >&2
                return 1
            fi
            echo "[INFO] 关闭已有代理 (PID: $existing_pid)..."
            stop_managed_proxy_pid "$existing_pid" || {
                echo "[ERROR] 无法停止已有代理进程: $existing_pid" >&2
                return 1
            }
        fi
        rm -f "$PROXY_PID_FILE"
    fi

    echo -e "${CYAN}启动代理 (后台)...${NC}"
    "$PROXY_BIN" --db "$TOKEN_BOARD_DB" --host 127.0.0.1 --port "$PROXY_PORT" &
    PROXY_PID=$!
    printf '%s\n' "$PROXY_PID" > "$PROXY_PID_FILE"
    echo -e "${GREEN}✓ 代理已启动 (PID: $PROXY_PID)${NC}"
    echo "  代理地址: http://localhost:$PROXY_PORT/v1"
    echo "  停止: kill $PROXY_PID"
}

# ── Main ──

case "${1:-}" in
    --install)   do_install ;;
    --uninstall) do_uninstall ;;
    --debug)     do_debug ;;
    --daemon)    do_daemon ;;
    *)
        echo "Usage: bash scripts/start-proxy.sh [--debug|--daemon|--install|--uninstall]"
        echo ""
        echo "  (无参数)      前台启动（调试用，Ctrl+C 停止）"
        echo "  --debug       暂停 systemd，前台输出完整 debug 日志"
        echo "  --daemon      后台启动"
        echo "  --install     安装为 systemd 用户服务，开机自启"
        echo "  --uninstall   移除 systemd 服务"
        echo "  --verify-binary <path>  只校验产物不含崩溃标记后退出（干净=0，含标记=1）"
        echo ""
        # Default: foreground
        do_start
        ;;
esac
