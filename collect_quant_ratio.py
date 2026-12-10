#!/usr/bin/env python3
"""quant-ratio 投资看板数据收集 v5（2026-11-09 模块①下线 + 国家队口径重写）

v5 变更:
1. **下线量化集中度模块** —— 实证：换手率对未来 20 日收益/波动/回撤的相关系数
   为 -0.06~-0.01，对"适合高抛低吸"零预测力。留着会误导决策。
2. **国家队资金改用真代理** —— 旧版把"宽基ETF成交额"当国家队入市；实测同日
   成交 147.7亿 vs 份额净申购 0.42亿，差 350 倍。改为「ETF 份额日变化 × 价格 = 净申购」，
   这才是汇金/证金申购 ETF 的直接体现（沪市覆盖全市场宽基份额 85%）。
3. 成交额降为背景数字（明确标注含二级换手），不再作为信号、不再回算历史序列
   （旧版用"今日成交额 Top40"固定成分回算 21 天，成分随日漂移，跨日不可比）。
4. 信号：ETF 改用净申购分位；主力仍 |z|≥1；北向停止披露不占位。

v5.1 (2026-11-23) 主力资金源修复:
- 东财 `push2his.../fflow/daykline/get` 对本网络稳定空响应（akshare 1.18/1.20 仍只用它），
  2026-11-23 起主力序列整段为空、页面显示「数据缺失」。
- 改为自抓 + 双路径降级 daykline → kline（同 host 同口径，实测 11-19/11-20 数值完全一致），
  Session(trust_env=False) 直连；两路都失败时写 flows.main_flow_error 留痕。
- 采集顺序改为 flow 先、ETF 后：ETF 的 akshare 分页 + 逐页重试最多几十次请求，
  先跑会把东财 IP 打进风控，轮到 flow 时必空。
- 告警: verify_quant 对「序列为空且无 main_flow_error」判 error（静默丢数），有 error 仍只 warn。

v5.2 (2026-11-24) 真根因: IPv6 路径不可用
- 2026-11-24 18:31 日更再次全空，错误与两条路径都一致（RemoteDisconnected）。
  实测: `push2his` 的 AAAA 记录（2409:8c1e:… / 2408:870c:…）TLS 可握手但请求
  必被空响应；`curl -4` 3/3 成功、`curl -6` 0/3。getaddrinfo 把 IPv6 排在前，
  requests/urllib3 默认先走 IPv6 → Python 侧无论 daykline 还是 kline 都必失败；
  昨天的双路径降级因此从未真正生效（成功那次是手工 curl 的 IPv4）。
- 修复: 进程级 `urllib3.util.connection.allowed_gai_family = AF_INET`，
  并取消同路径的第二次重试（该端点对短时多请求敏感）。修复后首次补抓即成功。
- 兜底: `backfill_quant_flow.py` 晚间 21/22/23 点各补一次（已有数据则零成本退出），
  避免单次 18:30 撞上瞬时风控就整天无数据。

v5.3 (2026-12-03) 双栈重试 + 历史兜底:
- 12-01 起 IPv4 路径（101.42.128.173）反而空响应，v5.2 的全局 AF_INET 把唯一
  可用的 IPv6 也排除了 → 12-02/12-03 18:30 与 21:30 全部失败。
- 改为按请求依次尝试 系统默认（IPv6 优先）→ AF_INET，不再全局钉死单族。
- 失败时复用 10 天内缓存**仅作历史展示**，标 main_flow_stale；今日值与信号仍判缺失。
  原逻辑只在缓存末日==今天时复用，一次失败就让 21 行历史整列消失。
- 新增 Tushare `moneyflow` 回退：大单+超大单净额聚合，与东财实测差 <2%（11-20~12-01），
  东财整 host 空响应时仍能给出今日与 21 日历史；标注 main_flow_fallback='tushare'。

数据源（全部 akshare 免费接口）:
- 宽基ETF份额   fund_etf_scale_sse（沪市，按日）
- ETF行情/价格  fund_etf_spot_em
- 主力资金      stock_market_fund_flow
- 北向          stock_hsgt_fund_flow_summary_em（已停止披露）
- 交易日历      tool_trade_date_hist_sina
"""

import sys

sys.path.insert(0, "/Users/jren/hermes-agent/.hermes/bin")  # noqa: F401 (env compat)

import json
import os
import random
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import akshare as ak

# ── DNS/地址族：按请求双栈尝试（2026-12-03 修正）──
# 2026-11-24 曾全局强制 IPv4：当时 push2his 的 AAAA 路径 TLS 可握手但空响应。
# 2026-12-01 起反过来：IPv4 101.42.128.173 空响应，IPv6 偶发可用；固定单族
# 必然在某个时段全挂（12-02/12-03 主力列全空的直接原因）。改为每个请求依次
# 尝试 系统默认（通常 IPv6 优先）→ IPv4，单族失败不再拖死全部。
try:
    from urllib3.util import connection as _u3conn
    _U3_DEFAULT_GAI = _u3conn.allowed_gai_family
except Exception:  # noqa: BLE001
    _u3conn = None
    _U3_DEFAULT_GAI = None


def _set_gai_family(fam):
    if _u3conn is None:
        return
    _u3conn.allowed_gai_family = (
        _U3_DEFAULT_GAI if fam is None else (lambda: fam))

DASHBOARD_PATH = "/Users/jren/projects/hermes-dashboard"
HISTORY_DIR = os.path.join(DASHBOARD_PATH, "history")
DATA_FILE = os.path.join(DASHBOARD_PATH, "quant_data.json")
VAULT_DIGEST_DIR = os.path.expanduser("~/Documents/Obsidian Vault/raw/articles/groundapi")

BROAD_ETF_KEYWORDS = ["沪深300", "上证50", "中证500"]
AI_ETF_KEYWORDS = ['人工智能', 'AI', '算力', '大数据', '云计算', '软件', '芯片', '半导体', '通信', '5G']
HIST_TRADING_DAYS = 21
MAX_WORKERS = 6
NEWS_PRIORITY = ['Finance', 'Market', 'Policy', 'AI', 'International', 'Business', 'DeepTech']
FLOW_CACHE = os.path.join(DASHBOARD_PATH, 'cache', 'market_flow.json')

# 东财连接级风控熔断：任一次 RemoteDisconnected 后，本进程内后续东财请求直接跳过降级。
# 背景（2026-11-23）：flow 失败后 ETF 仍逐页重试 ~40 次，把 IP 打进风控，形成「一次失败→
# 风暴→下一轮全失败」的自激循环；同一轮里东财既然已断，再打只会加重封禁。
# 2026-11-25：熔断状态持久化到文件 → 跨进程生效（盘中监控每个整点是独立 cron 进程，
# 原内存版熔断对下一轮完全无效，导致每 30min 反复撞风控）。
_EM_DOWN_UNTIL = [0.0]
_EM_DOWN_FILE = os.path.expanduser("~/.hermes/state/em_fengkong.json")


def _em_mark_down(seconds=180):
    until = time.time() + seconds
    _EM_DOWN_UNTIL[0] = until
    try:
        os.makedirs(os.path.dirname(_EM_DOWN_FILE), exist_ok=True)
        with open(_EM_DOWN_FILE, "w", encoding="utf-8") as fh:
            json.dump({"until": until,
                       "marked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                       "seconds": seconds}, fh)
    except Exception:  # noqa: BLE001 — 落盘失败不阻断主流程，退回进程内熔断
        pass


def _em_down():
    if time.time() < _EM_DOWN_UNTIL[0]:
        return True
    try:  # 跨进程：其他进程（如盘中监控）可能刚触发熔断
        with open(_EM_DOWN_FILE, encoding="utf-8") as fh:
            until = float(json.load(fh).get("until", 0))
        if time.time() < until:
            _EM_DOWN_UNTIL[0] = until
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _safe_float(x, default=None):
    try:
        v = float(x)
        return v if v == v else default      # NaN → default
    except (TypeError, ValueError):
        return default


def _retry(fn, *args, attempts=3, **kwargs):
    """指数退避重试（0.8s → 1.6s → 3.2s…＋抖动，上限 8s）。

    2026-11-23 事故：东财 push2his 对密集重放直接 RemoteDisconnected；原来的等距短重试
    （0.8s/1.6s）叠加上层多轮重跑 → 3 轮 × 10 次，反而把限流踩满，主力序列全空。
    改成指数退避 + 抖动，并让调用方按数据重要性选 attempts（主力用 2，别再叠风暴）。
    """
    last = None
    for i in range(attempts):
        try:
            return fn(*args, **kwargs)
        except Exception as e:  # noqa: BLE001
            last = e
            if i == attempts - 1:
                break
            time.sleep(min(8.0, 0.8 * (2 ** i)) + random.uniform(0, 0.4))
    raise last


def _fetch_etf_spot_resilient(page_retries=10):
    """分页容错的 ETF 实时行情抓取（collect_etf 的降级路径）。

    akshare.fund_etf_spot_em 内部用 fetch_paginated_data 逐页拉取，任一页命中
    东财边缘坏节点 / 触发按 IP 软限流（"Remote end closed connection without
    response"）就会整段 abort。这里改为：
      * 大分页（pz=500，1667 只 ETF ≈ 4 页）——减少往返次数 = 降低命中坏窗口概率；
      * 每页独立重试且退避拉开（指数 + 抖动，单页最坏 ~1min），只重拉失败那页；
      * Session(trust_env=False) 强制直连 —— 避免继承已挂的本地代理 env。
    page_retries 仍失败的页才抛错（如实失败，不静默吞掉，见 R9）。

    返回列：代码/名称/最新价/成交额/最新份额 —— collect_etf 仅用这 5 列。
    """
    import math
    import random

    import pandas as pd
    import requests

    url = "https://88.push2.eastmoney.com/api/qt/clist/get"
    # 多个边缘子域轮流用——不同 subdomain 常对应独立边缘池/限流计数，
    # 单页重试时轮换 host 提高命中健康节点的概率。
    urls = [
        "https://88.push2.eastmoney.com/api/qt/clist/get",
        "https://push2.eastmoney.com/api/qt/clist/get",
        "https://90.push2.eastmoney.com/api/qt/clist/get",
    ]
    base_params = {
        "pn": 1, "pz": 500, "po": 1, "np": 1,
        "ut": "bd1d9ddb04089700cf9c27f6f7426281",
        "fltt": 2, "invt": 2, "wbp2u": "|0|0|0|web",
        "fid": "f3",
        "fs": "b:MK0021,b:MK0022,b:MK0023,b:MK0024,b:MK0827",
        "fields": "f2,f6,f12,f14,f38",
    }
    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}

    sess = requests.Session()
    sess.trust_env = False          # 强制直连，不读 HTTP(S)_PROXY env（本地代理可能已挂）

    def get_page(pn):
        params = dict(base_params, pn=pn)
        last = None
        for attempt in range(page_retries):
            try:
                r = sess.get(urls[attempt % len(urls)], params=params, timeout=20, headers=headers)
                r.raise_for_status()
                data = (r.json().get("data") or {})
                diff = data.get("diff")
                if not isinstance(diff, list):
                    raise ValueError(f"page {pn}: 响应缺 data.diff")
                return diff, data.get("total")
            except Exception as e:  # noqa: BLE001
                last = e
                backoff = min(2 ** attempt * 1.0, 15.0) + random.uniform(0, 1.5)
                time.sleep(backoff)
        raise RuntimeError(f"page {pn} 重试 {page_retries} 次仍失败: {last}")

    diff1, total = get_page(1)
    rows = list(diff1)
    per_page = len(diff1) or base_params["pz"]
    total_pages = math.ceil(total / per_page) if (total and isinstance(total, int)) else 1
    for pn in range(2, total_pages + 1):
        time.sleep(random.uniform(2.0, 3.5))
        diff, _ = get_page(pn)
        rows.extend(diff)

    df = pd.DataFrame(rows).rename(columns={
        "f12": "代码", "f14": "名称", "f2": "最新价",
        "f6": "成交额", "f38": "最新份额"})
    return df


# ---------------- 交易日历 ----------------
def get_trading_dates(today_iso):
    """返回 (<=今日的最近21个交易日, 今日是否交易日)。非交易日不得采集。"""
    try:
        df = _retry(ak.tool_trade_date_hist_sina)
        cal = sorted({str(x) for x in df['trade_date']})
        dates = [d for d in cal if d <= today_iso][-HIST_TRADING_DAYS:]
        if dates:
            return dates, (today_iso in cal)
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ 交易日历获取失败: {e}")
    return [], False


# ---------------- 国家队资金：ETF 份额净申购 ----------------
SZ_CACHE = os.path.join(DASHBOARD_PATH, "cache", "etf_shares_szse.json")


def _load_sz_cache():
    try:
        with open(SZ_CACHE) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def _save_sz_cache(cache):
    os.makedirs(os.path.dirname(SZ_CACHE), exist_ok=True)
    for d in sorted(cache)[:-60]:        # 只留最近 60 个快照日
        cache.pop(d, None)
    with open(SZ_CACHE, 'w') as f:
        json.dump(cache, f, ensure_ascii=False)


def collect_etf(trading_dates, today_iso):
    out = {'broad_count': None, 'broad_today_yi': None,
           'netbuy_series': [], 'netbuy_today_yi': None,
           'netbuy_coverage_pct': None, 'netbuy_basis': '',
           'sz_tracked_days': 0, 'sz_tracked_since': None,
           'ai_union_count': None, 'ai_union_amt_yi': None}

    # ETF 实时行情：优先走 akshare（正常日快路径）；东财边缘节点偶发断连导致
    # 其内部整段分页 abort 时，降级到「每页独立重试」的容错抓取。
    spot = None
    used_sina = False
    if _em_down():
        # 主力资金已判定东财熔断 → 不再逐页重试（~40 次请求会让 IP 封得更久），直接降级新浪
        print("   ⚠️ 东财本轮已熔断，ETF 行情直接降级新浪源")
    else:
        try:
            spot = _retry(ak.fund_etf_spot_em, attempts=2)
        except Exception as e:  # noqa: BLE001
            print(f"   ⚠️ fund_etf_spot_em 分页失败，启用逐页容错重试: {e}")
            try:
                spot = _fetch_etf_spot_resilient()
            except Exception as e2:  # noqa: BLE001
                _em_mark_down()
                print(f"   ⚠️ 东财两条路径均失败({type(e2).__name__})，降级新浪源(无份额列): {e2}")
    if spot is None:
        import pandas as _pd
        s = _retry(ak.fund_etf_category_sina, symbol="ETF基金", attempts=3)
        # 新浪代码带 sh/sz 前缀 → 去掉，与 SSE/SZSE 的 6 位裸码对齐
        code = s['代码'].astype(str).str.replace(r'^(sh|sz)', '', regex=True)
        spot = _pd.DataFrame({
            '代码': code, '名称': s['名称'], '最新价': s['最新价'],
            '成交额': s['成交额'], '最新份额': float('nan'),
        })
        used_sina = True
    spot['代码'] = spot['代码'].astype(str)
    names = dict(zip(spot['代码'], spot['名称'].astype(str)))
    price = dict(zip(spot['代码'], spot['最新价'].apply(_safe_float)))
    shares_today = dict(zip(spot['代码'], spot['最新份额'].apply(_safe_float)))
    amt_today = dict(zip(spot['代码'], spot['成交额'].apply(_safe_float)))

    broad = [c for c, n in names.items() if any(k in n for k in BROAD_ETF_KEYWORDS)]
    sh_broad = [c for c in broad if c.startswith('5')]
    sz_broad = [c for c in broad if not c.startswith('5')]
    # 落盘成分清单：次日「沪市补抓」按同一批代码复算，避免两套口径
    out['sh_broad_codes'] = sorted(sh_broad)
    out['sz_broad_codes'] = sorted(sz_broad)
    out['broad_count'] = len(broad)
    out['broad_today_yi'] = round(sum(amt_today.get(c) or 0 for c in broad) / 1e8, 2)

    # 沪市：交易所按日份额（可回溯）
    def fetch_sh(d):
        try:
            df = _retry(ak.fund_etf_scale_sse, date=d.replace('-', ''))
            df.columns = ['序号', '代码', '简称', '类型', '统计日', '份额']
            return d, {str(c): _safe_float(v) for c, v in zip(df['代码'], df['份额'])}
        except Exception as e:  # noqa: BLE001
            print(f"   ⚠️ 沪市份额 {d} 获取失败: {e}")
            return d, None

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        shares_by_date = {d: s for d, s in ex.map(fetch_sh, trading_dates) if s}

    # 深市：交易所快照 + 本地逐日缓存（从首次运行那天起累积，无法回溯）
    sz_cache = _load_sz_cache()
    try:
        szdf = _retry(ak.fund_etf_scale_szse)
        szdf['基金代码'] = szdf['基金代码'].astype(str)
        szset = set(sz_broad)
        snap = {c: _safe_float(v) for c, v in zip(szdf['基金代码'], szdf['基金份额'])
                if c in szset and _safe_float(v) is not None}
        if snap:
            sz_cache[today_iso] = snap
            _save_sz_cache(sz_cache)
        sh_snap = shares_by_date.get(today_iso) or {}
        out['sz_tracked_days'] = len(sz_cache)
        out['sz_tracked_since'] = min(sz_cache) if sz_cache else None
    except Exception as e:  # noqa: BLE001
        print(f"   ⚠️ 深市份额快照失败: {e}")
        sh_snap = shares_by_date.get(today_iso) or {}

    sz_dates = sorted(sz_cache)

    def sz_delta(d):
        """深市当日净申购（亿元）—— 需要缓存里有 d 与之前最近的快照"""
        if d not in sz_cache:
            return None
        prevs = [x for x in sz_dates if x < d]
        if not prevs:
            return None
        cur, prev = sz_cache[d], sz_cache[prevs[-1]]
        amt = 0.0
        for c, s1 in cur.items():
            s0, px = prev.get(c), price.get(c)
            if s0 is None or not px:
                continue
            amt += (s1 - s0) * px
        return round(amt / 1e8, 2)

    netbuy = []
    for i, d in enumerate(trading_dates):
        cur = shares_by_date.get(d)
        prev = shares_by_date.get(trading_dates[i - 1]) if i > 0 else None
        sh_amt = None
        if cur and prev:
            acc = 0.0
            for c in sh_broad:
                s1, s0, px = cur.get(c), prev.get(c), price.get(c)
                if s1 is None or s0 is None or not px:
                    continue
                acc += (s1 - s0) * px
            sh_amt = round(acc / 1e8, 2)
        sz_amt = sz_delta(d)
        if sh_amt is None and sz_amt is None:
            netbuy.append({'date': d, 'net_yi': None, 'sh_yi': None, 'sz_yi': None,
                           'complete': False})
        else:
            # complete=False = 只有单侧市场（另一侧未发布/未累积）→ 该日不进分位基线、
            # 也不允许触发信号。2026-11-23 事故：沪市当日未发布，P84 用「深市单口径」
            # 去比「沪深合计」历史，得到一个看似触发实则混口径的信号。
            complete = sh_amt is not None and sz_amt is not None
            total = round((sh_amt or 0) + (sz_amt or 0), 2)
            netbuy.append({'date': d, 'net_yi': total, 'sh_yi': sh_amt, 'sz_yi': sz_amt,
                           'complete': complete})
    out['netbuy_series'] = netbuy
    out['netbuy_today_yi'] = next((p['net_yi'] for p in netbuy if p['date'] == today_iso), None)
    today_entry = next((p for p in netbuy if p['date'] == today_iso), None)
    out['netbuy_today_complete'] = bool(today_entry and today_entry.get('complete'))
    out['netbuy_today_missing'] = [] if out['netbuy_today_complete'] else [
        m for m, v in (('沪市', (today_entry or {}).get('sh_yi')),
                       ('深市', (today_entry or {}).get('sz_yi'))) if v is None]

    # 覆盖率 = 今日能算出「变化」的宽基份额 / 全市场宽基份额
    # 深市要等到有前一日快照才能算变化，所以首日覆盖率=沪市占比（~85%），次日起 ~100%
    tot = sum(shares_today.get(c) or 0 for c in broad)
    cov_sh = sum(sh_snap.get(c) or 0 for c in sh_broad)
    sz_countable = today_entry is not None and today_entry.get('sz_yi') is not None
    cov_sz = sum((sz_cache.get(today_iso) or {}).get(c) or 0 for c in sz_broad) if sz_countable else 0
    # 降级源（新浪）无份额列 → tot=0；此时分母改用「交易所已追踪全集」，口径自洽
    if not tot and (cov_sh or cov_sz):
        tot = cov_sh + cov_sz
    out['netbuy_coverage_pct'] = round((cov_sh + cov_sz) / tot * 100, 1) if tot else None
    out['sz_delta_available'] = sz_countable
    out['netbuy_basis'] = (
        f"宽基ETF份额净申购 = 沪市（上交所按日，{len(sh_broad)}只，T+1 发布：官方口径约次日 23:00 更新，"
        f"当日 18:30 日更通常没有）+ 深市（深交所当日快照，{len(sz_broad)}只，"
        f"自 {out['sz_tracked_since'] or today_iso} 起累积，已 {out['sz_tracked_days']} 个快照日）× 最新价；"
        f"当前覆盖 {out['netbuy_coverage_pct']}% 宽基份额"
        + ('' if sz_countable else '（深市自次日起可算变化）')
        + ('；⚠️ 行情源降级为新浪(东财限流)，覆盖率分母=交易所已追踪全集' if used_sina else ''))

    ai = [c for c, n in names.items() if any(k in n for k in AI_ETF_KEYWORDS)]
    out['ai_union_count'] = len(ai)
    out['ai_union_amt_yi'] = round(sum(amt_today.get(c) or 0 for c in ai) / 1e8, 2)

    sz_today = next((p['sz_yi'] for p in netbuy if p['date'] == today_iso), None)
    print(f"✅ ETF: 宽基{len(broad)}只 今日成交{out['broad_today_yi']}亿 | "
          f"净申购 沪{next((p['sh_yi'] for p in netbuy if p['date'] == today_iso), None)}亿 + "
          f"深{sz_today if sz_today is not None else '未积累'}亿 = {out['netbuy_today_yi']}亿 "
          f"（覆盖{out['netbuy_coverage_pct']}%份额）")
    return out


# ---------------- 主力资金 + 北向 ----------------
def _fetch_market_fund_flow():
    """东财全市场主力资金日频序列（直连，不读代理 env）。

    2026-11-23 起 push2his 的 `/fflow/daykline/get` 对本网络**稳定空响应**
    （同 host 的 `/fflow/kline/get` 正常；akshare 1.18/1.20 仍只用 daykline），
    表现为 RemoteDisconnected / Empty reply → stock_market_fund_flow 整段失败。
    这里按路径降级：daykline（15 列，含主力净占比）→ kline（6 列，仅净额），
    字段按下标解析，返回 DataFrame[日期, 主力净流入-净额, 主力净流入-净占比]。
    """
    import pandas as pd
    import requests

    params = {
        "lmt": "0", "klt": "101",
        "secid": "1.000001", "secid2": "0.399001",
        "fields1": "f1,f2,f3,f7",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
        "ut": "b2884a393a59ad64002292a3e90d46a5",
        "_": int(time.time() * 1000),
    }
    sess_headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}

    if _em_down():
        raise RuntimeError("东财本轮已熔断（前序请求触发连接级风控），跳过以免加重封禁")

    last = None
    # 先系统默认（IPv6 优先），再显式 IPv4；每族内 daykline → kline 各 1 次。
    for fam in (None, socket.AF_INET):
        _set_gai_family(fam)
        sess = requests.Session()
        sess.trust_env = False          # 直连：本地代理常挂，国内接口无需经代理
        for path in ("daykline", "kline"):
            try:
                r = sess.get(
                    f"https://push2his.eastmoney.com/api/qt/stock/fflow/{path}/get",
                    params=params, timeout=20, headers=sess_headers)
                r.raise_for_status()
                body = r.json()
                klines = (body.get("data") or {}).get("klines") or []
                if not klines:
                    # rc!=0（如 102）= 东财限流/风控的空响应，不是网络断连
                    raise ValueError(f"{path}: 响应无 klines（rc={body.get('rc')}"
                                     + ("，疑似限流/风控" if body.get("rc") not in (0, None) else "") + "）")
                rows = []
                for line in klines:
                    f = line.split(",")
                    if len(f) < 2:
                        continue
                    rows.append({
                        "日期": f[0],
                        "主力净流入-净额": _safe_float(f[1]),
                        # f57=主力净占比；kline 路径只回 6 列，无占比
                        "主力净流入-净占比": _safe_float(f[6]) if len(f) > 6 else None,
                    })
                df = pd.DataFrame(rows)
                df["日期"] = pd.to_datetime(df["日期"], errors="coerce").dt.date
                df = df.dropna(subset=["主力净流入-净额"])
                if df.empty:
                    raise ValueError(f"{path}: klines 解析后为空")
                if path != "daykline":
                    print("⚠️ 主力资金 daykline 路径失效，已降级 kline 路径（同源同口径）")
                sess.close()
                _set_gai_family(None)
                return df
            except Exception as e:  # noqa: BLE001
                last = e
                time.sleep(0.8 + random.uniform(0, 0.4))
        sess.close()
    _set_gai_family(None)
    # 两条路径都断 = 不是路径差异而是 IP/主机级风控 → 熔断，阻止后续 ETF 再打东财
    _em_mark_down()
    raise RuntimeError(f"东财主力资金两条路径均失败: {last}")


def _fetch_tushare_market_flow(days=HIST_TRADING_DAYS):
    """Tushare moneyflow 全市场聚合 → 与东财「主力净流入」同口径回退。

    口径：主力 = 大单(buy_lg) + 超大单(buy_elg) 净额，单位万元 → 亿元。
    实测 2026-11-20~12-01 与东财日值差 0.8~8.5 亿（<2%，来自股票池/舍入差异），
    可作为东财 push2his 整 host 空响应时的同义替代，而不是换一个指标。
    返回 [{date, net_yi, pct}]；无数据返回 []。
    """
    try:
        import tushare as ts
        sys.path.insert(0, "/Users/jren/projects/trend-trading-system")
        import config
        pro = ts.pro_api(config.TUSHARE_TOKEN)
        end = date.today().strftime("%Y%m%d")
        start = (date.today() - timedelta(days=60)).strftime("%Y%m%d")
        cal = pro.trade_cal(exchange="SSE", start_date=start, end_date=end,
                            is_open="1")
        dates = sorted(str(x) for x in cal["cal_date"].tolist())[-days:]
        out = []
        for d in dates:
            df = pro.moneyflow(trade_date=d)
            if df is None or df.empty:
                continue
            net = (df["buy_lg_amount"] + df["buy_elg_amount"]
                   - df["sell_lg_amount"] - df["sell_elg_amount"]).sum() / 1e4
            out.append({"date": f"{d[:4]}-{d[4:6]}-{d[6:]}",
                        "net_yi": round(float(net), 2), "pct": None})
        return out
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ Tushare 主力资金回退失败: {type(e).__name__}: {str(e)[:120]}")
        return []


def _load_flow_cache():
    try:
        with open(FLOW_CACHE, encoding='utf-8') as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return None


def _save_flow_cache(series):
    os.makedirs(os.path.dirname(FLOW_CACHE), exist_ok=True)
    with open(FLOW_CACHE, 'w', encoding='utf-8') as fh:
        json.dump({'fetched_at': datetime.now().strftime('%Y-%m-%d %H:%M'),
                   'series': series}, fh, ensure_ascii=False)


def collect_flows(include_northbound=True, save_cache=True):
    """save_cache=False：早间复核只用于比对/回填，不写「当日已抓」缓存 ——
    否则 18:30 抓取失败时会拿早间的盘中半成品当收盘值兜底。"""
    out = {'main_flow_series': [], 'northbound': None}
    try:
        # 每路径只打 1 次 → 不再叠 _retry，避免限流风暴
        df = _fetch_market_fund_flow()
        for _, r in df.tail(HIST_TRADING_DAYS).iterrows():
            out['main_flow_series'].append({
                'date': str(r['日期'])[:10],
                'net_yi': round(_safe_float(r.get('主力净流入-净额'), 0) / 1e8, 2),
                'pct': _safe_float(r.get('主力净流入-净占比')),
            })
        if out['main_flow_series'] and save_cache:
            _save_flow_cache(out['main_flow_series'])
    except Exception as e:  # noqa: BLE001
        # 留痕：verify_quant 用它在「序列为空」时区分外部断连 vs 静默丢数
        out['main_flow_error'] = f"{type(e).__name__}: {str(e)[:160]}"
        # 同口径回退：Tushare moneyflow 聚合（大单+超大单），实测与东财差 <2%。
        ts_series = _fetch_tushare_market_flow()
        if ts_series:
            out['main_flow_series'] = ts_series
            out['main_flow_fallback'] = 'tushare'
            out['main_flow_stale'] = (
                ts_series[-1].get('date') != date.today().isoformat())
            print(f"✅ 主力资金: 东财失败，已用 Tushare 同口径聚合"
                  f"（最后 {ts_series[-1].get('date')}"
                  f"{'，今日仍缺失' if out['main_flow_stale'] else ''}）")
        # 再兜底：复用缓存序列，只用于「历史展示」。
        # 2026-12-02/03 教训：原逻辑只在缓存末日==今天时复用，一次失败 →
        # main_flow_series=[] → 表格 21 行整列全空（历史也一起消失）。
        # 现改为接受 10 天内的缓存，并标记 stale；今日值/信号仍按缺失处理。
        cache = _load_flow_cache() or {}
        series = cache.get('series') or []
        if series and not ts_series:
            last_date = series[-1].get('date') or ''
            try:
                age = (date.today() - date.fromisoformat(last_date)).days
            except ValueError:
                age = 999
            if age <= 10:
                out['main_flow_series'] = series
                out['main_flow_cached_at'] = cache.get('fetched_at')
                out['main_flow_stale'] = last_date != date.today().isoformat()
                print(f"⚠️ 主力资金: 本次抓取失败，复用缓存历史"
                      f"（{cache.get('fetched_at')}，最后 {last_date}"
                      f"{'，今日仍缺失' if out['main_flow_stale'] else '，今日为盘中缓存'}）")
            else:
                print(f"⚠️ 主力资金流获取失败，缓存过旧（{last_date}）: {e}")
        else:
            print(f"⚠️ 主力资金流获取失败: {e}")
    if include_northbound:      # 补抓任务只需主力资金，少打一次东财
        try:
            df_nb = _retry(ak.stock_hsgt_fund_flow_summary_em)
            nb = df_nb[df_nb['资金方向'] == '北向'] if len(df_nb) else None
            if nb is not None and len(nb):
                out['northbound'] = {'date': str(nb.iloc[0]['交易日'])[:10],
                                     'netbuy_yi': round(sum(_safe_float(x, 0) for x in nb['成交净买额']) / 1e8, 2),
                                     'note': '2024-08 起不再披露实时净买额'}
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ 北向资金获取失败: {e}")
    if out['main_flow_series']:
        if out.get('main_flow_stale'):
            print(f"⚠️ 主力资金: 今日值缺失，序列最后 "
                  f"{out['main_flow_series'][-1].get('date')}"
                  f"（{out['main_flow_series'][-1].get('net_yi')}亿）")
        elif out.get('main_flow_fallback'):
            print(f"✅ 主力资金（Tushare 回退）: 今日"
                  f"{out['main_flow_series'][-1]['net_yi']}亿")
        else:
            print(f"✅ 主力资金: 今日{out['main_flow_series'][-1]['net_yi']}亿")
    return out


# ---------------- 财经要闻 ----------------
def collect_news_digest():
    """按主题优先级合并当日 digest（旧版按字典序取最后一个 = Unclassified）"""
    result = {'date': None, 'themes_points': [], 'items': [], 'source_files': []}
    if not os.path.isdir(VAULT_DIGEST_DIR):
        print("⚠️ 未找到 digest 目录")
        return result
    today_iso = date.today().strftime('%Y%m%d')
    all_files = [f for f in os.listdir(VAULT_DIGEST_DIR) if re.match(r'^\d{8}_.+\.md$', f)]
    todays = {f[9:].rsplit('.md', 1)[0]: f for f in all_files if f.startswith(today_iso)}
    if not todays:
        latest = sorted(all_files, reverse=True)[:1]
        if not latest:
            return result
        todays = {latest[0][9:].rsplit('.md', 1)[0]: latest[0]}
    picked = [todays[t] for t in NEWS_PRIORITY if t in todays] or list(todays.values())
    result['source_files'] = picked
    result['date'] = picked[0][:8]
    # 要闻是早间管道产出的，collect 往往在傍晚/夜间 → 记录源文件最后写入时刻，
    # 看板标题行据此显示真实「刷新时间」，而不是本次 collect 时间。
    try:
        mtime = max(os.path.getmtime(os.path.join(VAULT_DIGEST_DIR, f)) for f in picked)
        result['generated_at'] = datetime.fromtimestamp(mtime).strftime('%Y-%m-%d %H:%M')
    except Exception:  # noqa: BLE001
        pass

    seen_urls, seen_points = set(), set()
    for fname in picked:
        try:
            text = open(os.path.join(VAULT_DIGEST_DIR, fname)).read()
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ digest读取失败({fname}: {e})")
            continue
        cur_theme = fname[9:].rsplit('.md', 1)[0]
        lines = text.splitlines()
        i = 0
        while i < len(lines):
            hm = re.match(r'^#{2,4}\s+(.+?)\s*(?:\(\d+\s*条\))?\s*$', lines[i])
            if hm:
                cur_theme = hm.group(1).strip()
                i += 1
                continue
            if '🧠 AI 归纳要点' in lines[i]:
                j = i + 1
                while j < len(lines) and lines[j].strip() == "":
                    j += 1
                while j < len(lines):
                    lm = re.match(r'^\s*[-•]\s+(.+?)\s*$', lines[j])
                    if not lm:
                        break
                    pt = lm.group(1)[:200]
                    if pt not in seen_points and len(result['themes_points']) < 12:
                        seen_points.add(pt)
                        result['themes_points'].append({'theme': cur_theme, 'point': pt})
                    j += 1
                i = j
                continue
            # digest v3.0（2026-08）起主题级 🧠 归纳改为条目级「🎯 重点条目解读」
            # （"- 标题 → 为什么重要"）。两种标记都收，缺一种不至于看板要点归零。
            if '🎯 重点条目解读' in lines[i]:
                j = i + 1
                while j < len(lines) and lines[j].strip() == "":
                    j += 1
                while j < len(lines):
                    lm = re.match(r'^\s*[-•]\s+(.+?)\s*$', lines[j])
                    if not lm:
                        break
                    pt = lm.group(1)[:200]
                    if pt not in seen_points and len(result['themes_points']) < 12:
                        seen_points.add(pt)
                        result['themes_points'].append({'theme': cur_theme, 'point': pt})
                    j += 1
                i = j
                continue
            im = re.search(r'\[([^\]]+)\]\((https?://[^)]+)\)', lines[i])
            if im and len(result['items']) < 12 and im.group(2) not in seen_urls:
                seen_urls.add(im.group(2))
                result['items'].append({'title': im.group(1).strip()[:80], 'url': im.group(2)})
            i += 1
    print(f"✅ 财经要闻: {len(picked)}个主题文件 | AI要点{len(result['themes_points'])}条, 条目{len(result['items'])}条")
    return result


# ---------------- 信号 ----------------
def _pct_rank(hist, value):
    h = [x for x in hist if x is not None]
    if not h or value is None:
        return None
    return round(sum(1 for x in h if x < value) / len(h) * 100)


def _quantile(hist, q):
    h = sorted(x for x in hist if x is not None)
    if len(h) < 5:
        return None
    return round(h[min(len(h) - 1, max(0, int(round(q * (len(h) - 1)))))], 1)


def evaluate_signals(etf, flows):
    sigs = []

    def add(name, current, unit, triggered, *, percentile=None, zscore=None,
            baseline='', direction='', note='', data_incomplete=False):
        sigs.append({'name': name, 'current': current, 'unit': unit, 'triggered': bool(triggered),
                     'percentile': percentile, 'zscore': zscore, 'baseline': baseline,
                     'threshold': baseline, 'direction': direction if triggered else '', 'note': note,
                     'data_incomplete': bool(data_incomplete)})

    series = etf.get('netbuy_series') or []
    # 分位基线只取「沪深两侧齐全」的历史日：单口径(仅深/仅沪)的点与合计口径不可比
    hist = [p['net_yi'] for p in series[:-1] if p.get('complete', True)]
    today = etf.get('netbuy_today_yi')
    complete_today = etf.get('netbuy_today_complete', True)
    missing = etf.get('netbuy_today_missing') or []
    p = _pct_rank(hist, today) if complete_today else None
    p80 = _quantile(hist, 0.8) if complete_today else None
    # 2026-12-02 P1-6: 国家队判定单一 owner = 趋势系统 ④ V6 雷达。
    # 本看板 ① 的全宽基 ETF 净申购保留为「数据层背景」，不再触发信号，
    # 避免 88 只宽基的 13 日分位与 8 核心 streak 规则给出互相矛盾的答案。
    add('全宽基ETF净申购（背景，不触发）', today, '亿', False,
        percentile=p,
        baseline=(f'近{len([h for h in hist if h is not None])}日80分位 {p80}亿' if p80 is not None
                  else ('今日数据不完整' if not complete_today else '历史不足')),
        direction='',
        note='份额日变化×价格；沪市 T+1 发布、深市当日；ETF成交额含二级换手，不是净申购。'
             '国家队进出场判定以 ④ 趋势系统雷达（8 核心 streak/1%/广度）为准'
             + (f'；⚠️ 今日缺 {"、".join(missing) or "单侧市场"} → 标记 incomplete'
                if not complete_today else ''),
        data_incomplete=not complete_today)

    mf_rows = flows.get('main_flow_series') or []
    mf = [x.get('net_yi') for x in mf_rows]
    last_mf_date = (mf_rows[-1].get('date') if mf_rows else None)
    fresh_mf = (bool(mf) and last_mf_date == date.today().isoformat()
                and not flows.get('main_flow_stale'))
    if fresh_mf:
        today_mf, hist_mf = mf[-1], mf[:-1]
        clean = [h for h in hist_mf if h is not None]
        mu = sum(clean) / max(1, len(clean))
        sd = (sum((x - mu) ** 2 for x in clean) / max(1, len(clean))) ** 0.5
        z = round((today_mf - mu) / sd, 2) if sd else None
        add('主力净流入', today_mf, '亿', (z is not None and abs(z) >= 1.0),
            percentile=_pct_rank(hist_mf, today_mf), zscore=z,
            baseline=f'近{len(clean)}日均值 {round(mu, 1)}亿',
            direction=('主力资金异动加仓' if (today_mf or 0) > 0 else '主力资金异动撤离')
                      if (z is not None and abs(z) >= 1.0) else '',
            note=('Tushare moneyflow 聚合（东财断连回退，大单+超大单同口径）'
                  if flows.get('main_flow_fallback') else
                  '东财「超大单+大单」净额，按单笔金额分类，非机构身份'))
    else:
        tail = f"；仅展示至 {last_mf_date} 的历史" if last_mf_date else ""
        add('主力净流入', None, '亿', False,
            note=f'今日数据缺失（东财源断连，已双栈重试并留痕{tail}）',
            data_incomplete=True)

    sigs.append({'name': '北向单日净买额', 'current': None, 'unit': '亿', 'triggered': False,
                 'percentile': None, 'zscore': None, 'baseline': '停止披露',
                 'threshold': '停止披露', 'direction': '',
                 'note': '2024-08 起不再披露实时净买额，停用'})

    triggered = [s for s in sigs if s['triggered']]
    print(f"✅ 投资信号: {len(triggered)}/{len(sigs)} 触发 → " + "; ".join(s['name'] for s in triggered))
    return {'rules': {'etf_netbuy': '背景指标（不触发；国家队信号见 ④ 趋势系统雷达）',
                      'main_flow': '|z|≥1'},
            'signals': sigs, 'triggered_count': len(triggered),
            'push_line': ' | '.join(f"📢 {s['direction'] or s['name']} (当前{s['current']}{s['unit']})"
                                    for s in triggered)}


# ---------------- 主流程 ----------------
def collect_margin(days: int = 260, do_fetch: bool = True):
    """两融（融资+融券）日频序列：读 margin_cache，并顺手回补最近缺口。

    2026-12-03 新增。T 日数据 T+1 早间才在 Tushare 可用；18:30 刷新时
    若 data_refresh 00:10 没抓到 T-1，这里调用趋势系统的 fetch_today_margin
    再试一次，让看板 asof 尽量贴近上一交易日而不是 T-2。
    只统计行数 >=4000 的完整日，避免半截日把趋势算歪。
    """
    import sqlite3
    db = os.path.expanduser(
        "~/projects/trend-trading-system/data_storage/sw_index_data.db")
    if do_fetch:
        try:
            sys.path.insert(0, "/Users/jren/projects/trend-trading-system")
            from analysis.margin_warning import fetch_today_margin
            fetch_today_margin(days=10)
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ 两融回补跳过: {type(e).__name__}: {str(e)[:80]}")
    try:
        sys.path.insert(0, "/Users/jren/projects/trend-trading-system")
        from analysis.margin_market_store import load_market
        md = load_market(days=days)
        rows = [(r.trade_date, r.rzye, r.rqye, 0) for r in md.itertuples()]
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ 两融读取失败: {e}")
        return None
    if len(rows) < 6:
        return None
    # load_market 已按日期升序；保持升序
    rows = list(rows)
    series = [{"date": f"{d[:4]}-{d[4:6]}-{d[6:]}",
               "rzye_yi": round(rz / 1e8, 1),
               "rqye_yi": round(rq / 1e8, 1),
               "total_yi": round((rz + rq) / 1e8, 1)}
              for d, rz, rq, _ in rows]
    last = series[-1]
    tot = [x["total_yi"] for x in series]
    chg5 = (tot[-1] / tot[-6] - 1) * 100 if len(tot) >= 6 else None
    chg20 = (tot[-1] / tot[-21] - 1) * 100 if len(tot) >= 21 else None
    hist = [(tot[i] / tot[i - 5] - 1) * 100 for i in range(5, len(tot) - 1)]
    win = hist[-120:] if len(hist) >= 120 else hist
    z = None
    if len(win) >= 20:
        mu = sum(win) / len(win)
        sd = (sum((x - mu) ** 2 for x in win) / len(win)) ** 0.5
        z = round((chg5 - mu) / sd, 2) if sd else None
    pct = None
    if len(tot) >= 20:
        base = tot[-61:-1] if len(tot) >= 61 else tot[:-1]
        if base:
            pct = round(sum(1 for x in base if x <= tot[-1]) / len(base) * 100)
    pct250 = None
    if len(tot) >= 120:
        base250 = tot[-251:-1] if len(tot) >= 251 else tot[:-1]
        if base250:
            pct250 = round(sum(1 for x in base250 if x <= tot[-1]) / len(base250) * 100)
    regime = ("杠杆加速" if (z is not None and z >= 2)
              else ("去杠杆压力" if (z is not None and z <= -2) else "平稳"))
    # 2026-12-03 全历史(2015-2026)检验：
    #   余额250日分位<=10 → 未来20日 +2.5%、P(涨≥10%) 12.8% vs 基准 4.6%，三阶段稳定；
    #   5日变化 z>=2 → 短期回撤概率抬升（2020后明显，2015-19牛市段不成立）。
    if pct250 is not None and pct250 <= 10 and z is not None and z >= 2:
        level_state = "低位快速再杠杆"
        warning = ("低位快速再杠杆：中期处低位（20日反弹概率高），"
                   "5日加速（短期回撤风险需观察，样本外未证实）")
    elif pct250 is not None and pct250 <= 10:
        level_state, warning = "低位（过冷）", "过冷：杠杆余额处于低位，未来20日反弹概率高于基准"
    elif z is not None and z >= 2:
        level_state, warning = "加速（观察）", "加速（观察）：5日杠杆快速上升，短期回撤风险需观察"
    elif z is not None and z <= -2:
        level_state, warning = "快速去杠杆", "去杠杆：波动放大，方向不确定"
    elif pct250 is not None and pct250 >= 90:
        level_state, warning = "高位", "高位：余额处于250日高位，但历史不单独预示下跌"
    else:
        level_state, warning = "中性", "正常"

    # 行业杠杆流向：最近一日 vs 5 个交易日前，按申万一级汇总融资余额
    industries = []
    try:
        from data.stock_industry_mapping import load_stock_industry_mapping
        mapping = load_stock_industry_mapping()
        d_now, d_prev = rows[-1][0], rows[-6][0]
        conn = sqlite3.connect(db)
        cur = conn.execute(
            "SELECT trade_date, ts_code, rzye FROM margin_cache "
            "WHERE trade_date IN (?,?)", (d_now, d_prev))
        agg = {}
        for td, code, rz in cur.fetchall():
            name = (mapping.get(code) or {}).get("l1_name") or "未分类"
            if name == "未分类":
                continue
            slot = agg.setdefault(name, {d_now: [], d_prev: []})
            if td in slot:
                slot[td].append(rz or 0)
        conn.close()
        # 行业指数 5 日涨跌（申万 L1），用于「杠杆 × 价格」四象限
        name2code = {}
        for info in mapping.values():
            if info.get("l1_name") and info.get("l1_code"):
                name2code[info["l1_name"]] = info["l1_code"]
        px = {}
        try:
            conn2 = sqlite3.connect(db)
            for code in set(name2code.values()):
                closes = [r[0] for r in conn2.execute(
                    "SELECT close FROM sw_index_daily WHERE ts_code=? "
                    "AND trade_date<=? ORDER BY trade_date DESC LIMIT 6",
                    (code, f"{d_now[:4]}-{d_now[4:6]}-{d_now[6:]}".replace("-", "")))]
                if len(closes) >= 6 and closes[-1]:
                    px[code] = (closes[0] / closes[-1] - 1) * 100
            conn2.close()
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ 行业价格5日涨跌失败: {type(e).__name__}: {str(e)[:60]}")
        for name, v in agg.items():
            if len(v[d_now]) < 10:
                continue
            cur_sum, prev_sum = sum(v[d_now]), sum(v[d_prev])
            if prev_sum <= 0:
                continue
            m_chg = round((cur_sum / prev_sum - 1) * 100, 2)
            p_chg = px.get(name2code.get(name))
            p_chg = round(p_chg, 2) if p_chg is not None else None
            if p_chg is None or m_chg == 0:
                quad = "—"
            elif m_chg > 0 and p_chg > 0:
                quad = "共振加杠杆"
            elif m_chg > 0 and p_chg <= 0:
                quad = "杠杆逆势"
            elif m_chg <= 0 and p_chg > 0:
                quad = "去杠杆上涨"
            else:
                quad = "恐慌去化"
            industries.append({
                "name": name, "latest_yi": round(cur_sum / 1e8, 1),
                "chg_5d_pct": m_chg, "price_chg_5d_pct": p_chg,
                "quadrant": quad, "n_stocks": len(v[d_now]),
            })
        industries.sort(key=lambda x: -x["chg_5d_pct"])
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ 两融行业汇总失败: {type(e).__name__}: {str(e)[:80]}")

    return {
        "asof": last["date"],
        "latest": last,
        "series": series,
        "industries": industries,
        "chg_5d_pct": round(chg5, 2) if chg5 is not None else None,
        "chg_20d_pct": round(chg20, 2) if chg20 is not None else None,
        "chg_5d_z": z,
        "pct_60d": pct,
        "pct_250d": pct250,
        "leverage_regime": regime,
        "level_state": level_state,
        "extreme_warning": warning,
        "source": "Tushare margin_detail（融资 rzye + 融券 rqye；仅完整日 >=4000 只）",
        "caveat": "T+1 发布；18:30 时 asof 通常为上一交易日。两融是杠杆情绪，不是方向信号。",
    }


def collect_strategy_split():
    """趋势轨 / 反转轨独立快照（不合并）。"""
    try:
        sys.path.insert(0, "/Users/jren/projects/trend-trading-system")
        from analysis.strategy_split import snapshot
        return snapshot()
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ 策略分轨快照失败: {type(e).__name__}: {str(e)[:80]}")
        return None


def collect_heat():
    """过热复合分 0-100（等权：仓位/加速/价格/交易/广度/资金，样本外验证）。"""
    try:
        sys.path.insert(0, "/Users/jren/projects/trend-trading-system")
        from analysis.market_heat_store import latest
        return latest()
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ 过热复合分读取失败: {type(e).__name__}: {str(e)[:80]}")
        return None


def collect_crowding():
    """资金拥挤度：两融 × ETF × 主力流（P3 结论展示，不做交易信号）。"""
    try:
        sys.path.insert(0, "/Users/jren/projects/trend-trading-system")
        from analysis.margin_crowding import compute
        return compute()
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ 拥挤度计算失败: {type(e).__name__}: {str(e)[:80]}")
        return None


def main():
    t0 = time.time()
    print("=== quant-ratio v5: 国家队资金 + 要闻 + 信号 ===\n")
    today_iso = os.environ.get('QUANT_FORCE_DATE') or date.today().isoformat()

    trading_dates, is_trading = get_trading_dates(today_iso)
    if not trading_dates:
        print("❌ 无法获取交易日历，终止")
        sys.exit(1)
    if not is_trading:
        print(f"⏸ {today_iso} 非交易日（最近 {trading_dates[-1]}），跳过")
        return
    print(f"→ 交易日窗口: {trading_dates[0]} → {trading_dates[-1]} ({len(trading_dates)}日)")

    # 先取主力资金（1 次请求），再取 ETF（akshare 分页 + 逐页重试，最多几十次请求）。
    # 反了会先触发东财 IP 级风控，等轮到 flow 时已被封 → 主力序列全空（2026-11-23）。
    flows = collect_flows()
    etf = collect_etf(trading_dates, today_iso)
    news = collect_news_digest()
    margin = collect_margin()
    crowding = collect_crowding()
    heat = collect_heat()
    strategy_split = collect_strategy_split()
    signals = evaluate_signals(etf, flows)

    data = {
        'version': 5,
        'date': today_iso,
        'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M'),
        'trading_dates_window': [trading_dates[0], trading_dates[-1]],
        'modules': ['国家队资金动向', '今日财经要闻', '投资信号'],
        'offline_modules': {'量化集中度': '2026-11-09 下线：换手率对未来20日收益/波动/回撤相关系数 -0.01~-0.06，无预测力'},
        'etf': etf,
        'flows': flows,
        'margin': margin,
        'crowding': crowding,
        'heat': heat,
        'strategy_split': strategy_split,
        'news_digest': news,
        'signals': signals,
    }

    with open(DATA_FILE, 'w') as f:
        json.dump(data, f, ensure_ascii=False)
    print(f"✅ 数据已保存 {DATA_FILE} ({os.path.getsize(DATA_FILE) / 1024:.0f} KB)")

    os.makedirs(HISTORY_DIR, exist_ok=True)
    theme = sys.argv[1] if len(sys.argv) > 1 else "quant"
    with open(os.path.join(HISTORY_DIR, f"{theme}_{today_iso}.json"), 'w') as f:
        json.dump(data, f, ensure_ascii=False)

    with open(os.path.join(DASHBOARD_PATH, "quant_push_signal.txt"), 'w') as f:
        f.write(signals['push_line'] if signals['triggered_count'] else "(无触发)")
    print("SIGNAL_PUSH: " + (signals['push_line'] if signals['triggered_count'] else "(无触发)"))
    print(f"\n=== v5 完成, 耗时 {int(time.time() - t0)}s ===")


if __name__ == "__main__":
    main()
