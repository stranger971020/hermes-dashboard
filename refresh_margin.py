#!/usr/bin/env python3
"""refresh_margin.py — T+1 早间两融刷新（严格，不降级）

背景（2026-12-03 实测）：
  T 日晚间 20:00 时，上交所/深交所/东财/中证数据都还只有 T-1：
    · 上交所 stock_margin_sse 最新=前一交易日
    · 深交所 stock_margin_detail_szse 当日返回空
    · 东财 RPTA_RZRQ_LSHJ 最新=前一交易日
    · 中证数据 20261202 的 xlsx 实际是 20261203 16:08 才上传
  → 没有可靠的 T 日晚间源；T 日数据最早 T+1 早间（交易所 08:00/09:00 左右，
    Tushare 早间，CSData 下午）。

因此本脚本在 T+1 早间运行：把 T 日（= 看板当前数据日 D）两融抓齐后，
刷新看板 ⑩ 并重渲染。**严格闸门**：
  · 最新完整日必须 == D，且行数 >=4000、rqye 非空；
  · 不满足 → exit 2，绝不拿 D-1 的数据冒充 D，不写 quant_data。
cron：08:05 / 08:35 / 09:05 三次尝试（数据源在不同日期先后到达）。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime

DASH = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(DASH, "quant_data.json")
DB = os.path.expanduser(
    "~/projects/trend-trading-system/data_storage/sw_index_data.db")
PY = sys.executable

sys.path.insert(0, DASH)
import collect_quant_ratio as C  # noqa: E402


def compact_date(d: str) -> str:
    """把 'YYYY-MM-DD' 归一为 margin_cache / margin_market.csv 的 'YYYYMMDD'。

    两套表格式不一致是本文件 2026-12-05 之前永久失败的直接原因；所有跨表
    比较都必须经过这里，别再手写 replace。
    """
    return str(d).replace("-", "")


def _latest_full():
    conn = sqlite3.connect(DB)
    try:
        row = conn.execute(
            "SELECT trade_date, COUNT(*), "
            "SUM(CASE WHEN rqye IS NULL THEN 1 ELSE 0 END) "
            "FROM margin_cache GROUP BY trade_date "
            "HAVING COUNT(*)>=4000 ORDER BY trade_date DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    return row  # (date, rows, null_rqye)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    d = json.load(open(DATA, encoding="utf-8"))
    D = d.get("date")           # 08:xx 时 D = 上一交易日
    if not D:
        print("fail: quant_data 无 date")
        return 2
    # 2026-12-05 修复：quant_data.date 是 'YYYY-MM-DD'，而 margin_cache /
    # margin_market.csv 的 trade_date 是 'YYYYMMDD'。此前直接用 D 去比
    # row[0]、去查 upsert_from_db，恒不相等 → 两融刷新永久失败、看板 asof
    # 卡在旧日期（日志会出现「最新完整日=20261203（期望 2026-12-03）」这种
    # 自相矛盾的行）。比较/查库/落库统一用紧凑格式 Dc，展示与文件名仍用 D。
    Dc = compact_date(D)

    sys.path.insert(0, "/Users/jren/projects/trend-trading-system")
    from analysis.margin_warning import fetch_today_margin

    row = _latest_full()
    if not (row and row[0] == Dc and row[2] == 0):
        try:
            fetch_today_margin(days=10)
        except Exception as e:  # noqa: BLE001
            print(f"fail: 抓取异常 {type(e).__name__}: {str(e)[:120]}")
            return 2
        row = _latest_full()

    if not row:
        print("fail: margin_cache 无完整日")
        return 2
    date, n_rows, null_rq = row
    if date != Dc or null_rq > 100:
        # 严格：T 日未齐 → 保持旧 asof，不写、不重渲染
        print(f"fail: 两融未就绪 最新完整日={date}（期望 {D}，"
              f"{n_rows} 行，rqye 空 {null_rq}）— 不降级、不更新")
        return 2
    print(f"✅ 两融已就绪: {date} {n_rows} 行")

    # 把 T 日市场汇总写入 margin_market.csv（看板/V6 统一用交易所汇总口径）
    try:
        sys.path.insert(0, "/Users/jren/projects/trend-trading-system")
        from analysis.margin_market_store import upsert_day, upsert_from_db
        done = False
        try:
            import tushare as ts
            import config as _cfg
            pro = ts.pro_api(_cfg.TUSHARE_TOKEN)
            md = pro.margin(start_date=D, end_date=D)
            if md is not None and len(md):
                upsert_day(str(md.iloc[0]["trade_date"]),
                           float(md["rzye"].sum()), float(md["rqye"].sum()),
                           float(md["rzmre"].sum()), float(md["rzche"].sum()))
                done = True
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ 市场汇总 bulk 失败，回退逐股聚合: {type(e).__name__}: {str(e)[:60]}")
        if not done:
            conn = sqlite3.connect(DB)
            try:
                upsert_from_db(conn, Dc)
            finally:
                conn.close()
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ margin_market.csv 更新失败: {type(e).__name__}: {str(e)[:80]}")

    margin = C.collect_margin(do_fetch=False)   # 读库/行业汇总，不再依赖网络
    if not margin or margin.get("asof") != D:
        print(f"fail: collect_margin asof={margin.get('asof') if margin else None} != {D}")
        return 2

    d["margin"] = margin
    d["generated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    if args.dry_run:
        print(json.dumps(margin, ensure_ascii=False)[:300])
        return 0
    with open(DATA, "w", encoding="utf-8") as fh:
        json.dump(d, fh, ensure_ascii=False)

    r = subprocess.run([PY, os.path.join(DASH, "quant_ratio_render.py"), "quant"],
                       cwd=DASH)
    if r.returncode:
        return r.returncode
    r = subprocess.run([PY, os.path.join(DASH, "verify_quant.py")], cwd=DASH)
    if r.returncode:
        return r.returncode

    files = ["dashboard_investment.html", f"history/quant_{D}.html",
             f"history/quant_{D}.json", "quant_data.json"]
    subprocess.run(["git", "add", *files], cwd=DASH, check=False)
    subprocess.run(["git", "commit", "-q", "-m",
                    f"margin refresh: T+1 两融刷新 {D}"], cwd=DASH, check=False)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=DASH, check=False)
    print(f"✅ 已刷新看板两融至 {D} 并发布")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
