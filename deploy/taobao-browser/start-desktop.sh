#!/bin/sh
set -eu

# noVNC 只用于人工扫码和门禁维护；正式 worker 使用独立的 xvfb-run。
export DISPLAY="${DISPLAY:-:99}"
screen="${TAOBAO_SCREEN:-1365x768x24}"

Xvfb "$DISPLAY" -screen 0 "$screen" -nolisten tcp &
xvfb_pid=$!

# 等待虚拟显示器可用，避免窗口管理器和 Chromium 抢跑。
attempt=0
until xdpyinfo -display "$DISPLAY" >/dev/null 2>&1; do
    attempt=$((attempt + 1))
    if [ "$attempt" -ge 50 ]; then
        echo "Xvfb 启动超时" >&2
        exit 1
    fi
    sleep 0.1
done

openbox-session >/tmp/openbox.log 2>&1 &
openbox_pid=$!
x11vnc -display "$DISPLAY" -localhost -forever -shared -nopw -rfbport 5900 >/tmp/x11vnc.log 2>&1 &
vnc_pid=$!
websockify --web=/usr/share/novnc 6080 localhost:5900 >/tmp/novnc.log 2>&1 &
novnc_pid=$!

login_pid=""
cleanup() {
    trap - EXIT INT TERM
    if [ -n "$login_pid" ]; then
        kill -TERM "$login_pid" 2>/dev/null || true
        wait "$login_pid" 2>/dev/null || true
    fi
    kill "$novnc_pid" "$vnc_pid" "$openbox_pid" "$xvfb_pid" 2>/dev/null || true
    wait "$novnc_pid" "$vnc_pid" "$openbox_pid" "$xvfb_pid" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

python /app/scripts/taobao_login.py \
    --maintenance-mode \
    --profile-dir "${TAOBAO_PROFILE_DIR:-/data/taobao-profile}" \
    --state-file "${TAOBAO_STATE_SNAPSHOT:-/data/taobao-profile/storage-state.json}" &
login_pid=$!
wait "$login_pid"
