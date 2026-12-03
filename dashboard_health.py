#!/usr/bin/env python3
"""dashboard_health.py — 投资看板刷新后的自检与报警（2026-12-03）

背景：18:30 刷新链（collect → render → verify → git push）失败时只写日志；
2026-12-02/03 主力资金源断连，看板静默空了 2 天没人发现。本脚本把
「刷新是否真的产出了当日数据」变成可推送的断言。

判据（不猜未来，只看产物契约）：
  1. quant_data.json 的 generated_at 必须是今天 → 否则刷新没跑/半途失败
  2. flows.main_flow_series 最后一日必须 == 看板数据日 date，且非 stale
  3. ETF 今日净申购不能为 None；深市当日应可用；沪市 T+1 在 final 阶段才要求
  4. HTML 存在且包含关键段；verify_quant.py 无 error
  5. Tushare 回退只作 info（说明东财断连），不判失败

阶段：
  evening  18:30 刷新后：沪市缺失属正常（T+1），不报警
  backfill 21:30 补抓后：主力仍缺 → 报警
  final    23:30 终检：主力/深市/刷新时间/渲染 → 报警（沪市此时可能尚未发布）
  morning  09:45 次日复核后：沪市 T+1 仍缺 → 报警
  crash    刷新脚本异常退出（由 shell trap 调用）

用法：
  python3 dashboard_health.py --phase evening --notify
  python3 dashboard_health.py --phase final            # 只打印，不推送
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import date, datetime

DASH = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(DASH, "quant_data.json")
HTML = os.path.join(DASH, "dashboard_investment.html")
PY = sys.executable
URL = "https://stranger971020.github.io/hermes-dashboard/dashboard_investment.html"

sys.path.insert(0, DASH)
import quant_push as P  # noqa: E402


def _load(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return default


def check(phase: str, error: str = "") -> tuple[list[str], list[str], list[str]]:
    """返回 (critical, warn, info)。"""
    crit: list[str] = []
    warn: list[str] = []
    info: list[str] = []

    if phase == "crash" or error:
        crit.append(f"刷新链异常退出：{error or '未知错误'}")

    d = _load(DATA)
    if not isinstance(d, dict):
        crit.append("quant_data.json 缺失或无法解析")
        return crit, warn, info

    today = date.today().isoformat()
    D = d.get("date")

    gen = str(d.get("generated_at") or "")
    if phase != "morning" and not gen.startswith(today):
        crit.append(f"看板未刷新：generated_at={gen or '—'}（今天 {today}）")

    flows = d.get("flows") or {}
    rows = flows.get("main_flow_series") or []
    last = rows[-1] if rows else {}
    if not rows:
        crit.append("主力净流入：序列为空（东财+回退+缓存全部失败）")
    elif last.get("date") != D:
        crit.append(f"主力净流入：最后一日 {last.get('date')} ≠ 看板数据日 {D}")
    elif flows.get("main_flow_stale"):
        crit.append(f"主力净流入：{D} 为 stale 缓存，不是当日值")
    elif len(rows) < 10:
        warn.append(f"主力净流入：历史仅 {len(rows)} 日，分位/信号参考性不足")
    if flows.get("main_flow_fallback") == "tushare":
        info.append("主力净流入：东财断连，已用 Tushare 同口径聚合")
    if flows.get("main_flow_error") and not flows.get("main_flow_fallback"):
        warn.append("主力净流入：东财源失败且无回退"
                    f"（{str(flows.get('main_flow_error'))[:60]}）")

    etf = d.get("etf") or {}
    if etf.get("netbuy_today_yi") is None:
        crit.append("ETF 净申购：今日值缺失")
    missing = etf.get("netbuy_today_missing") or []
    if "深市" in missing:
        msg = "ETF 净申购：缺深市（深交所当日快照，正常应可用）"
        (crit if phase in ("final", "morning") else warn).append(msg)
    if "沪市" in missing and phase == "morning":
        crit.append("ETF 净申购：09:45 仍缺沪市 T+1 份额（22:17/09:17 两次抓取可能都失败）")

    if not os.path.exists(HTML):
        crit.append("dashboard_investment.html 不存在")
    else:
        try:
            size = os.path.getsize(HTML)
            if size < 30000:
                crit.append(f"dashboard_investment.html 过小（{size} bytes）")
            body = open(HTML, encoding="utf-8").read()
            if "主力净流入" not in body or 'id="sec-national"' not in body:
                crit.append("HTML 缺①段/主力净流入表头（渲染不完整）")
        except Exception as e:  # noqa: BLE001
            warn.append(f"HTML 读取失败: {e}")

    r = subprocess.run([PY, os.path.join(DASH, "verify_quant.py")],
                       cwd=DASH, capture_output=True, text=True)
    if r.returncode:
        tail = (r.stdout or r.stderr or "").strip().splitlines()
        crit.append("verify_quant 未通过" + (f"：{tail[-1][:80]}" if tail else ""))
    return crit, warn, info


def build_message(crit, warn, info, phase) -> str:
    if not (crit or warn or info):
        return ""
    phase_label = {"evening": "18:30 刷新", "backfill": "21:30 补抓",
                   "final": "23:30 终检", "morning": "09:45 复核",
                   "crash": "刷新异常"}.get(phase, phase)
    icon = "🚨" if crit else ("⚠️" if warn else "ℹ️")
    lines = [f"{icon} <b>投资看板自检</b> | {phase_label}"]
    for x in crit:
        lines.append(f"❌ {x}")
    for x in warn:
        lines.append(f"⚠️ {x}")
    for x in info:
        lines.append(f"ℹ️ {x}")
    lines.append(f'<a href="{URL}">查看看板</a>')
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", default="evening",
                    choices=("evening", "backfill", "final", "morning", "crash"))
    ap.add_argument("--error", default="")
    ap.add_argument("--notify", action="store_true")
    ap.add_argument("--force", action="store_true",
                    help="忽略同日去重，强制发送（手动测试用）")
    args = ap.parse_args(argv)

    crit, warn, info = check(args.phase, args.error)
    msg = build_message(crit, warn, info, args.phase)
    print(msg or "✅ 投资看板自检通过")
    if args.notify and msg:
        # 同日同一组问题只发一次：evening/backfill/final 三次检查不应刷屏；
        # 出现新问题（signature 变化）才再发。
        import hashlib
        D = (_load(DATA) or {}).get("date") or date.today().isoformat()
        sig = hashlib.sha1(
            ("|".join(sorted(crit + warn)) or "|".join(info)).encode()
        ).hexdigest()[:12]
        level = "crit" if crit else ("warn" if warn else "info")
        state_path = os.path.expanduser(
            "~/.hermes/state/dashboard_health_notice.json")
        st = _load(state_path, {}) or {}
        if (not args.force and st.get("date") == D
                and st.get("sig") == f"{level}:{sig}"):
            print(f"⏭  今日同组问题已报过（{level}:{sig}），跳过")
        else:
            P.push_notice(msg, key=f"dash-health|{D}|{level}:{sig}")
            try:
                os.makedirs(os.path.dirname(state_path), exist_ok=True)
                with open(state_path, "w", encoding="utf-8") as fh:
                    json.dump({"date": D, "sig": f"{level}:{sig}",
                               "at": datetime.now().strftime("%Y-%m-%d %H:%M")},
                              fh, ensure_ascii=False)
            except Exception:  # noqa: BLE001
                pass
    return 1 if crit else 0


if __name__ == "__main__":
    raise SystemExit(main())
