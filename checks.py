#!/usr/bin/env python3
"""checks.py — 中枢「检查体系」统一入口。

替代 4 个独立 cron 检查任务（intraday / fd / bot-health / cron 配置），
由中枢按内部到期规则调度，结果统一写 state/hub_checks.json，
供看板 + 晨报消费；fail 时立即推 TG 告警。

用法:
  checks.py --due        # 跑所有到期检查（由 run.sh 每 30 分钟调用）
  checks.py --all        # 强制跑全部
  checks.py --list       # 只打印当前状态
"""
import datetime
import json
import os
import re
import subprocess
import sys

HOME = os.path.expanduser("~")
PY = "/Users/jren/miniforge3/bin/python3"
STATE = os.path.join(HOME, ".hermes/state/hub_checks.json")
TT = os.path.join(HOME, "projects/trend-trading-system")

# P1 单一调度事实源：有效窗口/最大间隔从这里读（文件缺失时用各检查项的硬编码兜底）
sys.path.insert(0, os.path.join(HOME, ".hermes/scripts"))
try:
    import schedule_registry  # noqa: E402
except Exception:  # noqa: BLE001
    schedule_registry = None

CHECKS = [
    {
        "key": "fd", "name": "Gateway FD / 代理",
        "cmd": [PY, os.path.join(HOME, "projects/obsidian-hermes/scripts/gateway_fd_monitor.py"), "--no-send"],
        "every": 30, "timeout": 60,
    },
    {
        "key": "bots", "name": "Bot 文档健康",
        "cmd": [PY, os.path.join(HOME, "projects/obsidian-hermes/scripts/daily_bot_doc_check.py"), "--health-only", "--no-send"],
        "every": 720, "hours": [3, 15], "timeout": 600, "cap": "warn",
    },
    {
        "key": "bots_full", "name": "Bot 全量扫描",
        "cmd": [PY, os.path.join(HOME, "projects/obsidian-hermes/scripts/daily_bot_doc_check.py"), "--no-send"],
        "every": 1380, "hours": [3], "timeout": 900, "cap": "warn",
    },
    {
        "key": "intraday", "name": "盘中 bot 启动",
        # --no-send: 失败由 run.sh → dashboard_push --checks-alert 统一告警；
        # 否则本检查自推一条 + 中枢再推一条（2026-11-26 实测同一失败两条消息）。
        # 09:00 的调用由脚本内 CHECK_NOT_BEFORE=09:30 静默跳过（bot 09:20 才启动）。
        "cmd": [PY, os.path.join(TT, "backtest/check_intraday_bot_startup.py"), "--no-send"],
        # 调度器自己也守住有效窗口（第二层防线）：即使脚本里的 CHECK_NOT_BEFORE 被删，
        # 09:00 也不会再调用。两处的值由 P0 契约测试断言必须一致。
        "every": 30, "hours": [9, 10], "not_before": "09:30",
        "registry_id": "intraday_startup_check",
        "weekdays": True, "timeout": 120,
    },
    {
        "key": "cron", "name": "Cron 模型/配置",
        "builtin": "cron", "every": 60, "timeout": 30,
    },
    {
        "key": "egress", "name": "出网/代理端口",
        "builtin": "egress", "every": 30, "timeout": 30,
    },
    {
        "key": "provider_wiring", "name": "Provider 接线",
        "builtin": "provider_wiring", "every": 360, "timeout": 90,
    },
    # 2026-10-13 审计 TASK-20261013-001：Vault 备份自建立起 100% 失败而看板报绿。
    # 把「备份」从「没人守的日志」变成常驻检查：同时断言接线（cron 用已授权解释器）与结果（日志新鲜无 ERROR）。
    {
        "key": "vault_backup", "name": "Vault 备份",
        "builtin": "vault_backup", "every": 360, "timeout": 30,
    },
    # 2026-12-08: cron 读不到登录钥匙串 → push 改由 gui/501 的 launchd agent 承担。
    {
        "key": "push_agent", "name": "GitHub 推送 Agent",
        "builtin": "push_agent", "every": 60, "timeout": 30,
    },
    # 2026-12-11：news 每日页 + V6 报告页各自静默断更数日而看板报绿。把「Pages 是否在发布」纳入常驻检查，
    # 同时断言「有没有在产」（最新 dated page 新鲜度）与「有没有发出去」（无掉队的 pages 提交）。
    {
        "key": "pages", "name": "Pages 日报/报告发布",
        "builtin": "pages_publish", "every": 60, "timeout": 30,
    },
]


def _load():
    try:
        with open(STATE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def _save(d):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as fh:
        json.dump(d, fh, ensure_ascii=False, indent=2)


def _due(chk, now, st):
    prev = st.get(chk["key"], {})
    try:
        last = datetime.datetime.fromisoformat(prev["at"]).timestamp()
    except Exception:
        last = 0
    if now.timestamp() - last < chk.get("every", 1440) * 60:
        return False
    if "hours" in chk and now.hour not in chk["hours"]:
        return False
    not_before = chk.get("not_before")
    if schedule_registry is not None:
        try:
            vw = (schedule_registry.valid_window_by_id(chk["registry_id"])
                  if chk.get("registry_id")
                  else schedule_registry.valid_window(" ".join(chk.get("cmd") or [])))
            if vw:
                not_before = vw[0].strftime("%H:%M")
        except Exception:  # noqa: BLE001 — 注册表坏了退回硬编码，不让调度停摆
            pass
    if not_before:
        try:
            hh, mm = (int(x) for x in str(not_before).split(":"))
            if now.time() < datetime.time(hh, mm):
                return False
        except (ValueError, TypeError):
            pass
    if chk.get("weekdays") and now.weekday() > 4:
        return False
    return True


def parse(name, out, rc):
    """把各检查的 stdout 归一成 (status, detail)。"""
    out = out or ""
    if rc != 0:
        return "error", f"exit={rc} {out.strip()[-100:]}"
    m = re.search(r"status=(\w+)", out)
    if "fd=" in out and m:
        return ("ok" if m.group(1) == "ok" else "warn"), out.strip().splitlines()[-1][:90]
    m = re.search(r"健康(?:检查)?[:：]\s*(\d+)/(\d+)\s*\(([\d.]+)%\)", out)
    if m:
        passed, total, pct = int(m.group(1)), int(m.group(2)), float(m.group(3))
        bad = total - passed
        st = "ok" if bad == 0 else ("warn" if pct >= 90 else "fail")
        # 口径：这些是**子项**，检查组的数量是另一回事（原先写「12 项失败」与
        # 「1 个 warn 检查」同屏并存，读者无法判断是 1 个还是 12 个问题）
        return st, f"{passed}/{total} 通过 ({pct}%)，{bad} 个子项失败"
    if "非交易日" in out:
        return "ok", "非交易日，跳过"
    if "启动检查" in out or "预热" in out:
        ok = "✅" in out or "成功" in out
        return ("ok" if ok else "fail"), out.strip().splitlines()[-1][:90]
    return "ok", (out.strip().splitlines()[-1][:90] if out.strip() else "silent")


def check_cron():
    """内置：Hermes cron 健不健康（漂移 / 未 pin / 失败）。"""
    p = os.path.join(HOME, ".hermes/cron/jobs.json")
    raw = json.load(open(p, encoding="utf-8"))
    jobs = raw.get("jobs", []) if isinstance(raw, dict) else raw
    problems = []
    for j in jobs:
        if j.get("no_agent") or not j.get("enabled"):
            continue
        err = j.get("last_error") or ""
        model = str(j.get("model") or "").strip()
        if not model:
            problems.append(f"{j.get('name')}: 未 pin（跟随主模型）")
        elif "drift_skip" in err or "blocked_config" in err or "credential" in err:
            problems.append(f"{j.get('name')}: {err[:50]}")
    if problems:
        return "warn", " | ".join(problems[:3])
    return "ok", f"{len([j for j in jobs if not j.get('no_agent')])} 个 LLM job 已 pin"


def check_egress():
    """内置：本地代理端口是否可用（出网总闸）。

    背景（2026-10-11 事故）：Hermes 网关 / telegram-ai-bridge 的代理端口是「启动时读一次」
    的静态配置。代理客户端没在跑时端口无监听 → 所有 Telegram 投递失败（用户端表现为
    「卡住/没回复」），且人不在电脑旁时无法远程抢救（Telegram 本身就依赖该代理）。
    2026-12-15 起代理客户端为 Karing（mixed 3067；原 Clash Verge 7897 已停用），
    自愈机制 = ~/.local/bin/proxy-watchdog（Hermes cron 560502e115f5，每 3 分钟探测→必要时重启 Karing）。
    本检查把「出网总闸」纳入中枢盘点，fail 时随晨报/TG 告警。
    """
    wd = os.path.join(HOME, ".local/bin/proxy-watchdog")
    log = os.path.join(HOME, ".hermes/logs/proxy-watchdog.log")
    port = None
    try:
        wd_txt = open(wd, encoding="utf-8").read()
        m = re.search(r"PROXY_WATCHDOG_PORT:-(\d+)", wd_txt)
        if m:
            port = m.group(1)
    except OSError:
        pass
    recent = ""
    try:
        if os.path.exists(log):
            rec = [l for l in open(log, encoding="utf-8").read().splitlines()
                   if "RECOVERED" in l or "STILL DOWN" in l]
            if port:
                # 只显示当前端口的事件；迁移前 7897 的历史自愈不再带进看板
                rec = [l for l in rec
                       if re.search(rf"\(port {re.escape(port)}(?: healthy)?\)", l)]
            if rec:
                recent = " · 最近自愈: " + rec[-1].strip()[-58:]
    except OSError:
        pass
    if not os.path.exists(wd):
        return "warn", "proxy-watchdog 脚本缺失（自愈机制未安装）"
    try:
        p = subprocess.run([wd, "--check"], capture_output=True, text=True, timeout=25)
    except Exception as exc:  # noqa: BLE001
        return "error", f"watchdog 无法执行: {str(exc)[:80]}"
    if p.returncode == 0:
        msg = f"代理端口 {port} 可用" if port else "代理端口可用"
        return "ok", msg + recent
    return "fail", ((p.stdout or p.stderr or "").strip()[:80] or "代理端口不可用")


def check_provider_wiring():
    """内置：config 声明的 provider 名是否都解析到 ProviderProfile。

    背景（2026-10-11）：provider 名没有 profile → `chat_completion_helpers` 走 legacy 分支 →
    `build_api_kwargs_extras()` 不被调用 → 按模型的 thinking/推理开关（agent.reasoning_overrides）
    **静默失效**，不报错、日志无痕。典型症状：thinking 模型以「空 content + 只有 reasoning」
    结束回合，用户收到思考 dump 而非回复（日志 `Reasoning-only clean stop`）。
    守卫生效条件：每个 config 声明的 provider 名都要能被 get_provider_profile 解析到。
    """
    py = os.path.join(HOME, "hermes-agent/venv/bin/python3")
    if not os.path.exists(py):
        return "warn", "hermes venv python 缺失，跳过"
    repo = os.path.join(HOME, "hermes-agent")
    cfgp = os.path.join(HOME, ".hermes/config.yaml")
    code = (
        "import sys,json,yaml\n"
        f"sys.path.insert(0,{repo!r})\n"
        "from providers import get_provider_profile as g\n"
        f"cfg=yaml.safe_load(open({cfgp!r},encoding='utf-8'))\n"
        "names=set((cfg.get('providers') or {}).keys())\n"
        "names|={e.get('name') for e in (cfg.get('custom_providers') or [])}\n"
        "names={n for n in names if n and n not in ('api','models','name','default_model')}\n"
        "print(json.dumps(sorted(n for n in names if g(n) is None)))\n"
    )
    try:
        p = subprocess.run([py, "-c", code], capture_output=True, text=True, timeout=60)
    except Exception as exc:  # noqa: BLE001
        return "warn", f"探测异常: {str(exc)[:80]}"
    if p.returncode != 0:
        return "warn", "python 探测失败: " + ((p.stderr or "").strip()[-80:] or f"exit={p.returncode}")
    try:
        bad = json.loads((p.stdout or "[]").strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        return "warn", "输出无法解析: " + (p.stdout or "")[-60:]
    if bad:
        return "fail", "无 ProviderProfile 的 provider 名（按模型开关会静默失效）: " + ", ".join(bad[:5])
    return "ok", "provider 名已全部接上 profile"


PUSH_REPOS = [(os.path.join(HOME, "backups/obsidian-vault"), "vault 备份库"),
              (os.path.join(HOME, "projects/hermes-dashboard"), "投资看板")]


def _unpushed(repo):
    """返回 (未推送提交数, 最老未推送提交的年龄秒数)；无法计算返回 (None, None)。

    不解析日志、不信 agent 的自述：直接问 git 本地 HEAD 与远端跟踪分支的差集。
    推送成功 git 会更新 @{u}，所以这里为 0 就代表「已知范围内没有掉队的提交」。
    """
    try:
        r = subprocess.run(["/usr/bin/git", "-C", repo, "rev-list", "--count", "@{u}..HEAD"],
                           capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            return None, None
        n = int((r.stdout or "0").strip() or 0)
        if n == 0:
            return 0, 0
        r2 = subprocess.run(["/usr/bin/git", "-C", repo, "log", "--format=%ct", "--reverse",
                             "@{u}..HEAD"], capture_output=True, text=True, timeout=15)
        oldest = min((int(x) for x in (r2.stdout or "").split() if x.isdigit()), default=0)
        age = max(0, int(datetime.datetime.now().timestamp()) - oldest) if oldest else 0
        return n, age
    except Exception:  # noqa: BLE001
        return None, None


def check_push_agent():
    """内置：GUI 会话的 git push agent 是否真的把提交推出去了（2026-12-08 新增）。

    背景：cron 由 root 的 /usr/sbin/cron 拉起，子进程不在用户的 GUI 登录会话里，
    **读不到登录钥匙串**（实测 `security show-keychain-info` rc=36、`gh auth status`
    报 Failed to log in、`git credential fill` 返回空；同一脚本放 gui/501 launchd job
    则全部正常）。因此 cron 只负责镜像/提交，push 交给 com.jren.git-push
    （~/Library/LaunchAgents/com.jren.git-push.plist → ~/.hermes/scripts/push_guisession.sh，
    每 15 分钟）。

    断言两件事，缺一不可 —— 刻意不依赖日志末行：
      心跳 —— agent 日志 3h 内有更新（agent 没被卸载/没停）；
      结果 —— 每个仓库都没有「超过 45 分钟还没推出去」的提交（推失败/agent 空转都会堆在这里）。
    为什么不看日志里的 ERROR：15 分钟后的 idle 行会把上一条 ERROR 顶掉，问题就静音了。
    """
    problems = []
    logf = os.path.join(HOME, ".hermes/logs/git-push-agent.log")
    if not os.path.exists(logf):
        problems.append("push agent 日志不存在（com.jren.git-push 从未运行）")
    else:
        age_h = (datetime.datetime.now().timestamp() - os.path.getmtime(logf)) / 3600
        if age_h > 3:
            problems.append(f"push agent 停更 {age_h:.1f}h（>3h；未登录/未加载 launchd job？）")
    for repo, label in PUSH_REPOS:
        n, age = _unpushed(repo)
        if n is None:
            problems.append(f"{label}: 无法计算未推送提交（仓库/upstream 异常）")
        elif n > 0 and age > 2700:
            problems.append(f"{label}: {n} 个提交未推送，最老的已 {age/60:.0f} 分钟")
    if problems:
        return "fail", " | ".join(problems[:3])
    return "ok", "agent 在跑，两个仓库均无掉队提交"


def check_vault_backup():
    """内置：Vault 备份是否真的在跑、真的成功（2026-10-13 审计 TASK-20261013-001）。

    背景：备份自 2026-10-11 建立起 100% 失败。cron 行原用 /bin/bash 起 rsync 脚本，而 cron 的
    子进程里 /bin/bash、/bin/zsh、/bin/sh 访问 ~/Documents 一律被 TCC 拒绝
    （`Operation not permitted`，rsync 退出码 23）；只有 ~/miniforge3/bin/python3.13 持有
    Full Disk Access。rsync 失败有日志但无人消费 → 页面与晨报长期报绿。

    本检查同时断言两件事，缺一不可：
      接线 —— cron 那一行用的是已授权解释器（改回 shell 即 fail）；
      结果 —— 日志新鲜（>36h 视为未运行）且末行不含 ERROR。
    推送（push）不在这里断言：cron 会话拿不到钥匙串，push 由 check_push_agent 单独守。
    """
    logf = os.path.join(HOME, ".hermes/logs/vault-backup.log")
    try:
        cr = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10).stdout
    except Exception as exc:  # noqa: BLE001
        return "warn", f"无法读取 crontab: {str(exc)[:60]}"
    line = next((l.strip() for l in cr.splitlines()
                 if ("backup_vault.py" in l or "backup-vault.sh" in l) and not l.strip().startswith("#")), "")
    if not line:
        return "fail", "找不到 Vault 备份的 crontab 行（备份已从调度里消失）"
    if "/miniforge3/bin/python3" not in line:
        return "fail", f"备份 cron 未用已授权解释器（TCC 会拒绝读 vault）: {line[:64]}"
    if not os.path.exists(logf):
        return "fail", "备份日志不存在（备份从未运行）"
    age_h = (datetime.datetime.now().timestamp() - os.path.getmtime(logf)) / 3600
    try:
        with open(logf, encoding="utf-8", errors="replace") as fh:
            lines = [l for l in fh.read().splitlines() if l.strip()]
        last = lines[-1] if lines else ""
    except OSError:
        last = ""
    if "ERROR" in last or "Operation not permitted" in last:
        return "fail", f"最近一次备份失败（{age_h:.1f}h 前）: {last[-66:]}"
    if age_h > 36:
        return "fail", f"备份日志停更 {age_h:.0f}h（>36h 视为未运行）"
    return "ok", f"{age_h:.1f}h 前: {last[-56:]}"


PAGES_SITES = [
    # (label, git_repo_dir, pages_dir, date_in_filename_pattern, allow_gap_days)
    ("财经/科技早报页", os.path.join(HOME, "projects/hermes-dashboard"),
     os.path.join(HOME, "projects/hermes-dashboard/news"), r"(\d{4}-\d{2}-\d{2})\.html$", 1),
    ("V6 报告页", TT,
     os.path.join(TT, "reports/v6_daily"), r"v6_daily_(\d{8})\.html$", 3),
]


def _newest_dated_page(pages_dir, pat):
    """返回 (YYYYMMDD, filename)：该目录下日期最新的一篇；无则 (None, None)。"""
    best = None
    try:
        for fn in os.listdir(pages_dir):
            m = re.search(pat, fn)
            if not m:
                continue
            d = m.group(1).replace("-", "")
            if best is None or d > best[0]:
                best = (d, fn)
    except OSError:
        return None, None
    return (best[0], best[1]) if best else (None, None)


def _unpushed_pages(repo, sub):
    """该仓「只动 pages 子目录」的未推送提交：(count, oldest_age_s)。无则 (0,0)/异常(None,None)。

    比整仓 rev-list 更精准：dev WIP（改别的文件）不算数，只有「产了但没发出去的日报/报告页」才算。
    """
    try:
        r = subprocess.run(["/usr/bin/git", "-C", repo, "rev-list", "--count", "@{u}..HEAD", "--", sub],
                           capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            return None, None
        n = int((r.stdout or "0").strip() or 0)
        if n == 0:
            return 0, 0
        r2 = subprocess.run(["/usr/bin/git", "-C", repo, "log", "--format=%ct", "--reverse", "@{u}..HEAD", "--", sub],
                            capture_output=True, text=True, timeout=15)
        oldest = min((int(x) for x in (r2.stdout or "").split() if x.isdigit()), default=0)
        age = max(0, int(datetime.datetime.now().timestamp()) - oldest) if oldest else 0
        return n, age
    except Exception:  # noqa: BLE001
        return None, None


def check_pages_publish():
    """内置：GitHub Pages 的日报/报告是否还在正常发布（2026-12-11 事故后新增）。

    两个仓库、两类故障都覆盖，缺一不可：
      hermes-dashboard/news/                 — 财经/科技早报页，每日产出；
      trend-trading-system/reports/v6_daily/ — V6 报告页，周二~周六产出（**另一个仓**）。
    每个站断言两件事：
      「有没有在产」——最新一篇 dated page 的日期不能停在过去 N 天以前（N 按各站节奏定，给周末留余量）；
      「有没有发出去」——该仓没有「超过 3h 还没 push 到 origin、且动的是 pages 子目录」的提交。
        Pages 从 origin 构建：本地有、远端无 = 用户点开就是 404（V6 那次断更正是产了但没推上去）。
    """
    today = datetime.date.today()
    problems, oks = [], []
    for label, repo, pages_dir, pat, gap in PAGES_SITES:
        nd, fn = _newest_dated_page(pages_dir, pat)
        if not nd:
            problems.append(f"{label}: 找不到任何 dated page")
            continue
        try:
            age_d = (today - datetime.datetime.strptime(nd, "%Y%m%d").date()).days
        except ValueError:
            age_d = None
        # 「有没有在产」
        if age_d is not None and age_d > gap:
            problems.append(f"{label}: 最新一篇 {fn}（{age_d} 天前，>{gap}d）疑似断更")
        else:
            oks.append(f"{label} 最新 {fn}")
        # 「有没有发出去」
        n, age = _unpushed_pages(repo, os.path.relpath(pages_dir, repo))
        if n is None:
            problems.append(f"{label}: 无法计算未推送提交（upstream?）")
        elif n > 0 and age > 180 * 60:
            problems.append(f"{label}: {n} 个本地页已 {age/3600:.1f}h 未 push 到 origin（Pages 会 404）")
    if problems:
        return "fail", " | ".join(problems[:4])
    return "ok", " · ".join(oks) + "，均无掉队页"


BUILTINS = {"cron": check_cron, "egress": check_egress, "provider_wiring": check_provider_wiring,
            "vault_backup": check_vault_backup, "push_agent": check_push_agent,
            "pages_publish": check_pages_publish}


def run_one(chk, now):
    if chk.get("builtin"):
        st, detail = BUILTINS[chk["builtin"]]()
        rc = 0
    else:
        try:
            p = subprocess.run(chk["cmd"], capture_output=True, text=True, timeout=chk.get("timeout", 300))
            st, detail = parse(chk["name"], (p.stdout or "") + (p.stderr or ""), p.returncode)
            rc = p.returncode
        except subprocess.TimeoutExpired:
            st, detail, rc = "error", f"超时 >{chk.get('timeout')}s", -1
        except Exception as exc:  # noqa: BLE001
            st, detail, rc = "error", str(exc)[:100], -1
    return {"status": st, "detail": detail, "at": now.isoformat(), "rc": rc}


def apply_cap(chk, res):
    """cap: 已知基线问题 → 降级为 warn，避免天天误报（修完断言后移除）。

    降级必须留痕（raw_status + suppressed），否则页面上它等于黑洞：
    读者只看到一个黄色 warn，看不到「原判 fail / 是 critical 检查」（2026-10-13 审计 P0-4）。
    """
    caps = {"warn": ("ok", "warn"), "ok": ("ok",)}
    allowed = caps.get(chk.get("cap"))
    if allowed and res["status"] not in allowed:
        res["raw_status"] = res["status"]
        res["suppressed"] = True
        res["detail"] = f"[已有基线问题] " + res["detail"]
        res["status"] = chk["cap"]
    return res


def main():
    now = datetime.datetime.now()
    st = _load()
    mode = "--all" if "--all" in sys.argv else ("--list" if "--list" in sys.argv else "--due")

    if mode == "--list":
        for c in CHECKS:
            prev = st.get(c["key"], {})
            print(f"  {c['name']:16} {prev.get('status','-'):6} {str(prev.get('at',''))[:19]}  {prev.get('detail','')[:60]}")
        return 0

    ran, failed = [], []
    for c in CHECKS:
        if mode != "--all" and not _due(c, now, st):
            continue
        res = apply_cap(c, run_one(c, now))
        st[c["key"]] = dict(res, name=c["name"])
        ran.append(c["name"])
        if res["status"] in ("fail", "error"):
            failed.append(f"{c['name']}: {res['detail']}")

    _save(st)
    print(f"checks: ran={len(ran)} failed={len(failed)}")
    for f in failed:
        print(f"  🔴 {f}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
