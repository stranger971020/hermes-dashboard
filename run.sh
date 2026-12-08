#!/bin/bash
# run.sh — 刷新看板：collect → render → 入 vault(跨设备) → 提交
set -uo pipefail
DIR="$HOME/projects/hermes-dashboard"
VAULT="$HOME/Documents/Obsidian Vault/dashboard"
MIRROR="$HOME/hermes-agent/data/vault_mirror/dashboard"
PY=/Users/jren/miniforge3/bin/python3
TS="[$(date '+%F %T')]"

FORCE=""; [ "${1:-}" = "--force" ] && FORCE=1
PY=/Users/jren/miniforge3/bin/python3

# ── 0) 中枢检查（内部按到期规则调度；替代 4 个独立检查 cron）──
CHK=$($PY "$HOME/projects/hermes-dashboard/checks.py" --due 2>&1); CHK_RC=$?
echo "$TS $CHK" >> "$HOME/.hermes/logs/hub_checks.log"
# 无论成功失败都调用 --checks-alert：
#   失败 → 发给状态机（冷却/每日上限）；成功 → 销账 hub: 告警（自动 resolved）。
# 原逻辑只在 rc!=0 时调用，恢复后永远不销账，下次再坏会被冷却误抑制（2026-11-26 P0 闭环）。
$PY "$HOME/.hermes/scripts/dashboard_push.py" --checks-alert >/dev/null 2>&1 || true

# ── 指纹守卫：任务/回执/cron/检查结果 无变化则直接退出 ──
FP=$($PY - <<'PYEOF'
import os, hashlib, subprocess
H = os.path.expanduser("~"); h = hashlib.md5()
for sub in ["Documents/Obsidian Vault/tasks", "Documents/Obsidian Vault/responses"]:
    d = os.path.join(H, sub)
    try: ents = sorted(os.listdir(d))
    except Exception: ents = []
    h.update(",".join(ents).encode())
    for f in ents:
        try: h.update(str(int(os.path.getmtime(os.path.join(d, f)))).encode())
        except Exception: pass
try: h.update(str(int(os.path.getmtime(os.path.join(H, ".hermes/cron/jobs.json")))).encode())
except Exception: pass
try: h.update(str(int(os.path.getmtime(os.path.join(H, ".hermes/state/hub_checks.json")))).encode())
except Exception: pass
try: h.update(str(int(os.path.getmtime(os.path.join(H, "Documents/Obsidian Vault/logs/skill-changelog.md")))).encode())
except Exception: pass
try: h.update(str(int(os.path.getmtime(os.path.join(H, ".hermes/config.yaml")))).encode())
except Exception: pass
try: h.update(str(int(os.path.getmtime(os.path.join(H, ".hermes/state/backlog.json")))).encode())
except Exception: pass
try: h.update(subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout.encode())
except Exception: pass
print(h.hexdigest())
PYEOF
)
STATE="$DIR/state.json"
PREV=$($PY -c "import json;print(json.load(open('$STATE')).get('fp',''))" 2>/dev/null || echo "")
if [ -z "$FORCE" ] && [ "$FP" = "$PREV" ]; then
  echo "$TS no change (fp=${FP:0:8})"; exit 0
fi

cd "$DIR" || exit 1
$PY collect.py >/dev/null 2>&1 || { echo "$TS ERROR: collect 失败"; exit 1; }
$PY render.py --public  >/dev/null 2>&1 || { echo "$TS ERROR: render(public) 失败"; exit 1; }
$PY render.py --private >/dev/null 2>&1 || { echo "$TS ERROR: render(private) 失败"; exit 1; }

# 1) 写入 vault + mirror（跨设备；完整版只进 vault，不进公开仓）
#    ⚠️ 必须用 $PY 拷：cron 子进程里 /bin/bash 读 ~/Documents 被 TCC 拒绝（Operation not permitted），
#    原先的 `cp` 一直静默失败 → vault/dashboard 自 2026-10-11 起从未更新（审计 TASK-20261013-001）。
$PY - "$VAULT" "$MIRROR" "$DIR" <<'PYEOF'
import os, shutil, sys
vault, mirror, src = sys.argv[1], sys.argv[2], sys.argv[3]
for d in (vault, mirror):
    os.makedirs(d, exist_ok=True)
for name in ("data.json", "lookup.json", "index.html", "index-private.html"):
    s = os.path.join(src, name)
    if not os.path.exists(s):
        print(f"ERROR: 缺少 {s}"); sys.exit(1)
    shutil.copy2(s, os.path.join(vault, name))
for name in ("index.html", "index-private.html"):
    shutil.copy2(os.path.join(src, name), os.path.join(mirror, name))
ok = os.path.getsize(os.path.join(vault, "index.html")) == os.path.getsize(os.path.join(src, "index.html"))
print(f"{'vault copy: OK' if ok else 'ERROR: vault 拷贝后大小不符'} -> {vault}")
sys.exit(0 if ok else 1)
PYEOF
COPY_RC=$?
[ "$COPY_RC" -ne 0 ] && echo "$TS WARN: vault/mirror 拷贝失败（TCC？）"

# 2) 提交到看板仓库（有变化才提交）
git add -A
if git diff --cached --quiet; then
  echo "$TS no changes"
else
  git commit -q -m "dashboard: $(date '+%F %T')" || true
  # 2026-12-08 Claude: cron 进程不在 GUI 会话里，读不到登录钥匙串（实测 security/gh/
  # credential-fill 全失败）→ 认证类 push 在本会话必然失败。有凭据才推，否则交给
  # GUI 会话的 com.jren.git-push agent（13/17 分钟的日志会显示跳过，不算故障）。
  # 同时不再吞 stderr：12-05~12-08 期间这里只打「push 失败」，真实原因看不见。
  if printf 'protocol=https\nhost=github.com\n\n' | GIT_TERMINAL_PROMPT=0 git credential fill 2>/dev/null | grep -q '^password='; then
    if PUSH_ERR=$(git push -q origin main 2>&1); then echo "$TS OK pushed $(git rev-parse --short HEAD)"
    else echo "$TS WARN: push 失败（看板已在本地/vault，不影响查看）: $(printf '%s' "$PUSH_ERR" | tail -1 | cut -c1-160)"; fi
  else
    echo "$TS push 跳过（本会话取不到凭据），交给 com.jren.git-push"
  fi
fi

# 3) 记录指纹（仅在成功刷新后）
echo "{\"fp\":\"$FP\",\"at\":\"$(date '+%F %T')\"}" > "$STATE"
