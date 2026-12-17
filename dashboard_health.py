#!/usr/bin/env python3
"""dashboard_health.py — 投资看板刷新后的自检与报警（2026-12-03）

背景：18:30 刷新链（collect → render → verify → git push）失败时只写日志；
2026-12-02/03 主力资金源断连，看板静默空了 2 天没人发现。本脚本把
「刷新是否真的产出了当日数据」变成可推送的断言。

判据（不猜未来，只看产物契约；覆盖 ①-⑩ 全部模块）：
  1. quant_data.json 的 generated_at 必须是今天 → 否则刷新没跑/半途失败
  2. ① ETF：今日净申购非空、历史≥15、覆盖≥90%、宽基数量/成交额；深市当日应可用
  3. ① 主力：flows.main_flow_series 最后一日必须 == 看板数据日，且非 stale
  4. ② 要闻：digest.date == 今天、条数/信源数
  5. ③ 信号：3 条、triggered_count 一致、incomplete 不得触发
  6. ④ V6：schema/关键段/新鲜度（morning 判 generated_at==今天）
  7. ⑤ 政策：trade_date == 看板数据日（节假日不误报）、关键字段
  8. ⑥⑦：V6 emotion / risk_guard 存在与 stale_days
  9. ⑧ 量化活跃度：generated_at/asof/market.score/history
 10. ⑨ 量化持仓：季度过期、基金覆盖率<80%
 11. ⑩ 两融：asof/序列/合计/行业汇总
 12. HTML 10 个 section 齐全 + verify_quant.py 无 error
 13. Tushare 回退只作 info（说明东财断连），不判失败

阶段：
  evening  18:30 刷新后：沪市缺失属正常（T+1），不报警
  backfill 21:30 补抓后：主力仍缺 → 报警
  final    23:30 终检：主力/深市/刷新时间/渲染 → 报警（沪市此时可能尚未发布）
  preopen  08:50 开盘前：V6 02:45 / 要闻 08:30 是否产出（这两项过了点就没有自动重试）
  morning  09:25 盘前复核（09:17 T+1 后）：沪市/主力仍缺 → 必须人工在开盘前处理
  crash    刷新脚本异常退出（由 shell trap 调用）

每条问题会标注「预计哪次刷新可自愈」或「需人工」；09:25 仍红的按人工处理。

用法：
  python3 dashboard_health.py --phase evening --notify
  python3 dashboard_health.py --phase final            # 只打印，不推送

2026-12-05 修复：
  · 去重签名误用未定义的 `phase` → NameError。该分支只在 crit/warn 非空时执行，
    所以平时「自检通过」不暴露；一旦真有问题就在 push_notice 之前崩溃，
    18:30 的「看板未刷新」告警因此没有送达（已改 args.phase）。
  · 非交易日（周末/法定节假日）直接跳过自检，避免周末误报
    「看板未刷新/要闻不是今天」；crash 阶段仍照常上报真实异常。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta

DASH = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(DASH, "quant_data.json")
HTML = os.path.join(DASH, "dashboard_investment.html")
V6_DIR = os.path.expanduser(
    "~/projects/trend-trading-system/reports/v6_daily")
POLICY = os.path.join(DASH, "policy", "latest.json")
ACTIVITY = os.path.join(DASH, "cache", "quant_activity.json")
HOLDINGS = os.path.join(DASH, "cache", "quant_holdings.json")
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


def _as_date(s):
    """接受 20261203 / 2026-12-03 / ISO datetime → date。"""
    s = str(s or "").strip()
    if not s:
        return None
    for fmt, n in (("%Y%m%d", 8), ("%Y-%m-%d", 10)):
        try:
            return datetime.strptime(s[:n], fmt).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s).date()
    except Exception:  # noqa: BLE001
        return None


def _age_days(s, today: date | None = None):
    d = _as_date(s)
    return None if d is None else ((today or date.today()) - d).days


CAL_CACHE = os.path.expanduser("~/.hermes/state/trading_calendar.json")


def _calendar_dates() -> list[str]:
    """沪深交易日历（akshare），本地缓存 30 天；失败时返回缓存/空。

    只在「工作日且当日数据未产出」时才真正联网，周末/正常交易日不触发。
    """
    today = date.today()
    cache = _load(CAL_CACHE, {}) or {}
    cached = [str(x) for x in (cache.get("dates") or [])]
    fetched = _as_date(cache.get("fetched"))
    if (cached and fetched and (today - fetched).days <= 30
            and cached[-1] >= today.isoformat()):
        return cached
    try:
        import signal

        import akshare as ak

        def _on_alarm(signum, frame):  # noqa: ARG001
            raise TimeoutError("交易日历请求超时")

        old = signal.signal(signal.SIGALRM, _on_alarm)
        signal.setitimer(signal.ITIMER_REAL, 15)   # 网络卡住不拖死 18:30 管道
        try:
            df = ak.tool_trade_date_hist_sina()
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)
        dates = sorted({str(x) for x in df["trade_date"]})
        os.makedirs(os.path.dirname(CAL_CACHE), exist_ok=True)
        with open(CAL_CACHE, "w", encoding="utf-8") as fh:
            json.dump({"fetched": today.isoformat(), "dates": dates},
                      fh, ensure_ascii=False)
        return dates
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ 交易日历获取失败: {e}")
        return cached


def is_trading_day(day: date, d: dict | None = None) -> bool:
    """周末必非；当日数据已产出必是；否则查日历。

    日历不可用、或尚未覆盖到今天（跨年未更新）时保守返回工作日=True：
    宁可多报一次，也不能把真故障静默跳过。
    """
    if day.weekday() >= 5:
        return False
    if d and str(d.get("date") or "") == day.isoformat():
        return True
    dates = _calendar_dates()
    if dates and dates[-1] >= day.isoformat():
        return day.isoformat() in dates
    return True


def check_margin(d, D, phase, crit, warn):
    """⑩ 两融：asof 不应落后看板数据日太多；序列/合计必须可读。"""
    m = d.get("margin") or {}
    series = m.get("series") or []
    if not series:
        warn.append("⑩ 两融数据不可用（margin_cache 无完整交易日）")
        return
    age = _age_days(m.get("asof"))
    if phase == "morning" and m.get("asof") != D:
        # 严格不降级：T+1 早间刷新后，两融 asof 必须等于看板数据日
        crit.append(f"⑩ 两融未刷新到 {D}：asof={m.get('asof')}"
                    "（禁止用旧值冒充当日，检查 refresh_margin.py 08:05/08:35/09:05）")
    elif phase == "preopen" and m.get("asof") != D:
        warn.append(f"⑩ 两融尚未就绪：asof={m.get('asof')} ≠ {D}"
                    "（08:35/09:05 再试，不会降级）")
    elif age is None or age > 4:
        warn.append(f"⑩ 两融数据偏旧：asof={m.get('asof')}（{age} 天前）")
    if len(series) < 10:
        warn.append(f"⑩ 两融历史过短：{len(series)} 日")
    if not (m.get("latest") or {}).get("total_yi"):
        warn.append("⑩ 两融合计余额为 0/缺失")
    if not m.get("industries"):
        warn.append("⑩ 行业杠杆汇总为空（行业映射或 margin_cache 缺数据）")


def check_heat(d, crit, warn):
    h = d.get("heat") or {}
    if h.get("heat") is None:
        warn.append("⑩ 过热复合分缺失（market_heat.csv 未更新）")
    elif h.get("heat", 0) >= 80:
        warn.append(f"⑩ 过热复合分 {h.get('heat'):.0f}/100 ≥80（过热观察）")


def check_crowding(d, crit, warn):
    c = d.get("crowding") or {}
    if not c.get("status"):
        warn.append("⑩ 资金拥挤度缺失（两融/ETF/主力流数据不全）")
        return
    for k in ("margin5", "etf5_yi"):
        if c.get(k) is None:
            warn.append(f"⑩ 拥挤度缺腿：{k}")


def check_news(d, crit, warn):
    n = d.get("news_digest") or {}
    nd = n.get("date")
    today = date.today()
    if _as_date(nd) != today:
        crit.append(f"要闻 digest 不是今天：{nd or '—'}（08:30 新闻管道可能失败）")
    if len(n.get("items") or []) < 3:
        warn.append(f"要闻条数过少：{len(n.get('items') or [])}")
    if len(n.get("source_files") or []) < 4:
        warn.append(f"要闻信源覆盖不足：{len(n.get('source_files') or [])} 个主题")
    # 2026-12-10：digest v3.0 把 🧠 归纳换成 🎯 重点解读后，collector 只认旧标记 →
    # 要点静默归零好几天没人发现。缺要点 = 解析/管道问题，至少给个警告。
    if _as_date(nd) == today and not n.get("themes_points"):
        warn.append("要闻 AI 要点为 0（digest 🎯/🧠 块缺失或 collector 未解析）")


def check_v6(phase, crit, warn):
    files = sorted(glob.glob(os.path.join(V6_DIR, "v6_daily_*.json")))
    if not files:
        crit.append("V6 摘要不存在（02:45 管道可能未产出）")
        return
    s = _load(files[-1]) or {}
    if s.get("schema") != 1:
        crit.append(f"V6 摘要 schema 异常：{s.get('schema')}")
    td = s.get("trading_date")
    if phase in ("morning", "preopen"):
        # V6 在交易日 02:45 生成「上一交易日」的报告；判据是今天有没有跑管道，
        # 不是 trading_date==今天（那要等次日 02:45）。
        # 2026-12-05: V6 cron 由周一至周五改为「周二至周六」（周五的报告在周六出，
        # 周一不再重复推同一交易日）。周一本来就没有新交易日数据、也不会跑管道，
        # 这里跳过「今天生成」的严格判据，回落到下面的 age 判据，避免每周一误报。
        _v6_runs_today = date.today().weekday() in (1, 2, 3, 4, 5)
        if _v6_runs_today and _as_date(s.get("generated_at")) != date.today():
            crit.append(f"最新 V6 不是今天生成：generated_at={s.get('generated_at')}"
                        f"（02:45 管道可能失败）")
    else:
        age = _age_days(td)
        if age is not None and age > 5:
            crit.append(f"V6 摘要过期：trading_date={td}（{age} 天前）")
        elif age is not None and age > 3:
            warn.append(f"V6 摘要偏旧：{td}（{age} 天前）")
    for k in ("temperature", "position", "index_risk", "national_team"):
        if not s.get(k):
            crit.append(f"V6 缺关键段：{k}")
    if not s.get("emotion"):
        warn.append("V6 缺情绪段（⑥ 将显示不可用）")
    rg = s.get("risk_guard")
    if not isinstance(rg, dict) or not rg:
        warn.append("V6 缺 risk_guard（⑦ 回退 risk_state.json）")
    else:
        if rg.get("stale_days", 0) and int(rg.get("stale_days") or 0) > 1:
            warn.append(f"⑦ 浮盈保护数据滞后 {rg.get('stale_days')} 天")
        if s.get("risk_guard_error"):
            warn.append(f"⑦ risk_guard 报错：{str(s.get('risk_guard_error'))[:60]}")


def check_policy(phase, D, crit, warn):
    p = _load(POLICY)
    if not isinstance(p, dict):
        crit.append("政策摘要 policy/latest.json 缺失")
        return
    for k in ("effect_score", "band", "cap"):
        if p.get(k) is None:
            crit.append(f"政策摘要缺字段：{k}")
    # 与看板数据日对齐：18:30 后 D=今天、政策 EOD 也是今天；盘前时两者都还是昨天。
    # 节假日 D=上一交易日，政策也停在那天 → 不误报。
    if _as_date(p.get("trade_date_iso") or p.get("trade_date")) != _as_date(D):
        crit.append(f"政策 EOD 未对齐看板数据日：trade_date={p.get('trade_date')}"
                    f" ≠ {D}（generated_at={p.get('generated_at')}）")
    cov = str(p.get("coverage") or "")
    if cov and not cov.startswith("7/7"):
        warn.append(f"政策直抓覆盖降级：{cov}")


def check_activity(crit, warn):
    a = _load(ACTIVITY)
    if not isinstance(a, dict):
        crit.append("量化活跃度 cache/quant_activity.json 缺失")
        return
    age = _age_days(a.get("generated_at"))
    if age is None or age > 1:
        crit.append(f"量化活跃度未刷新：generated_at={a.get('generated_at')}")
    asof_age = _age_days(a.get("asof"))
    if asof_age is not None and asof_age > 4:
        warn.append(f"量化活跃度 asof={a.get('asof')}（{asof_age} 天前）")
    m = a.get("market") or {}
    if not isinstance(m.get("score"), (int, float)):
        crit.append("量化活跃度缺 market.score")
    if len(a.get("history") or []) < 20:
        warn.append(f"量化活跃度历史过短：{len(a.get('history') or [])}")


def check_holdings(crit, warn):
    h = _load(HOLDINGS)
    if not isinstance(h, dict):
        warn.append("量化持仓 cache/quant_holdings.json 缺失（季度数据，非每日）")
        return
    cov = h.get("coverage") or {}
    base, ok = cov.get("n_funds_base"), cov.get("n_funds_ok")
    if base and ok is not None and ok / base < 0.8:
        warn.append(f"量化持仓基金覆盖不足：{ok}/{base}（<80%，页面应显示警告）")
    age = _age_days(h.get("quarter_end"))
    if age is not None and age > 200:
        crit.append(f"量化持仓过期：quarter_end={h.get('quarter_end')}（{age} 天前）")
    if not h.get("top_stocks_by_value"):
        warn.append("量化持仓无 top_stocks")


def check_signals(d, crit, warn):
    sig = d.get("signals") or {}
    rows = sig.get("signals") or []
    if len(rows) != 3:
        crit.append(f"③ 信号数量异常：{len(rows)}（期望 3）")
    if int(sig.get("triggered_count") or 0) != sum(
            1 for x in rows if x.get("triggered")):
        crit.append("③ triggered_count 与明细不一致")
    for x in rows:
        if x.get("triggered") and x.get("data_incomplete"):
            crit.append(f"③ 数据不完整却触发：{x.get('name')}")
        if (not x.get("data_incomplete") and x.get("current") is None
                and "北向" not in str(x.get("name"))):
            warn.append(f"③ 信号无当前值：{x.get('name')}")


def check_etf_extra(d, crit, warn):
    e = d.get("etf") or {}
    if len(e.get("netbuy_series") or []) < 15:
        warn.append(f"① ETF 净申购历史过短：{len(e.get('netbuy_series') or [])}")
    if (e.get("netbuy_coverage_pct") or 0) < 90:
        warn.append(f"① ETF 份额覆盖偏低：{e.get('netbuy_coverage_pct')}%")
    if (e.get("broad_count") or 0) < 50:
        warn.append(f"① 宽基 ETF 数量异常：{e.get('broad_count')}")
    if not (e.get("broad_today_yi") or 0):
        warn.append("① 宽基 ETF 今日成交额缺失")


def check_html_sections(crit):
    if not os.path.exists(HTML):
        return
    try:
        body = open(HTML, encoding="utf-8").read()
    except Exception as e:  # noqa: BLE001
        crit.append(f"HTML 读取失败: {e}")
        return
    for sec in ("sec-national", "sec-news", "sec-signals", "sec-v6",
                "sec-policy", "sec-emotion", "sec-risk", "sec-quant",
                "sec-holdings", "sec-margin"):
        if f'id="{sec}"' not in body:
            crit.append(f"HTML 缺 {sec} 段（渲染不完整）")


def check(phase: str, error: str = "") -> tuple[list[str], list[str], list[str]]:
    """返回 (critical, warn, info)。"""
    crit: list[str] = []
    warn: list[str] = []
    info: list[str] = []
    # 08:50 时这些项还有 09:17 T+1 刷新可以救 → 降级为提示；09:25 仍未好才升级。
    sev = warn if phase == "preopen" else crit

    if phase == "crash" or error:
        crit.append(f"刷新链异常退出：{error or '未知错误'}")

    d = _load(DATA)
    if not isinstance(d, dict):
        crit.append("quant_data.json 缺失或无法解析")
        return crit, warn, info

    today = date.today().isoformat()
    D = d.get("date")

    gen = str(d.get("generated_at") or "")
    if phase not in ("morning", "preopen") and not gen.startswith(today):
        crit.append(f"看板未刷新：generated_at={gen or '—'}（今天 {today}）")

    flows = d.get("flows") or {}
    rows = flows.get("main_flow_series") or []
    last = rows[-1] if rows else {}
    if not rows:
        sev.append("主力净流入：序列为空（东财+回退+缓存全部失败）")
    elif last.get("date") != D:
        sev.append(f"主力净流入：最后一日 {last.get('date')} ≠ 看板数据日 {D}")
    elif flows.get("main_flow_stale"):
        sev.append(f"主力净流入：{D} 为 stale 缓存，不是当日值")
    elif len(rows) < 10:
        warn.append(f"主力净流入：历史仅 {len(rows)} 日，分位/信号参考性不足")
    if flows.get("main_flow_fallback") == "tushare":
        info.append("主力净流入：东财断连，已用 Tushare 同口径聚合")
    if flows.get("main_flow_error") and not flows.get("main_flow_fallback"):
        warn.append("主力净流入：东财源失败且无回退"
                    f"（{str(flows.get('main_flow_error'))[:60]}）")

    etf = d.get("etf") or {}
    if etf.get("netbuy_today_yi") is None:
        sev.append("ETF 净申购：今日值缺失")
    missing = etf.get("netbuy_today_missing") or []
    if "深市" in missing:
        msg = "ETF 净申购：缺深市（深交所当日快照，正常应可用）"
        (crit if phase in ("final", "morning") else warn).append(msg)
    if "沪市" in missing and phase == "morning":
        # 只有真正的 09:25 盘前复核才要求沪市（22:17 初抓可能早于官方 23:00 发布）；
        # 其他时间手动跑 morning 不对沪市下结论。
        if 8 <= datetime.now().hour < 12:
            crit.append("ETF 净申购：09:25 仍缺沪市 T+1 份额"
                        "（22:17/09:17 两次抓取可能都失败）")

    if not os.path.exists(HTML):
        sev.append("dashboard_investment.html 不存在")
    else:
        try:
            size = os.path.getsize(HTML)
            if size < 30000:
                sev.append(f"dashboard_investment.html 过小（{size} bytes）")
            body = open(HTML, encoding="utf-8").read()
            if "主力净流入" not in body or 'id="sec-national"' not in body:
                sev.append("HTML 缺①段/主力净流入表头（渲染不完整）")
        except Exception as e:  # noqa: BLE001
            warn.append(f"HTML 读取失败: {e}")

    r = subprocess.run([PY, os.path.join(DASH, "verify_quant.py")],
                       cwd=DASH, capture_output=True, text=True)
    if r.returncode:
        tail = (r.stdout or r.stderr or "").strip().splitlines()
        sev.append("verify_quant 未通过" + (f"：{tail[-1][:80]}" if tail else ""))

    # ── 其余各段（①-⑨ 产出时点不同，逐段看自己的新鲜度契约）──
    check_etf_extra(d, crit, warn)
    check_signals(d, crit, warn)
    check_news(d, crit, warn)
    check_v6(phase, crit, warn)
    check_policy(phase, D, crit, warn)
    check_activity(crit, warn)
    check_holdings(crit, warn)
    check_margin(d, D, phase, crit, warn)
    check_crowding(d, crit, warn)
    check_heat(d, crit, warn)
    check_html_sections(sev)
    return crit, warn, info


def _action_for(text: str, phase: str) -> str:
    """按历史修复路径判断：这次刷新之后，还大概率会被哪次自动刷新修好。

    依据（2026-11/12 实测）：
      · 东财主力流 18:30 断连 → 21:30 补抓常恢复；Tushare 回退兜底。
      · 深市 ETF 份额 22:17 抓取；沪市 T+1 22:17 常未发布，09:17 复核补齐。
      · HTML/verify 失败 → 22:17 T+1 publish 会重渲染（若有份额变化）。
      · V6 当日缺失 → 次日 02:45 管道；过了 02:45 只能人工。
      · 要闻 08:30 管道 → 08:47/09:10 refresh_news_morning.py 自动进看板（2026-12-10 新增）；
        vault 无今日文件 = 管道失败，需人工。政策 17:30、活跃度 18:30、持仓季度 —— 当天没有第二次自动重试。
    """
    if "两融" in text:
        if phase == "morning":
            return "需人工：09:05 前未就绪，开盘前手动跑 refresh_margin.py / 查源"
        if phase == "preopen":
            return "08:35/09:05 会再试；09:25 仍缺则人工"
        return "预计 08:05/08:35/09:05 的 T+1 刷新可自愈；不降级"
    if phase == "morning":
        return "需人工：已过 09:17 复核，必须在开盘前处理"
    if "ETF 净申购：今日值缺失" in text:
        if phase in ("evening", "backfill"):
            return "预计 22:17 T+1 抓取可自愈；09:25 前复查"
        if phase in ("final", "preopen"):
            return "预计 09:17 T+1 复核可自愈；09:25 复查"
        return "需人工：已过 09:17，开盘前补抓"
    if "主力净流入" in text:
        if phase == "evening":
            return "预计 21:30 补抓可自愈（Tushare 回退）；09:25 前复查"
        if "stale" in text:
            # 行存在、只是用了缓存 → 09:17 复核可修订
            return "预计 09:17 复核可修订；09:25 复查"
        # 缺整行：morning_recheck_flows 只比对已有行，不会补缺失行
        return ("需人工：09:17 不会补缺失行，开盘前重跑 "
                "backfill_quant_flow.py / collect_quant_ratio.py")
    if "缺深市" in text:
        if phase in ("evening", "backfill"):
            return "预计 22:17 T+1 抓取可自愈；09:25 前复查"
        if phase in ("final", "preopen"):
            return "预计 09:17 复核可自愈；09:25 复查"
        return "预计 09:17 复核可自愈"
    if "HTML" in text or "渲染" in text or "verify_quant" in text:
        if phase in ("evening", "backfill"):
            return "预计 22:17 重渲染可自愈；09:25 前复查"
        if phase in ("final", "preopen"):
            return "预计 09:17 发布时重渲染；09:25 复查"
    if "V6" in text:
        if phase == "preopen":
            return "需人工：02:45 已过，开盘前重跑 V6 管道"
        return "预计次日 02:45 管道可自愈；08:50 复查"
    if "要闻" in text:
        # 2026-12-10：新增早间要闻刷新（refresh_news_morning.py，cron 08:47/09:10）——
        # vault 有今日文件即自动进看板；无今日文件才是管道真失败。
        if phase == "preopen":
            return ("预计 08:47/09:10 要闻刷新可自愈（vault 有今日文件时）；"
                    "09:25 仍缺 = 管道失败 → 手动跑 news_daily.sh")
        if phase == "morning":
            return ("需人工：查 vault/raw/articles/groundapi 有无今日 YYYYMMDD_*.md ——"
                    "有→重跑 refresh_news_morning.py；无→管道失败，"
                    "先跑 news_daily.sh 再刷新")
        return "预计次日 08:47/09:10 要闻刷新可自愈（vault 有今日文件时）；否则手动跑 news_daily.sh"
    if "政策" in text:
        # 政策 EOD cron = 工作日(Mon-Fri)17:30；按「当前时刻之后最近的工作日」算，
        # 避免写死“明日”（交易日早上其实当天 17:30 就会重评）。2026-12-17。
        now = datetime.now()
        wd_cn = {0: "周一", 1: "周二", 2: "周三", 3: "周四", 4: "周五"}
        label = "下一工作日 17:30"
        for i in range(8):
            day = now.date() + timedelta(days=i)
            if day.weekday() >= 5:          # 周六/日无 EOD
                continue
            cand = datetime.combine(day, datetime.min.time()).replace(hour=17, minute=30)
            if cand <= now:                 # 今天已过 17:30 → 顺延到下一工作日
                continue
            label = (f"今天{wd_cn[day.weekday()]} 17:30" if i == 0
                     else f"{wd_cn[day.weekday()]}（{day.month}/{day.day}）17:30")
            break
        return f"需人工：下次 EOD {label}（手动跑 policy eod）"
    if "量化活跃度" in text:
        return "需人工：下次 18:30 才刷新（手动跑 collect_quant_activity.py）"
    if "量化持仓" in text:
        return "需人工：季度数据（collect_quant_holdings.py --force）"
    if "信号" in text:
        return "需人工：信号契约/代码问题"
    if "刷新" in text:
        return "需人工：重跑 run_quant_ratio.sh 并查日志"
    return "需人工确认"


def build_message(crit, warn, info, phase) -> str:
    if not (crit or warn or info):
        return ""
    phase_label = {"evening": "18:30 刷新", "backfill": "21:30 补抓",
                   "final": "23:30 终检", "preopen": "08:50 开盘前",
                   "morning": "09:25 盘前复核",
                   "crash": "刷新异常"}.get(phase, phase)
    icon = "🚨" if crit else ("⚠️" if warn else "ℹ️")
    lines = [f"{icon} <b>投资看板自检</b> | {phase_label}"]
    auto = sum(1 for x in crit if _action_for(x, phase).startswith("预计"))
    manual = len(crit) - auto
    if crit:
        lines.append(f"可自愈 {auto} 项 · 需人工 {manual} 项")
    for x in crit:
        lines.append(f"❌ {x}")
        lines.append(f"　↳ {_action_for(x, phase)}")
    for x in warn:
        lines.append(f"⚠️ {x}")
        lines.append(f"　↳ {_action_for(x, phase)}")
    for x in info:
        lines.append(f"ℹ️ {x}")
    lines.append(f'<a href="{URL}">查看看板</a>')
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", default="evening",
                    choices=("evening", "backfill", "final", "preopen",
                             "morning", "crash"))
    ap.add_argument("--error", default="")
    ap.add_argument("--notify", action="store_true")
    ap.add_argument("--force", action="store_true",
                    help="忽略同日去重，强制发送（手动测试用）")
    args = ap.parse_args(argv)

    # 非交易日无刷新、无 V6/要闻产出，自检只会误报（2026-12-05 周六 18:30
    # 即因缺此闸门把「看板未刷新」当故障）。crash 阶段仍照常报真实异常。
    if args.phase != "crash" and not is_trading_day(date.today(), _load(DATA, {})):
        print(f"⏸ {date.today().isoformat()} 非交易日，跳过看板自检"
              f"（{args.phase}）")
        return 0

    crit, warn, info = check(args.phase, args.error)
    msg = build_message(crit, warn, info, args.phase)
    print(msg or "✅ 投资看板自检通过")
    if args.notify and msg:
        # 同日同一组问题只发一次：evening/backfill/final 三次检查不应刷屏；
        # 出现新问题（signature 变化）才再发。
        import hashlib
        D = (_load(DATA) or {}).get("date") or date.today().isoformat()
        basis = "|".join(sorted(crit + warn))
        if basis:
            basis += "||" + "|".join(_action_for(x, args.phase)
                                     for x in crit + warn)
        else:
            basis = "|".join(info)
        sig = hashlib.sha1(basis.encode()).hexdigest()[:12]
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
