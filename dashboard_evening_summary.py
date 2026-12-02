#!/usr/bin/env python3
"""dashboard_evening_summary.py — 18:30 投资晚报（一条消息，确定性，不调用 LLM）

2026-12-02: 替代 Hermes agent 的 18:30 看板日更编排 + 17:30 政策 EOD 独立推送。
  · 7 段：①国家队（趋势系统口径）②要闻 ③信号 ④V6 ⑤政策 ⑥情绪 ⑦浮盈保护
  · 信号触发并入同一条消息；run_quant_ratio.sh 以 QUANT_NO_PUSH=1 运行，避免双推。
  · 数据源全部读本地产物（quant_data.json / policy/latest.json / v6_daily_<D>.json）。
  · 失败不阻断：任一源缺失显示「—」，仍发消息 + 看板链接。

用法：
  python3 dashboard_evening_summary.py            # 发送
  python3 dashboard_evening_summary.py --dry-run  # 只打印
"""
from __future__ import annotations

import argparse
import glob
import html
import json
import os
import sys

DASH = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(DASH, "quant_data.json")
POLICY = os.path.join(DASH, "policy", "latest.json")
V6_DIR = os.path.expanduser("~/projects/trend-trading-system/reports/v6_daily")
URL = "https://stranger971020.github.io/hermes-dashboard/dashboard_investment.html"

sys.path.insert(0, DASH)
import quant_push as P  # noqa: E402


def _load(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return default


def _fmt(v, digits=2):
    if isinstance(v, (int, float)):
        return f"{v:.{digits}f}"
    return "—"


def _esc(s):
    return html.escape(str(s or "—"), quote=False)


def build() -> tuple[str, str | None]:
    d = _load(DATA, {})
    D = d.get("date")
    signals = d.get("signals") or {}
    etf = d.get("etf") or {}
    news = d.get("news_digest") or {}
    # V6 在 02:45 生成，18:30 时当日报告尚未产出；用最新一份（并在标题标注其交易日）。
    v6_files = sorted(glob.glob(os.path.join(V6_DIR, "v6_daily_*.json")))
    v6 = _load(v6_files[-1], {}) if v6_files else {}
    v6_date = v6.get("trading_date") or "—"
    policy = _load(POLICY, {})

    team = v6.get("national_team") or {}
    temp = v6.get("temperature") or {}
    pos = v6.get("position") or {}
    risk = v6.get("index_risk") or {}
    guard = v6.get("risk_guard") or {}
    emo = v6.get("emotion") or {}

    lines = [f"📊 <b>投资晚报 {_esc(D)}</b>", ""]

    # ① 国家队：趋势系统为单一 owner；全宽基净申购仅背景
    net = etf.get("netbuy_today_yi")
    complete = bool(etf.get("netbuy_today_complete", True))
    missing = etf.get("netbuy_today_missing") or []
    pct = next((s.get("percentile") for s in signals.get("signals", [])
                if "全宽基" in str(s.get("name", ""))
                or "国家队ETF净申购" in str(s.get("name", ""))), None)
    lines.append(
        f"① <b>国家队</b>：{_esc(team.get('verdict'))}"
        f"（置信度 {_esc(team.get('confidence'))}，asof {_esc(team.get('asof_date'))}）")
    if complete:
        bg = f"　全宽基ETF净申购（背景）：{_fmt(net)} 亿"
        if pct is not None:
            bg += f" · P{pct}"
    else:
        bg = ("　全宽基ETF净申购（背景）：—"
              + (f"（缺{'、'.join(missing)}，待 22:17 刷新）" if missing else "（incomplete）"))
    lines.append(bg)

    # ② 要闻
    items = news.get("items") or []
    heads = "；".join(_esc(x.get("title", ""))[:42] for x in items[:3])
    lines.append(f"② <b>要闻</b>：{heads or '—'}")

    # ③ 信号（已并入，不再单独推）
    trig = signals.get("triggered_count", 0)
    names = [s.get("name") for s in signals.get("signals", []) if s.get("triggered")]
    lines.append(f"③ <b>信号</b>：{trig} 条触发"
                 + (f"（{'、'.join(_esc(x) for x in names)}）" if names else ""))
    inc = [s.get("name") for s in signals.get("signals", []) if s.get("data_incomplete")]
    if inc:
        lines[-1] += f"｜数据缺失: {'、'.join(_esc(x) for x in inc)}"

    # ④ V6
    lines.append(
        f"④ <b>V6</b>（{_esc(v6_date)}）：温度 {_fmt(temp.get('temp'), 1)}/100 {_esc(temp.get('level'))}"
        f" · 仓位 {_esc(pos.get('size'))}"
        f" · 大盘风险 {_esc(risk.get('label'))}")

    # ⑤ 政策（17:30 EOD 已 --no-push，合并到这里）
    lines.append(
        f"⑤ <b>政策</b>：E={_fmt(policy.get('effect_score'), 0)}"
        f" · {_esc(policy.get('band'))}"
        f" · cap {_fmt(policy.get('cap'), 1)}%")

    # ⑥ 情绪
    lines.append(
        f"⑥ <b>情绪</b>：{_fmt(emo.get('emo_score'), 0)}/100 {_esc(emo.get('phase'))}"
        f" · 涨停{_esc(emo.get('limit_up'))}/跌停{_esc(emo.get('limit_down'))}")

    # ⑦ 浮盈保护
    ne = guard.get("new_entry") or {}
    lines.append(
        f"⑦ <b>浮盈保护</b>：{_esc(guard.get('state_label'))}"
        f"（{_esc(guard.get('score'))}/8）"
        f" · 新仓上限 {_esc(ne.get('ceiling_text'))}")

    lines += ["", f'<a href="{URL}">查看完整投资看板</a>']
    return "\n".join(lines), D


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    text, D = build()
    print(text)
    if args.dry_run:
        return 0
    return P.push_notice(text, key=f"evening-summary|{D}")


if __name__ == "__main__":
    raise SystemExit(main())
