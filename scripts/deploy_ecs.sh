#!/usr/bin/env bash
# 宏视 ECS 的一键发布（跑在 Git bash 里，PowerShell 只负责起它）
#
# 为什么要有这个脚本：11-30 那次 H5 的修复我发到本机、也在本机验过，但发布包只打了
# app/，deliverables/ 下那份还停在旧构建号 —— 客户在服务器上看到的还是老页面，
# 我这边已经报过「解决了」。这不是判断错，是**发布范围靠人记**。所以把「带哪几样」
# 和「发完逐样回读什么」写死在这里，每次发布都必须过这三格。
#
# 发三样（PARTS）：
#   app/                                代码，含管理台构建产物 app/static/web
#   scripts/                            服务器上要手工跑的核对脚本
#   deliverables/AI值守-H5设置界面模拟   APP 侧那份 H5，同源挂在 /h5
# 不动：app/uploads/（客户图件）、app/data/（任务库）、app/blobs/、.env（密钥）
#
# 用法（在项目根）：
#   bash scripts/deploy_ecs.sh --status     # 只比对三样，不动任何东西
#   bash scripts/deploy_ecs.sh --dry-run    # 说清要做什么，不真做
#   bash scripts/deploy_ecs.sh              # 快照 → 打包 → 覆盖 → 重启 → 逐样回读
#   bash scripts/deploy_ecs.sh --keep 3     # 服务器上留几份回滚点
#   bash scripts/deploy_ecs.sh --no-smoke   # 跳过发布后那一句真请求（默认要打）
#
# 为什么不用 PowerShell 直接拼 ssh 命令：PowerShell 把带引号的字符串当参数交给
# ssh.exe 时会吞掉内层双引号，远端 bash 就在 K=$(grep ...) 那种行上报
# `syntax error near unexpected token '('`；中文目录名还会被 ANSI 码页转成问号。
# 走 stdin 喂 bash -s + 需要引号的 Python 一律 base64，两件事一次性绕开。
set -uo pipefail

HOST="root@8.136.226.220"
REMOTE="/opt/hongshiai"
KEY="${USERPROFILE:-$HOME}"
KEY="$KEY/.ssh/hongshiai_ecs"
SSH="/c/Program Files/Git/usr/bin/ssh.exe"
[ -x "$SSH" ] || SSH="ssh"
H5_REL="deliverables/AI值守-H5设置界面模拟"
PARTS=("app" "scripts" "$H5_REL")
# 远端 app/ 下这些是运行期数据，覆盖发布必须原地保回来
KEEP=("uploads" "data" "blobs")

MODE="deploy"; KEEP_N=2; ALLOW_DIRTY=0; NO_SMOKE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --status) MODE="status" ;;
    --dry-run) MODE="dry" ;;
    --allow-dirty) ALLOW_DIRTY=1 ;;
    --no-smoke) NO_SMOKE=1 ;;
    --keep) KEEP_N="${2:-2}"; shift ;;
    *) echo "未知参数：$1"; exit 2 ;;
  esac
  shift
done

cd "$(dirname "$0")/.." || exit 1
ROOT_WIN="$(pwd -W 2>/dev/null || pwd)"
PY_LOCAL=".venv/Scripts/python.exe"
PKG="logs/ecs_release.tgz"

# --- 发布只发已提交的内容 ------------------------------------------------------
# 打包是从磁盘取的，所以「磁盘上有、仓库里没有」的那一份会跟着上台：12-08 就这么把
# 另一路正在写的 297 行发到了 ECS，结果台上跑的代码在仓库里找不到对应提交，回滚点也混着
# 这一份。现在默认拦住：要先提交（或明确知道自己为什么要带未提交改动，用 --allow-dirty）。
dirty="$(git status --porcelain -- app scripts "$H5_REL" 2>/dev/null \
         | grep -vE "app/data/tasks\.db|app/static/web/assets/.*\.js$" || true)"
if [ -n "$dirty" ] && [ "$MODE" != "status" ]; then
  echo "[deploy] 工作树里有未提交的发布内容，先提交再发（真要带就加 --allow-dirty）："
  echo "$dirty" | sed 's/^/    /'
  [ "$ALLOW_DIRTY" = "1" ] || exit 3
  echo "[deploy] --allow-dirty：这批未提交改动会一起上台，仓库里没有对应提交"
fi

# --- 远端探针：只回内容标记，密钥一个字符都不落到本机 ---------------------------
PROBE_PY='
import inspect, sys
sys.path.insert(0, "/opt/hongshiai/app")
from api.recognize import AlarmConfig
from flows import FLOW_REGISTRY
from flows.alarm_recognize import steps
fields = set(FLOW_REGISTRY["alarm_recognize"]["output"]["fields"])
need = {"watch_targets", "standard_events", "custom_events", "measured_size"}
missing = sorted(need - fields)
try:
    AlarmConfig.model_validate({
        "regions": [{"name": "店门口", "bbox": [0.0, 0.2, 0.5, 0.6]}],
        "focus_events": [{"label": "人员出现", "regions": ["店门口"]}]})
    obj = True
except Exception:
    obj = False
print("fields_ok=%s object_rules_ok=%s pixel_bbox_ok=%s missing=%s"
      % (not missing, obj, "pixel_bbox" in inspect.getsource(steps), missing))
'
PROBE_B64="$(printf '%s' "$PROBE_PY" | base64 -w0)"

remote_probe() {
  sed "s|@B6@|$PROBE_B64|" <<'TPL'
echo "SERVICE $(systemctl is-active hongshiai 2>/dev/null)"
echo "CODE_LIVE $(curl -s -m 10 -H "X-API-Key: $(grep -E '^API_KEY' /opt/hongshiai/.env | head -1 | cut -d= -f2- | tr -d "\"' ")" http://127.0.0.1:8000/api/admin/health 2>/dev/null | /opt/hongshiai/venv/bin/python3 -c 'import sys,json;c=json.load(sys.stdin)["data"]["code"];print(c["stamp"],c["files"])' 2>/dev/null)"
echo "DISK_CODE $(/opt/hongshiai/venv/bin/python3 -c 'import sys;sys.path.insert(0,"/opt/hongshiai/app");from common import code_stamp;c=code_stamp.compute();print(c["stamp"],c["files"])' 2>/dev/null)"
echo "H5 $(grep -o 'const BUILD = \"[^\"]*\"' /opt/hongshiai/deliverables/*H5*/index.html 2>/dev/null | head -1)"
echo "H5SHA $(sha1sum /opt/hongshiai/deliverables/*H5*/index.html 2>/dev/null | cut -c1-12)"
echo "@B6@" | base64 -d | /opt/hongshiai/venv/bin/python3 2>&1 | tail -1 | sed 's/^/CONTRACT /'
TPL
}

remote_run() { remote_probe | "$SSH" -i "$KEY" -o BatchMode=yes -o ConnectTimeout=12 "$HOST" bash -s 2>&1; }

local_state() {
  export NO_PROXY= no_proxy=
  LOCAL_CODE="$("$PY_LOCAL" -c "import sys;sys.path.insert(0,r'$ROOT_WIN/app')
from common import code_stamp;c=code_stamp.compute();print(c['stamp'],c['files'])" 2>&1 | tail -1)"
  LOCAL_H5="$(grep -o 'const BUILD = "[^"]*"' "$H5_REL/index.html" | head -1)"
  LOCAL_H5SHA="$(sha1sum "$H5_REL/index.html" 2>/dev/null | cut -c1-12)"
}

report() {
  local r="$1"
  local svc live disk h5 h5sha contract
  svc="$(grep '^SERVICE ' <<<"$r" | cut -d' ' -f2)"
  live="$(grep '^CODE_LIVE ' <<<"$r" | cut -d' ' -f2-)"
  disk="$(grep '^DISK_CODE ' <<<"$r" | cut -d' ' -f2-)"
  h5="$(grep '^H5 ' <<<"$r" | cut -d' ' -f2-)"
  h5sha="$(grep '^H5SHA ' <<<"$r" | cut -d' ' -f2-)"
  contract="$(grep '^CONTRACT ' <<<"$r" | cut -d' ' -f2-)"
  printf '  代码   本机 %s\n' "$LOCAL_CODE"
  printf '         磁盘 %s\n' "$disk"
  printf '         进程 %s（服务 %s）\n' "${live:-取不到}" "${svc:-unknown}"
  printf '  H5     本机 %s %s | 远端 %s %s\n' "${LOCAL_H5SHA:-取不到}" "$LOCAL_H5" "${h5sha:-取不到}" "${h5:-（文件不在）}"
  printf '  契约   %s\n' "$contract"
  GAP=""
  [ "${live%% *}" = "${LOCAL_CODE%% *}" ] || GAP="$GAP 代码指纹（进程）"
  [ "${disk%% *}" = "${LOCAL_CODE%% *}" ] || GAP="$GAP 代码指纹（磁盘）"
  # 比字节而不是只比那个构建号：H5 改了内容却忘写新号，光看号会以为已经发过去了
  [ -n "$LOCAL_H5SHA" ] && [ "$h5sha" = "$LOCAL_H5SHA" ] || GAP="$GAP H5 文件内容"
  case "$contract" in *"fields_ok=True object_rules_ok=True pixel_bbox_ok=True"*) ;; *) GAP="$GAP 契约字段" ;; esac
  # 第四格：对客稿里写着「代码口径 XXXX」那枚号。它跟着每次发布都要换，
  # 而这一步以前全靠人记得去改 —— 12-02 一天就漏了两次，客户照稿子核对会发现我们连
  # 自己发的版本都对不上。
  # **只提示、不判失败**：那两份稿子按 12-02 的口径根本不上服务器（发布包只有 app +
  # scripts + H5 那一份），所以这里对不上是常态，把它算成「没发对」会让每次发布都红一次，
  # 而真正的失败混在里面就没人看了。
  docbad=""
  for d in "$ROOT_WIN/deliverables/AI值守-接口文档-1201.html" \
           "$ROOT_WIN/deliverables/AI值守-已实现功能说明与待确认清单-1129.html"; do
    [ -f "$d" ] || continue
    found="$(grep -oE '(代码口径|三处都是|对应服务版本).{0,40}' "$d" \
             | grep -oE '[0-9a-f]{12}' | sort -u)"
    [ -n "$found" ] || continue
    # 比的是**台上在跑的那一版**（磁盘），不是本机工作树：--status 时工作树常常已经
    # 领先（下一个提交还没发），拿本机比就会一直亮"稿子没跟上"，而稿子其实是对的
    [ "$found" = "${disk%% *}" ] || docbad="$docbad $(basename "$d")"
  done
  if [ -z "$GAP" ]; then
    printf '  => 三样全部对上\n'
  else
    printf '  => 不一致：%s\n' "$GAP"
  fi
  [ -z "$docbad" ] || printf '  提示：对客稿里那枚「代码口径」还没跟上这次发布（%s）\n' "$docbad"
}

local_state
echo "[deploy] 目标 $HOST  远端 $REMOTE  本机 $ROOT_WIN"
R="$(remote_run)"
if ! grep -q '^SERVICE ' <<<"$R"; then
  echo "[deploy] 连不上服务器或探针没跑成，原始输出："; echo "$R"; exit 1
fi
echo "[deploy] 发布前"; report "$R"

case "$MODE" in
  status) exit 0 ;;
  dry)
    echo
    echo "[deploy] --dry-run 将执行：快照 app+$H5_REL → 打包 ${PARTS[*]}（排除运行期数据）→ app 换名保数据再解开 → systemctl restart hongshiai → 再比上面三行 → 只留 $KEEP_N 份回滚点"
    exit 0 ;;
esac

TAG="$(date +%Y%m%d-%H%M%S)"
echo
echo "[deploy] 1/6 快照"
"$SSH" -i "$KEY" -o BatchMode=yes "$HOST" \
  "tar -czf $REMOTE/rollback-$TAG.tgz -C $REMOTE app $H5_REL 2>/dev/null; du -h $REMOTE/rollback-$TAG.tgz | cut -f1" 2>&1 |
  sed "s|^|  rollback-$TAG.tgz |"

echo "[deploy] 2/6 打包"
[ -d logs ] || mkdir logs
rm -f "$PKG"
tar -czf "$PKG" --exclude=__pycache__ --exclude=.pytest_cache --exclude=uploads --exclude=data --exclude=blobs \
    --exclude=logs --exclude=tmp --exclude=workspaces --exclude=.env "${PARTS[@]}" || { echo "  打包失败"; exit 1; }
printf '  %s 字节（%s）\n' "$(wc -c <"$PKG" | tr -d " ")" "${PARTS[*]}"

echo "[deploy] 3/6 覆盖（保 uploads/data/blobs）"
{ "scp" -q -i "$KEY" -o BatchMode=yes "$PKG" "$HOST:/tmp/ecs_release.tgz" || { echo "  scp 失败"; exit 1; }
  "$SSH" -i "$KEY" -o BatchMode=yes "$HOST" bash -s <<TPL
set -e
cd $REMOTE
mkdir -p keep-$TAG
for d in ${KEEP[*]}; do [ -d "app/\$d" ] && cp -a "app/\$d" "keep-$TAG/\$d"; done
rm -rf app-old-$TAG
mv app app-old-$TAG
tar -xzf /tmp/ecs_release.tgz -C $REMOTE && rm -f /tmp/ecs_release.tgz
mkdir -p app
for d in ${KEEP[*]}; do [ -d "keep-$TAG/\$d" ] && cp -a "keep-$TAG/\$d" "app/\$d"; done
rm -rf keep-$TAG
echo "  app 已换新版，旧版在 app-old-$TAG"
TPL
} 2>&1 | sed 's/^/  /'
# 整段在管道里跑，子 shell 里的 exit 传不出来，所以这里按首段退出码判
[ "${PIPESTATUS[0]}" = "0" ] || { echo "  覆盖这步失败，服务器还是旧版"; exit 1; }

echo "[deploy] 4/6 重启"
"$SSH" -i "$KEY" -o BatchMode=yes "$HOST" \
  "systemctl restart hongshiai && sleep 8 && systemctl is-active hongshiai" 2>&1 | sed 's/^/  服务 /'
# 回读前**等到服务报得出号为止**：12-13 那次发布其实成功了，但这一段只 sleep 3 秒就读，
# 服务还在启动，磁盘与进程都读成空 → 脚本报「没发对」，白紧张一场（还差点触发回滚）。
for i in 1 2 3 4 5 6 7 8 9 10; do
  sleep 4
  R2="$(remote_run)"
  [ -n "$(grep '^CODE_LIVE ' <<<"$R2" | cut -d' ' -f2)" ] && \
    [ -n "$(grep '^DISK_CODE ' <<<"$R2" | cut -d' ' -f2)" ] && break
done

echo "[deploy] 5/6 逐样回读"
report "$R2"

# 6/6 冒烟：机器上真打一句。三行指纹全对上、服务也 active，仍可能每一句都在失败 ——
# 12-11 那次把 `core.CONFIRMED_KINDS` 这个拼错发上台就是这样：健康检查 200、指纹一致，
# 配置链路 100% 失败（任务态 failed）。只有真打一句才拦得住。
if [ "$MODE" = "deploy" ] && [ "$NO_SMOKE" != "1" ]; then
  echo "[deploy] 6/6 冒烟：机器上真打一句"
  "$SSH" -i "$KEY" -o BatchMode=yes "$HOST" 'sh -s' > /tmp/ecs_smoke.out 2>&1 <<'SMOKE'
cd /opt/hongshiai || exit 1
K=$(grep '^API_KEY' .env | cut -d= -f2- | tr -d "\"' ")
# 会话号每次发布换一个新的：固定号会一直往同一轮会话里灌，发到第四五轮就撞上
# 「聊到第 N 轮还是没把握设成规则」那条收口 —— 12-13 台上代码正常，却被判成冒烟没过。
curl -s -m 120 -X POST http://127.0.0.1:8000/api/ai/intent \
  -H "Content-Type: application/json" -H "X-API-Key: $K" \
  -d "{\"message\":\"门口有人出现提醒我\",\"wait_secs\":90,\"session_id\":\"deploy-smoke-$(date +%s)\"}" \
  | /opt/hongshiai/venv/bin/python -c 'import json,sys
d=json.load(sys.stdin); x=d.get("data") or {}
code, st = d.get("code"), x.get("status")
print("code=%s status=%s focus=%s 用了%sms" % (code, st, (x.get("config") or {}).get("focus_events"), x.get("elapsed_ms")))
sys.exit(0 if code == "SUCCESS" and st in ("clarify", "pending_confirm", "saved", "running") else 1)'
SMOKE
  SMOKE_RC=$?
  sed 's/^/  /' /tmp/ecs_smoke.out
  if [ "$SMOKE_RC" != "0" ]; then
    echo "[deploy] 冒烟没过：台上服务活着，但这一句没答对 —— 别收工，回滚或修完再发"
    rm -f "$PKG" /tmp/ecs_smoke.out
    exit 1
  fi
  echo "  冒烟过"
  rm -f /tmp/ecs_smoke.out
fi

"$SSH" -i "$KEY" -o BatchMode=yes "$HOST" \
  "ls -1t $REMOTE/rollback-*.tgz 2>/dev/null | tail -n +$((KEEP_N + 1)) | xargs -r rm -f; \
   ls -1t -d $REMOTE/app-old-* 2>/dev/null | tail -n +$((KEEP_N + 1)) | xargs -r rm -rf; \
   echo -n '  回滚点 ' ; ls -1 $REMOTE/rollback-*.tgz 2>/dev/null | wc -l ; echo -n ' 份'" 2>&1
rm -f "$PKG"

if [ -n "$GAP" ]; then
  echo "[deploy] 没发对：$GAP —— 回滚用 bash scripts/deploy_ecs.sh --status 看三样各是什么"
  exit 1
fi
echo "[deploy] 发布完成"
