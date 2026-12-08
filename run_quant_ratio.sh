#!/bin/bash
# quant-ratio 投资看板 — 一键刷新脚本 v4
# 用法: ./run_quant_ratio.sh [theme]   (默认 theme=quant)
#
# v4 变更:
#   1. 渲染后跑 verify_quant.py 闸门 —— 校验不过就不提交、不推送
#   2. 推送加去重/冷却：同一信号当天只推一次，避免恒真信号天天刷屏
#   3. cron 首跑待验证：页面文案与 scripts 保持一致
# v5 (2026-12-02): QUANT_NO_PUSH=1 时跳过第 5 步独立信号推送；
#   18:30 由 dashboard_evening_summary.py 统一发一条晚报（7 段 + 链接），信号并入。

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DASHBOARD_PATH="${SCRIPT_DIR}"
PY=/Users/jren/miniforge3/bin/python3
THEME=${1:-quant}

# 2026-12-03: 任一环节异常退出 → 自检脚本发 TG（否则只写日志，静默失败没人知道）
health_on_exit() {
    rc=$?
    if [ "${rc}" -ne 0 ]; then
        ${PY} "${DASHBOARD_PATH}/dashboard_health.py" --phase crash \
            --error "run_quant_ratio.sh exit ${rc}" --notify || true
    fi
}
trap health_on_exit EXIT

echo "=== quant-ratio 投资看板刷新 (主题: ${THEME}) ==="

# 1. 收集数据 → quant_data.json + history/{theme}_{date}.json
echo "[1/5] 收集数据..."
${PY} "${DASHBOARD_PATH}/collect_quant_ratio.py" "${THEME}"

# 1b. 量化参与度：日频代理（A）+ 季度公募持仓下限（B，--if-stale 跳过）
echo "[1b/5] 量化活跃度代理 + 季度持仓..."
${PY} "${DASHBOARD_PATH}/collect_quant_activity.py" || echo "⚠️ 量化活跃度代理采集失败（非致命）"
${PY} "${DASHBOARD_PATH}/collect_quant_holdings.py" --if-stale || echo "⚠️ 量化持仓缓存刷新失败（非致命）"

# 2. 渲染 HTML（dashboard_investment.html + history/{theme}_{date}.html）
echo ""
echo "[2/5] 渲染HTML..."
cd "${DASHBOARD_PATH}" && ${PY} quant_ratio_render.py "${THEME}"

# 3. 自检闸门 —— 任一断言失败即中止（set -e），不提交脏数据、不推送
echo ""
echo "[3/5] 数据自检..."
${PY} "${DASHBOARD_PATH}/verify_quant.py"

# 4. 提交到 Git（如果已初始化）
if [ -d "${DASHBOARD_PATH}/.git" ]; then
    echo ""
    echo "[4/5] 提交Git..."
    cd "${DASHBOARD_PATH}"
    git add collect_quant_ratio.py collect_quant_activity.py collect_quant_holdings.py \
        quant_ratio_render.py verify_quant.py run_quant_ratio.sh \
        dashboard_investment.html quant_data.json risk_state.json \
        "history/${THEME}_*.html" "history/${THEME}_*.json" 2>/dev/null || true
    git commit -m "quant-ratio: update ${THEME} dashboard [$(date +%Y-%m-%d)]" 2>/dev/null \
        || echo "Git commit skipped (no changes)"
    # 2026-12-08: cron 会话读不到登录钥匙串 → 有凭据才推，否则随后的
    # com.jren.git-push（GUI 会话，每 15 分钟）会补推。
    if printf 'protocol=https\nhost=github.com\n\n' | GIT_TERMINAL_PROMPT=0 git credential fill 2>/dev/null | grep -q '^password='; then
        git push origin main 2>/dev/null || echo "Git push failed (com.jren.git-push 会在 15 分钟内补推)"
        echo "✅ Git committed + pushed."
    else
        echo "✅ Git committed（本会话取不到凭据，push 交给 com.jren.git-push）"
    fi
else
    echo ""
    echo "[4/5] 跳过Git提交（未初始化）"
fi

# 5. 投资信号 → Telegram（无触发静默；同一信号当天只推一次）
echo ""
echo "[5/5] 检查投资信号..."
SIGNAL_FILE="${DASHBOARD_PATH}/quant_push_signal.txt"
# 推送逻辑收敛到 quant_push.py（与 T+1 终刷共用；去重键=数据日+信号hash）
# 2026-12-02: 18:30 由 dashboard_evening_summary.py 统一发一条晚报（7 段 + 链接），
# 信号触发已并入晚报；设 QUANT_NO_PUSH=1 时这里不再单独推送，避免双消息。
if [ "${QUANT_NO_PUSH:-0}" = "1" ]; then
    echo "（QUANT_NO_PUSH=1：信号并入 18:30 晚报，静默）"
elif [ -f "${SIGNAL_FILE}" ] && ! grep -q "无触发" "${SIGNAL_FILE}"; then
    ${PY} "${DASHBOARD_PATH}/quant_push.py" || true
else
    echo "（无触发，静默）"
fi

echo ""
echo "[6] 刷新后自检..."
${PY} "${DASHBOARD_PATH}/dashboard_health.py" --phase evening --notify || true

echo ""
echo "=== quant-ratio ${THEME} 投资看板刷新完成 ==="
