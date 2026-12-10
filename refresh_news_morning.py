#!/usr/bin/env python3
"""投资看板 · 早间要闻刷新（cron 08:47 / 09:10，工作日）

根因（2026-12-10 TASK 修复）：quant_data.json 的 news_digest 段此前只有
18:30 晚间全量刷新（run_quant_ratio.sh → collect_quant_ratio.py）会写。
早间 08:30 新闻管道（news_daily.sh，实测 ~08:41 完成）产出的当日 digest
在 vault 里一直要等到当天 18:30 才进看板 —— 于是 08:50/09:25 两次自检
每天都误报「要闻 digest 不是今天」（12-03 / 12-07 / 12-08 / 12-09 / 12-10
连续触发，管道本身其实都正常）。

本脚本职责（单一、幂等）：
  · vault/raw/articles/groundapi 有今日 YYYYMMDD_*.md → 写入 quant_data.json
    + 重渲染 dashboard_investment.html + verify_quant 闸门 + git 提交；
  · 无今日文件 → 静默跳过（exit 0），让 dashboard_health 报「真」故障
    （管道没跑/失败才是需要人工的情况）；
  · news_digest.date 已是今天 → 幂等跳过。

不碰其他段（国家队/主力流/信号/V6/两融…），与 refresh_t1_shares.py、
refresh_margin.py 的「单段刷新 + 重渲染」模式一致。
"""
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime

DASH = os.path.dirname(os.path.abspath(__file__))
PY = "/Users/jren/miniforge3/bin/python3"
sys.path.insert(0, DASH)
os.chdir(DASH)
import collect_quant_ratio as C  # noqa: E402


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False)
    os.replace(tmp, path)


def git_publish(now: str):
    """与 refresh_t1_shares.py 相同的提交/推送模式（凭据缺失交给 com.jren.git-push）。"""
    files = ["dashboard_investment.html", "quant_data.json"]
    subprocess.run(["git", "add", *files], cwd=DASH, check=False)
    subprocess.run(["git", "commit", "-q", "-m", f"quant: 早间要闻刷新 {now}"],
                   cwd=DASH, check=False)
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    cred = subprocess.run(
        ["git", "credential", "fill"], input=b"protocol=https\nhost=github.com\n\n",
        cwd=DASH, env=env, capture_output=True)
    if b"password=" in (cred.stdout or b""):
        r = subprocess.run(["git", "push", "-q", "origin", "main"],
                           cwd=DASH, check=False, capture_output=True)
        print(f"[{now}] git: {'pushed' if r.returncode == 0 else 'committed（push 交给 com.jren.git-push）'}")
    else:
        print(f"[{now}] git: committed（本会话取不到凭据，push 交给 com.jren.git-push）")


def main() -> int:
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    today8 = date.today().strftime("%Y%m%d")
    DATA = os.path.join(DASH, "quant_data.json")

    d = load_json(DATA, None)
    if not isinstance(d, dict):
        print(f"[{now}] quant_data.json 缺失/无法解析，跳过（等全量刷新）")
        return 0

    # 1) 今日 digest 文件不存在 → 管道还没跑完或失败：静默跳过，让自检报真故障
    dig = C.VAULT_DIGEST_DIR
    if not os.path.isdir(dig):
        print(f"[{now}] digest 目录缺失（{dig}），跳过")
        return 0
    files_today = [f for f in os.listdir(dig)
                   if f.startswith(today8) and re.match(r"^\d{8}_.+\.md$", f)]
    if not files_today:
        print(f"[{now}] vault 无今日 digest（{today8}_*.md），跳过"
              f"（08:50/09:25 自检会报「管道可能失败」——那是真故障）")
        return 0

    # 2) 幂等：今天已刷新过、且源文件自那之后没再更新 → 不动。
    #    _src_mtime 记录写入时的源文件 mtime；digest --force 重生成（如补 AI 要点）
    #    会抬高 mtime → 下次运行自动重新采集，不会卡在旧内容上。
    max_mt = int(max(os.path.getmtime(os.path.join(dig, f)) for f in files_today))
    nd = d.get("news_digest") or {}
    if (str(nd.get("date")) == today8 and len(nd.get("items") or []) >= 3
            and int(nd.get("_src_mtime", 0) or 0) >= max_mt):
        print(f"[{now}] 要闻已是今日（{len(nd.get('items') or [])}条），源文件未更新，幂等跳过")
        return 0

    # 3) 写入 + 重渲染 + 闸门
    news = C.collect_news_digest()
    if str(news.get("date"))[:8] != today8:
        print(f"[{now}] ⚠️ collect 返回 date={news.get('date')} ≠ {today8}，不写（防脏数据）")
        return 1
    news["_src_mtime"] = max_mt
    d["news_digest"] = news
    d["generated_at"] = now
    save_json(DATA, d)
    print(f"[{now}] ✅ quant_data.json 已更新要闻"
          f"（{len(news.get('items') or [])}条 / {len(news.get('themes_points') or [])}要点）")

    r1 = subprocess.run([PY, os.path.join(DASH, "quant_ratio_render.py"), "quant"], cwd=DASH)
    if r1.returncode:
        print(f"[{now}] ❌ 渲染失败 rc={r1.returncode}")
        return r1.returncode
    r2 = subprocess.run([PY, os.path.join(DASH, "verify_quant.py")], cwd=DASH)
    if r2.returncode:
        print(f"[{now}] ❌ verify_quant 未通过 rc={r2.returncode}（渲染已更新，数据待人工确认）")
        return r2.returncode

    git_publish(now)
    print(f"[{now}] ✅ 早间要闻刷新完成并发布")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
