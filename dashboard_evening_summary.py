#!/usr/bin/env python3
"""dashboard_evening_summary.py — 18:30 投资晚报（收盘复盘）

2026-12-03 改版（用户反馈「晚报和早报没区别」）：
  · 早报 = 计划（仓位/出场/纪律）；晚报 = 今日实际复盘，不再重复 V6 盒子。
  · 5 段：① 今日盘面（指数/盘中监控）② 资金动向（盘中主力资金代理 + ETF 背景）
    ③ 早间计划 vs 今日实际 ④ 今日政策/要闻 ⑤ 明日关注。
  · V6 只保留一行「早间计划参考」；今日 V6 要等次日 02:45 才生成。
  · 盘中主力资金代理读 national_team_intraday 的 state/snapshots（价量代理；
    东财分钟主力流当前源断连时明确标注）。

2026-12-05 修复（周六重复推送）：
  · 现象：cron 每日 18:30 触发，run_quant_ratio 已识别「非交易日，跳过」，
    但本脚本仍用 quant_data.json 的旧数据日（周五）再推一遍收盘复盘。
  · 闸门：quant_data.json 的 date ≠ 今天（非交易日或未日更）→ 打印后 exit 0，
    不发送；--dry-run 不受限（仅供人工检查）。
  · cron 同步改为工作日 `30 18 * * 1-5`。

用法：
  python3 dashboard_evening_summary.py            # 发送
  python3 dashboard_evening_summary.py --dry-run  # 只打印（不看交易日闸门）
"""
from __future__ import annotations

import argparse
import glob
import html
import json
import os
import re
import sys
import urllib.request
from datetime import date

DASH = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(DASH, "quant_data.json")
POLICY = os.path.join(DASH, "policy", "latest.json")
V6_DIR = os.path.expanduser("~/projects/trend-trading-system/reports/v6_daily")
BOT_LOG_DIR = os.path.expanduser("~/projects/trend-trading-system/logs")
INTRADAY_STATE = os.path.expanduser("~/.hermes/state/national_team_intraday.json")
INTRADAY_SNAP = os.path.expanduser(
    "~/projects/trend-trading-system/logs/national_team_intraday.jsonl")
URL = "https://stranger971020.github.io/hermes-dashboard/dashboard_investment.html"

sys.path.insert(0, DASH)
import quant_push as P  # noqa: E402

MAIN_LABEL = {
    "SUSPECTED_SUPPORT": "流入/托市",
    "SUSPECTED_PRESSURE": "流出/打压",
    "ABNORMAL": "方向不明",
    "NORMAL": "中性",
    "DATA_INSUFFICIENT": "数据不足",
}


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


def _pct(v):
    return f"{v:+.2f}%" if isinstance(v, (int, float)) else "—"


def _esc(s):
    return html.escape(str(s if s is not None else "—"), quote=False)


def fetch_indices():
    """腾讯指数收盘：[(名称, 价格, 涨跌幅%, 成交额亿)]。"""
    codes = {"sh000001": "上证", "sz399001": "深证", "sz399006": "创业板",
             "sh000300": "沪深300"}
    try:
        url = "https://qt.gtimg.cn/q=" + ",".join(codes)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=8).read().decode("gbk", "replace")
    except Exception:  # noqa: BLE001
        return []
    out = []
    for line in raw.split(";"):
        if '"' not in line:
            continue
        key = line.split("=")[0].split("_")[-1]
        vals = line.split('"')[1].split("~")
        if len(vals) < 40:
            continue
        try:
            price = float(vals[3])
            chg = float(vals[32])
            amount_yi = float(vals[37]) / 1e4 if vals[37] else 0.0
        except (TypeError, ValueError):
            continue
        out.append((codes.get(key, vals[1]), price, chg, amount_yi))
    return out


def bot_status(D: str) -> str:
    """盘中 bot 当日是否有预案触发（读最后一条 poll 的 fired=[...]）。"""
    p = os.path.join(BOT_LOG_DIR, f"intraday_monitor_{D}.log")
    try:
        with open(p, encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()[-40:]
    except Exception:  # noqa: BLE001
        return "无日志"
    fired = None
    for line in reversed(lines):
        m = re.search(r"fired=\[([^\]]*)\]", line)
        if m:
            fired = m.group(1).strip()
            break
    if fired is None:
        return "无触发记录"
    return "无预案触发" if fired in ("", "-") else f"触发: {fired}"


def intraday_proxy(D: str):
    """今日盘中主力资金代理：state 收盘指标 + snapshots 全天最高广度。"""
    st = _load(INTRADAY_STATE, {})
    if st.get("date") != D:
        return None
    m = st.get("last_metrics") or {}
    max_breadth, max_ratio, n = 0, 0.0, 0
    try:
        with open(INTRADAY_SNAP, encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if rec.get("date") != D:
                    continue
                n += 1
                mm = rec.get("metrics") or {}
                max_breadth = max(max_breadth, int(mm.get("breadth") or 0))
                max_ratio = max(max_ratio, float(mm.get("median_ratio") or 0))
    except Exception:  # noqa: BLE001
        pass
    return {"state": st, "metrics": m, "max_breadth": max_breadth,
            "max_ratio": max_ratio, "n": n}


def build() -> tuple[str, str | None]:
    d = _load(DATA, {})
    D = d.get("date") or ""
    Dnum = str(D).replace("-", "")
    signals = d.get("signals") or {}
    etf = d.get("etf") or {}
    news = d.get("news_digest") or {}
    policy = _load(POLICY, {})

    # V6 是「早间计划参考」（次日 02:45 才生成当日 V6）
    v6_files = sorted(glob.glob(os.path.join(V6_DIR, "v6_daily_*.json")))
    v6 = _load(v6_files[-1], {}) if v6_files else {}
    v6_date = v6.get("trading_date") or "—"
    temp = v6.get("temperature") or {}
    pos = v6.get("position") or {}
    risk = v6.get("index_risk") or {}
    team = v6.get("national_team") or {}

    idx = fetch_indices()
    bot = bot_status(Dnum)
    proxy = intraday_proxy(Dnum)

    lines = [f"📊 <b>投资晚报 {_esc(D)}（收盘复盘）</b>", ""]

    # ① 今日盘面（今日实际）
    lines.append("① <b>今日盘面</b>")
    if idx:
        parts = [f"{n} {price:.2f} {_pct(chg)}" for n, price, chg, _ in idx]
        lines.append("　" + "｜".join(parts))
        amt = next((a for _, _, _, a in idx if a), 0)
        if amt:
            lines.append(f"　成交（上证）{amt:.0f}亿")
    else:
        lines.append("　指数行情不可用")
    lines.append(f"　盘中监控：{_esc(bot)}")

    # ② 资金动向（今日盘中代理，非早报重复）
    lines.append("")
    lines.append("② <b>资金动向（盘中代理）</b>")
    if proxy:
        st = proxy["state"]
        m = proxy["metrics"]
        label = MAIN_LABEL.get(st.get("confirmed", "NORMAL"),
                               st.get("confirmed", "NORMAL"))
        lines.append(
            f"　主力资金代理：<b>{_esc(label)}</b>"
            f"（全天最高广度 {proxy['max_breadth']}/8 · 最高中位倍数 {proxy['max_ratio']:.1f}x）")
        lines.append(
            f"　收盘：价格/VWAP {_pct(m.get('median_pvw'))}"
            f" · 溢价 {_pct(m.get('median_premium'))}"
            f" · 涨跌 {_pct(m.get('median_chg'))}"
            f" · 采样 {proxy['n']} 次")
        lines.append("　⚠️ 价量代理，不是订单流/份额净申赎")
    else:
        lines.append("　主力资金代理：今日无盘中数据")
    net = etf.get("netbuy_today_yi")
    complete = bool(etf.get("netbuy_today_complete", True))
    missing = etf.get("netbuy_today_missing") or []
    if complete:
        lines.append(f"　全宽基ETF净申购（背景）：{_fmt(net)} 亿")
    else:
        lines.append("　全宽基ETF净申购（背景）：—"
                     + (f"（缺{'、'.join(missing)}，待 22:17 刷新）" if missing else ""))
    # 全市场主力净流入：东财优先，断连时用 Tushare 同口径聚合（大单+超大单）
    flows = d.get("flows") or {}
    mfs = flows.get("main_flow_series") or []
    last_mf = mfs[-1] if mfs else {}
    mf_today = (last_mf.get("net_yi") if last_mf.get("date") == D
                and not flows.get("main_flow_stale") else None)
    if mf_today is not None:
        src = "Tushare 聚合" if flows.get("main_flow_fallback") else "东财"
        lines.append(f"　全市场主力净流入：{mf_today:+.2f}亿（{src}）")
    sp = d.get("strategy_split") or {}
    if sp:
        t = sp.get("trend") or {}; r = sp.get("reversal") or {}
        lines.append(f"　趋势轨：{t.get('action', '—')}（{t.get('state', '—')} · 暴露 {t.get('exposure', 0):.0%}）")
        lines.append(f"　反转轨：{r.get('action', '—')}（{r.get('regime', '—')} · {r.get('position_hint', '—')}）")
    ht = d.get("heat") or {}
    if ht.get("heat") is not None:
        lines.append(f"　过热复合分：{ht.get('heat', 0):.0f}/100（{ht.get('label', '—')}；仅预警）")
    cw = d.get("crowding") or {}
    if cw.get("status"):
        lines.append(
            f"　资金同向流入（观察）：{cw.get('status')}（两融5 {cw.get('margin5', 0):+.2f}% · "
            f"ETF5 {cw.get('etf5_yi', 0):+.0f}亿 · 主力5 {(cw.get('main5_yi') or 0):+.0f}亿）")
    mg = d.get("margin") or {}
    ml = mg.get("latest") or {}
    if ml.get("total_yi"):
        _mc = mg.get("chg_5d_pct")
        lines.append(
            f"　两融余额：{ml['total_yi']:.0f}亿"
            f"（融资{ml.get('rzye_yi', 0):.0f}+融券{ml.get('rqye_yi', 0):.0f}）"
            f" · 5日{_mc:+.2f}% · {mg.get('level_state', '—')} · asof {mg.get('asof', '—')}"
            if isinstance(_mc, (int, float))
            else f"　两融余额：{ml['total_yi']:.0f}亿 · asof {mg.get('asof', '—')}")
    inc = [s.get("name") for s in signals.get("signals", [])
           if s.get("data_incomplete") and "主力" in str(s.get("name", ""))]
    if inc:
        lines.append(f"　东财主力流：数据缺失（{('、'.join(_esc(x) for x in inc))}）")

    # ③ 早间计划 vs 今日实际（只保留一行计划参考）
    lines.append("")
    lines.append("③ <b>早间计划 vs 今日实际</b>")
    lines.append(
        f"　早间 V6 {_esc(v6_date)}：温度 {_fmt(temp.get('temp'), 1)}/100 {_esc(temp.get('level'))}"
        f" · 仓位 {_esc(pos.get('size'))}"
        f" · 大盘风险 {_esc(risk.get('label'))}"
        f" · 国家队 {_esc(team.get('verdict'))}(asof {_esc(team.get('asof_date'))})")
    actual = []
    if idx:
        sh = next((x for x in idx if x[0] == "上证"), None)
        if sh:
            actual.append(f"上证 {_pct(sh[2])}")
    if proxy:
        actual.append("盘中代理 "
                      + MAIN_LABEL.get(proxy["state"].get("confirmed", "NORMAL"), "—"))
    actual.append(f"监控 {bot}")
    lines.append("　今日实际：" + " · ".join(_esc(x) for x in actual))
    trig = signals.get("triggered_count", 0)
    names = [s.get("name") for s in signals.get("signals", []) if s.get("triggered")]
    lines.append(f"　信号：{trig} 条触发" + (f"（{'、'.join(_esc(x) for x in names)}）" if names else ""))

    # ④ 今日政策/要闻
    lines.append("")
    lines.append("④ <b>今日政策/要闻</b>")
    lines.append(
        f"　政策：E={_fmt(policy.get('effect_score'), 0)}"
        f" · {_esc(policy.get('band'))} · cap {_fmt(policy.get('cap'), 1)}%")
    items = news.get("items") or []
    lines.append("　要闻：" + ("；".join(_esc(x.get("title", ""))[:42]
                                        for x in items[:3]) or "—"))

    # ⑤ 明日关注
    lines.append("")
    lines.append("⑤ <b>明日关注</b>")
    lines.append(f"　V6 {_esc(D)} 报告将于次日 02:45 生成；关注资金方向与仓位档变化。")
    lines.append("")
    lines.append(f'<a href="{URL}">查看完整投资看板</a>')
    return "\n".join(lines), D


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    # 交易日闸门：非交易日（周末/法定节假日）或日更未产出时，数据日仍是上一
    # 交易日；此时推送只会把旧复盘重发一遍。--dry-run 保留人工检查能力。
    if not args.dry_run:
        D0 = str((_load(DATA, {}) or {}).get("date") or "")
        today = date.today().isoformat()
        if D0 != today:
            print(f"⏸ 数据日 {D0 or '—'} ≠ 今天 {today}"
                  "（非交易日或未日更），跳过晚报")
            return 0
    text, D = build()
    print(text)
    if args.dry_run:
        return 0
    return P.push_notice(text, key=f"evening-summary|{D}")


if __name__ == "__main__":
    raise SystemExit(main())
