#!/usr/bin/env python3
"""tests/test_regressions.py — 两条最小回归断言（2026-12-05 体检后补）

背景：两融刷新从 12-03 起连续失败 3 天没人发现，根因只是
`'20261203' != '2026-12-03'`。一行断言就能挡住，所以这里先补两条：
  1. 日期归一：跨表比较必须用 compact_date()；
  2. 看板两融 asof 必须与 quant_data.date 同格式、且不得晚于它。

用法：
    ~/miniforge3/bin/python3 -m unittest discover -s tests -v
    ~/miniforge3/bin/python3 tests/test_regressions.py
"""
from __future__ import annotations

import os
import sqlite3
import sys
import unittest

DASH = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, DASH)

import refresh_margin as RM  # noqa: E402


class TestMarginDateFormat(unittest.TestCase):
    def test_compact_date(self):
        self.assertEqual(RM.compact_date("2026-12-03"), "20261203")
        self.assertEqual(RM.compact_date("20261203"), "20261203")

    def test_db_date_is_compact(self):
        """margin_cache.trade_date 必须是紧凑格式，否则比较必错。"""
        if not os.path.exists(RM.DB):
            self.skipTest("margin_cache 不存在")
        conn = sqlite3.connect(RM.DB)
        try:
            row = conn.execute(
                "SELECT trade_date FROM margin_cache "
                "GROUP BY trade_date HAVING COUNT(*)>=4000 "
                "ORDER BY trade_date DESC LIMIT 1").fetchone()
        finally:
            conn.close()
        if not row:
            self.skipTest("margin_cache 无完整日")
        self.assertRegex(row[0], r"^\d{8}$",
                         "margin_cache 日期格式漂移：跨表比较会重新失效")

    def test_guard_compares_like_with_like(self):
        """_latest_full() 的首列与 compact_date(quant_data.date) 同格式。"""
        if not os.path.exists(RM.DB) or not os.path.exists(RM.DATA):
            self.skipTest("缺少 margin_cache 或 quant_data")
        import json
        with open(RM.DATA, encoding="utf-8") as fh:
            d = json.load(fh)
        D = d.get("date")
        if not D:
            self.skipTest("quant_data 无 date")
        row = RM._latest_full()
        if not row:
            self.skipTest("margin_cache 无完整日")
        self.assertEqual(len(row[0]), len(RM.compact_date(D)),
                         "两侧日期长度不同 → 比较恒 False")


class TestDashboardConsistency(unittest.TestCase):
    def test_margin_asof_format_and_order(self):
        if not os.path.exists(RM.DATA):
            self.skipTest("quant_data 不存在")
        import json
        with open(RM.DATA, encoding="utf-8") as fh:
            d = json.load(fh)
        asof = (d.get("margin") or {}).get("asof")
        if not asof:
            self.skipTest("quant_data 无 margin.asof")
        self.assertRegex(asof, r"^\d{4}-\d{2}-\d{2}$",
                         "看板 asof 应为 YYYY-MM-DD（渲染层依赖这个格式）")
        self.assertLessEqual(asof, d.get("date", "9999-99-99"),
                             "两融 asof 不可能晚于看板数据日")


if __name__ == "__main__":
    unittest.main(verbosity=2)
