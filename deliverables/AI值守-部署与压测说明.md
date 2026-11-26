# AI 值守 · 部署与压测说明

口径基线：本文所有路径、接口名、配置项、数字都从仓库当前代码现读，代码指纹
`7a98886b87e6`（91 个文件，2026-11-11 量）。压测数字的测量环境与读数边界写在第十一节，
搬去客户环境之前请先看完那一节的「这一组数字能说明什么」。

随本文一起交付的另外两份产物：仓库根的 `.env.example`（配置项样例）、
`deliverables/AI值守-数据结构.sql`（建表语句，由映射类现算）。这两份都不是手抄的，改代码后
重新生成即可（命令在第四、五节）。

接口文档（OpenAPI）不再在仓库里放一份：2026-11-22 起它只在要交付的那一刻现生成
（`python scripts/export_openapi.py`）。留一份在仓库里它就会跟着代码过期，而一份过期的
接口文档比没有更危险 —— 客户拿它生成客户端，多出来的路径、少掉的字段都会当成契约。

---

## 一、这套东西跑起来是什么样

一个 Python 进程对外提供下面这几层入口，默认监听 `0.0.0.0:8000`：

| 入口 | 用途 | 鉴权 |
| --- | --- | --- |
| `/api/ai/*` | 业务面：提交任务、查任务、SSE 订阅、取消/续跑 | 租户密钥或全局 `X-API-Key` |
| `/api/tenant/*` | 租户面：我的用量、我的任务，每个查询都钉死调用方自己那家 | 租户密钥（`qk-` 开头） |
| `/api/flow/*` | 编排台：流程清单、节点段、提示词与参数配置、运行源码重载 | 全局密钥，且租户密钥被明令拒绝 |
| `/api/admin/*` | 后台：设置中心、报表、任务列表、清理、租户与密钥、模型清单 | 全局密钥 + 后台口令换 token |
| `/web` | 前端（Vite 构建产物，由本服务托管，同源免跨域） | 走上面这几套接口 |
| `/healthz` | 部署侧探活，只回 `{"status":"ok"}` | 无（这一格故意不设凭证，但它不含版本、组件、路径等任何信息） |

**入口面是白名单，不是黑名单**（11-19 加，`app/api/_surface.py`）：只有上面这几组前缀进得来，
其余路径在中间件这一层直接 404。这一条堵的是上游 `create_app` 顺带挂出来的那二十多个开发期端点
（`/agent/`、`/credential/`、`/sessions/`、`/chat/`、`/schedule/`、`/skill`、`/model/`、`/hub/*`、
`/health`、`/docs`、`/redoc`、`/openapi.json`）—— 它们靠客户端自声明的 `x-user-id` 认身份，
`/credential/` 还明文回显大模型 Key；我们的前端和两个对客接口一处都不引用它们。
公网实测：那 13 条全部 404，`/web/` 200、`/api/flow/list` 带钥匙 200 / 不带 401。
探活请用 `/healthz`，别再用上游那个 `/health`（它会报应用版本和 12 个内部组件状态）。

后台口令那一侧同时补了两条：连续 10 次失败锁 15 分钟（回 429 带 `Retry-After`，实测第 11 次命中），
以及 PBKDF2 校验从事件循环里挪进线程（原来单次 37~600ms 是占着循环算的，几个人同时输错就拖住整台服务）。
`GET /api/admin/session` 不再对匿名调用回答「口令设过没有」，那一格改成带对钥匙或已登录才给。
跨域默认**不加** CORS 中间件（管理台是同源托管），要跨域请设 `CORS_ALLOW_ORIGINS` 显式列来源。

**一家多把 API Key（11-19 加）**：认钥匙只读新表 `flow_tenant_keys`（一行一把，带用途说明、独立停用、独立记最近使用）。动机是「给 OA 一把、给报表一把、给外包联调一把」在单钥匙模型下做不到——共用一把时怀疑泄露只能整家轮换，两边同时打断；再开一家租户则账单和归属都失真。语义定死三条：**轮换 = 这家所有旧钥匙一起停用**（保住老版「旧钥匙当场认不出来」的意图）；**停用一把不影响别把**；**行不删**，老任务的归属和账单要一直查得到。`flow_tenants.key_hash/key_hint` 降级为遗留镜像（列是 NOT NULL + 唯一索引，开发库账号缺 ALTER，删列要等 DMS 窗口），读路径一条都不剩，所以镜像漂了也不影响鉴权。

**两种登录身份（11-19 加）**：后台口令那扇门现在认两种人，登录页多一格「租户」——不填就是超级管理员（全局口令），填了（租户 ID 或名称都行）就是那家的管理员，用「设置 → 租户与密钥」里给这家设的管理口令登。

| 能做什么 | 超级管理员 | 租户管理员 |
| --- | --- | --- |
| 菜单 | 全部六格 | 只有「任务运维中心」 |
| 任务列表 / 详情 / 概览 | 全部 | 只看这一家；`tenant` 参数由服务端覆盖，传什么都不算 |
| 钥匙管理（一家多把：列 / 发一把 / 停一把） | 可 | **403**（只能看自己的任务，管不了钥匙） |
| 流程清单 | 全部 | 只有这家**跑过的**流程 |
| 编排台（DAG、提示词正文、参数、步骤源码、热重载） | 可 | **403** |
| 设置中心 / 租户与密钥 / 模型清单 / 保留窗口清理 / 健康检查 / 会话管理 / 全局口令 | 可 | **403** |
| 回调重投、删除任务 | 可 | **403**（本期只读） |

收权在服务端（`api/_auth.require_superadmin` 管写口、`reject_tenant_admin` 管只读口），前端菜单只是照 `role` 画——直接敲 `#/settings` 或 curl 一样 403。只读那批故意不要求登录：`scripts/restart.ps1` 靠 `/api/admin/health` 的 `code.stamp` 判重启成功，改成要会话会把那条自动化一起改坏。重置某家的管理口令会**当场撤销这家所有登录会话**。

仓库里还有一层 `app/mcp_server/`（把 PIA 三条能力反向发布成 MCP 工具），本部署**不挂载**：
对客只有上面这几张口，宏视侧没有 MCP 客户端。代码、30 例测线、三条 PIA 流程本体与历史任务都保留，
`/mcp` 在服务上不可达（实测 `main.app` 的路由表里没有它，中间件链里也没有那条路径改写）。

进程内常驻三组协程：worker 池（认领并执行任务，默认并发 3）、sweeper（每 30 秒回收过期
租约，每 20 轮按保留窗口清一次历史数据）、回调投递器（每 2 秒扫一轮到期 outbox 行）。这三组只在
`FLOW_RUNTIME=on` 时启动；关掉就退回「接口里直接执行流程」的老语义，灰度和排障用。

任务的唯一真相在 MySQL 的 `flow_tasks` / `flow_task_steps` / `flow_task_events` 三张表里，
进程可以随时 kill：被 kill 掉的任务最多等一个租约时长（默认 120 秒）被 sweeper 判成孤儿
重排，不会丢。

## 二、环境与依赖

| 项 | 要求 | 本机实测值 |
| --- | --- | --- |
| Python | ≥ 3.11（`pyproject.toml` 的 `requires-python`） | 3.13.14 |
| 数据库 | MySQL 8（阿里云 RDS 兼容），连接串里钉了 `charset=utf8mb4` | RDS `demo_dev_gp`，`SELECT VERSION()` = `8.0.28` |
| 可选 | Redis 6+（MySQL 未配置时作为主存储回退，见 `app/main.py:52`） | 本机配了 MySQL，这条回退路没走过 |
| 构建前端 | Node 18 以上 | v24.22.1 |
| 模型侧 | 一把 DashScope 兼容模式的 API Key，文本/视觉/ASR 三路共用 | — |

装依赖（仓库根执行，Windows 用 `.venv\Scripts\pip`）：

```bash
python -m venv .venv
.venv/Scripts/pip install -e ".[service,storage,sql,rag,vdb-qdrant]"
.venv/Scripts/pip install aiomysql
```

`service` 给 fastapi/uvicorn/apscheduler，`storage`+`sql` 给 redis 与 SQLAlchemy async +
alembic，`rag` 给 pypdf/python-docx/openpyxl（PIA 材料解析要读 DOCX、PDF、表格），
`vdb-qdrant` 是入口 `app/main.py` 在模块级 import 到的 `QdrantStore` 所需。异步 MySQL
驱动 `aiomysql` 上游刻意留给使用方自选，必须自己装。

**这一条命令我没在干净虚拟环境里复跑过。** 本机 `.venv` 是上游开发用的大组合，包比上面
这条装出来的多。部署当天起服务能过 lifespan（日志出现 `[runtime] 就绪`）就说明依赖齐了；
缺包会在导入阶段直接报 `ModuleNotFoundError`，报错里就是缺的那个名字。

驱动版本有一个已知坑必须知道：`PyMySQL 1.2.x` 把 bytes 绑定参数的转义别名换成了字符串，
`aiomysql` 仍按老签名调用，任何写 bytes 的语句都会炸（步骤正文存的就是 gzip 字节，等于
每次步骤写入都炸）。`app/common/task_db.py` 在启动时把这个转义补回来了，日志里能看到
`[task_db] 已补上 aiomysql 的 bytes 转义`。所以**不要把 PyMySQL 降到 1.1 以下或升到不带
这个别名的版本后就不管了** —— 判据是那行日志有没有出现，出现 = 补过了。

## 三、配置：`.env` 与设置中心怎么分工

读取顺序是**设置中心（库里热配置）> 本文件（启动环境）> 代码兜底**。所以 `.env` 只提供
启动初值，服务起来之后大部分项在后台「设置」里改，最迟 5 秒生效（`_auth` 那层有 5 秒 TTL
缓存），不用重启。

```bash
copy .env.example .env    # 然后把尖括号里的占位值换成真值
```

`.env` 已被 `.gitignore` 忽略。值里含 `@ : / # % &` 时整段加引号；数据库口令不需要手工做
URL 编码，代码里已用 `quote_plus` 处理。

必须在交付环境上设起来的三项，留空任何一项都会留下一个不该留的缺口 —— 前两项是安全缺口，
第三项是容量与可靠性缺口：

| 项 | 留空的后果 |
| --- | --- |
| `API_KEY` | 鉴权直通，全部接口匿名可打。只能存在于开发机 |
| `CALLBACK_SIGN_SECRET` | 回调不签名，宏视侧无法验签，也就无法防重放 |
| `DB_ENABLED` + 五个 `DB_*` | 任务三张表落到本地 SQLite 文件（`data/tasks.db`）：单机自测能跑，并发写会 `database is locked`（见第十二节那一行）；会话主存储同时回退 `localhost:6379` 的 Redis |

后台不再有「口令」这一项配置：`.env` 里的 `ADMIN_PASSCODE` / `ADMIN_USERNAME` 两项已经删掉，
2026-11-22 起它们既不是运行期配置、也不再由启动读取。全新库的入口在界面上 —— 第一次打开
`/web` 时登录页那两格就是第一个超级管理员账号（默认名字 `admin`），这一步要带上面那把
`API_KEY`，因为此刻还没有任何凭证可验。此后密码只存在 `flow_login_accounts.passcode_hash`
一行一个，PBKDF2 加盐哈希、不可回读；改密码在「设置 → 登录账号」，忘了密码的出口是
`python scripts/reset_passcode.py --set <新密码>`（要数据库凭证，可用 `--username` 指定改谁），
它会连带撤销全部登录会话。一次登录的有效期由 `SESSION_TTL_SECS` 控制，默认 28800 秒（8 小时）。

登录形状是「登录名 + 密码」两格，超管和各家的管理员都在同一张账号表里：一家租户可以有多个
登录名，各自独立密码，停掉某一个只踢那一个人的设备。租户门户（`/web/#/portal`）用的也是这一
套账号，不再要求客户粘 `qk-` 密钥；那把密钥回到机器调用那一面，发放和轮换照旧在
「设置 → 租户与密钥」。

功能位（11-22）：某一格控制台界面开不给某一家，存在 `flow_tenants.capabilities` 一列上，
逗号分隔（``sim`` = AI 值守模拟）。只有超管能在「设置 → 租户与密钥」那一行勾，勾上的瞬间
生效（这一列不进缓存，每次请求现读）。两条边界要写清：

- **只约束人的登录会话，不约束 `qk-` 钥匙。** 钥匙那一路是已经写进对接文档、在客户生产代码
  里跑着的机器调用；拿一个界面开关去拦它，等于我方勾一下就把客户线上打挂。所以没开位的
  一家，它的 `qk-` 钥匙照样能调 `/api/ai/recognize`、`/api/ai/intent`。
- **开了这一格就是真花钱。** 模拟页那一屏真打大模型与视觉模型，起的任务按这家归属、
  计入这家的用量与门户账目；目前不设每日上限，收的是这一格开不开，不是条数。


租户密钥不是配置文件里的东西：在后台「设置 → 租户与密钥」里发，`qk-` 开头，一把对应一家；
携带方式和全局密钥相同（`X-API-Key` 头，或 `?api_key=` 查询串）。查询串那条是给
EventSource 留的兜底 —— 浏览器原生 SSE 不能自定义请求头。停用的那把钥匙不许降级成匿名
调用，会直接 401。

## 四、数据库准备

表结构不需要手工建：任务库启动时对映射类跑 `create_all`（`app/common/task_db.py:1022`，语义
是 `CREATE TABLE IF NOT EXISTS`），会话主存储同理走
`AsyncSQLAlchemyStorage(create_tables=True)`。但 `create_all` 只建表、不给已存在的表补列，
所以要人工执行 DDL 的场景只有一个 ——
**往映射类里加了列，而连接账号没有 `ALTER` 权限**。这时启动会抛
`common.task_db.SchemaBlocked`，缺列是致命的：带那一列的每条读写都报错，运维中心、门户、
提交任务一起 500。

排查与处置都用同一个脚本，它不执行 DDL、不写任何东西、不碰服务进程：

```bash
python scripts/schema_ddl.py            # 分「缺的列（不补起不来）」和「缺的索引（只是慢）」两块打印
python scripts/schema_ddl.py --quiet    # 只打语句，说明都不打，直接贴给有 DDL 权限的账号
python scripts/schema_ddl.py --full --out deliverables/AI值守-数据结构.sql   # 重导交付用的全量建表语句
```

`--full` 是从映射类现算「代码认定的结构长什么样」，不连库、不比对现状；`--full` 的产物才
是交付文档，缺列检查的那份是现状差异，两者别混用。

交付环境的账号建议直接给到 DDL 权限，把这条差异路径整个消掉；只给 DML 的话，每次版本
升级都可能撞一次 `SchemaBlocked`，而那次升级是停机窗口里的事。

开发库这台 2026-11-22 已经按这个口径换了服务账号，过程中实测确认了一件事，值得记下来：
`SHOW GRANTS` 显示 `ALL PRIVILEGES` 也不代表这个账号能改结构 —— 原来那把 `dl` 在**自己刚建
出来的表**上执行 `ALTER` 仍然回 `1142 ALTER command denied`，管控在 RDS 的账号体系那一层，
不在 MySQL 的权限表里；用更高权限的账号补一条 `GRANT ALTER ON <库>.*` 之后实测照旧被拒。
判断一个账号能不能补列，只能真跑一次 `ALTER`，不能读 `SHOW GRANTS`。

换过之后（`.env` 的 `DB_USER`/`DB_PASSWORD`，这一对只在开发库用）实测 `ALTER ADD COLUMN`、
`CREATE INDEX`、`MODIFY`、`DROP COLUMN` 全部通过，`_ensure_schema` 于是能在启动时自己把新列
补上，`SchemaBlocked` 那条停机路径在这台机器上消掉了。两件事跟着变：以后升级不再需要人工
贴 DDL；但服务账号拿到的是同实例多库的全权限，所以**交付环境不要照抄这一把**，请让 DBA 建
一个只在交付库上有 `CREATE/ALTER/INDEX/DROP` 的账号 —— 业务接口只读写自己的表，用不到跨库权限。

## 五、前端构建

前端只在改界面时需要重建，产物直接落到 `app/static/web`，由后端进程托管在 `/web`：

```bash
cd web
npm install
npm run build
```

静态文件是每次请求现读磁盘的，所以 `npm run build` 之后**不需要重启后端**：浏览器下一次
取 `index.html` 就会拿到指向新 hash 文件的那一版，而 `index.html` 带着 `no-cache` —— 这一
条是专门为「构建成功、界面还是旧的、刷一下干脆白屏」那类问题加的。要确认线上这一屏到底
是哪一版，判据是 `app/static/web/assets/` 下有没有多出带新 hash 的文件。开发期可以用
`npm run dev`（自带代理），那条路不进交付物。

接口文档同样来自代码，不来自正在跑的服务 —— 活进程可能停在旧提交上，而接口文档要能对上
源码。仓库里不留这一份（见第一节那段理由），交付前现生成到交付目录：

```bash
python scripts/export_openapi.py --out deliverables/openapi.json   # 不启服务、不连库
```

## 六、启动、重启、停止

入口是 `app/main.py`，`uvicorn.run("main:app", host="0.0.0.0", port=8000)`。端口就写在这个
调用里，要换端口有两种做法：改这一处，或者直接绕开 `__main__` 用
`python -m uvicorn main:app --host 0.0.0.0 --port 8000`（工作目录必须是 `app/`，模块名是
`main`）。

**Linux / 生产环境不要用 `python main.py` 起。** 那句 `reload=sys.platform != "win32"` 在
Linux 上是真的开了热重载：进程会盯着 `app/` 目录里的文件变更自己重启。开发机上这是便利，
在生产上等于「谁在服务器上碰了一个 .py，服务当场抖一次」。生产用显式命令：

```bash
cd /srv/agentscope/app
python -m uvicorn main:app --host 0.0.0.0 --port 8000
```

`--workers` 保持 1。要横向扩容走第八节的多实例，而不是 uvicorn 多 worker —— 后者每个进程
都会起一份 worker 池 + sweeper + 回调投递器，而 `/api/admin/health` 只看得到应答的那一个
进程：它报的并发、租约、node_id 都是那个进程的，多 worker 下你从这一屏数不出总共起了几份。

停机走 SIGTERM 就行。`FLOW_SHUTDOWN_DRAIN_SECS`（默认 10 秒）是给在跑任务留的等待窗口，
超时后主动让出租约，由其他节点接着跑，任务不会丢。

Windows 开发机上有一键重启脚本，它存在的原因是入口在 Windows 上刻意不开 reload（热重载会
退化成 SelectorEventLoop，内置工具起子进程的能力就没了），于是「改了 .py」和「服务在跑新
代码」变成两件事：

```powershell
.\scripts\restart.ps1              # 重启，等接口起来，回显代码指纹
.\scripts\restart.ps1 -Status      # 只看当前状态（PID / 命令行 / 代码指纹），不动进程
.\scripts\restart.ps1 -Port 8001   # 换端口
```

这个脚本有四处是踩过坑之后写死的，改它之前请读脚本里的注释：停进程前先核对命令行里带
不带 `main.py`（`:8000` 可能被别的服务占着，杀错一次的成本比多打一行字高）；查监听端口时
不按 `State=Listen` 过滤（2026-11-09 那次 State 是空的，加了过滤就漏停旧进程，新进程撞
10048 退出而旧进程照答 200，整条链看着像重启成功）；**重启成功的判据是「应答的这一版就是
仓库这一版」，不是「端口有人应答」**。

**第四处：起服务之前把环境里的代理变量摘掉。** 从编辑器 / agent 的 shell 里起服务时，那份
`HTTP_PROXY`、`HTTPS_PROXY` 指向的是本机一个带会话密钥的临时代理，服务继承了它，而
**代理活得比服务短**：会话一关，每一次模型调用都死在连接阶段，回出来是
`MODEL_CALL_FAILED`「请求未送达模型网关（ConnectError）: All connection attempts failed」——
2026-11-26 现场就是这样，同一句需求第二次打又好了，看着像网关在抽。现在脚本默认摘掉这几个变量并打印
一行说明；真需要代理的部署显式加 `-KeepProxy`，并把代理配到服务自己身上（systemd 的
`Environment=` 或容器 env），不要靠继承。同一条报错文案现在也会补一句「这个进程正走
HTTP_PROXY 指向的本机:59798 代理」，只报端口不报地址与凭证，一眼能分清是连不上网关还是连不上代理。

日志落在仓库根的 `logs/server.<时间戳>.out.log` / `.err.log`，脚本自己只保留最近 20 份。
不要把日志写进 `app/` —— 那是源码目录，躺几十个 .log 之后它们会被当成源码一起搜索、
review、打包。

## 七、放在反向代理后面

SSE 那一路（`/api/ai/tasks/{id}/stream`、`/api/flow/stream`）是唯一需要在代理上特殊处理的
地方。服务端已经把该发的头发了：`Cache-Control: no-cache`、`X-Accel-Buffering: no`
（Nginx 认这个头，会对这一路关掉响应缓冲）。代理侧还需要确认两件事：

```nginx
location /api/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_read_timeout 300s;     # 默认 60s：长连接会被代理先掐掉
    proxy_buffering off;         # 已由 X-Accel-Buffering 覆盖，显式配一遍更稳
}
```

`proxy_read_timeout` 是这里唯一真正会咬人的项。服务端在 SSE 上做了空闲心跳：连续 15 秒没
吐任何帧才补一记 `: ping`（`app/api/tasks.py:303` 的 `heartbeat_secs=15.0`，判据是
`idle >= heartbeat_secs`），所以链路上一直有字节在走，Nginx 那个 60 秒默认值平时够用。
问题出在中间层再叠一层缓冲的时候 —— 帧被攒住、字节到不了代理，就会出现「客户端 60 秒没
见到字节被代理掐掉，而服务端还以为对方在听，继续往这条已经没人收的流上推」。所以代理
超时和缓冲两项要一起配，只把超时放大到 300 秒而缓冲还开着，等于把发现问题时间往后推了
四分钟，现场更难复现。

断线重连是浏览器侧的活：`EventSource` 重连时带 `Last-Event-ID` 头，服务端按这个游标续推
（`after=-1` 时自动取头里的值，游标就是 `flow_task_events` 的自增 id）。这一路已由契约层
的 `test_stream_reconnect_resumes_from_cursor` 用 `after=` 游标验过（重连不重复推已看过的
步骤）；但第十一节的压测脚本是「每条订阅开一条新流、跑完换下一条」，不发 `Last-Event-ID`，
所以断线续推不在那组数字里 —— 要量它得另加一档。

## 八、多实例

同一套代码起多个进程、多台机器，指向同一个任务库，是被设计支持的：

- 认领任务靠 `claim_next(node_id, lease)` 的租约互斥，一个任务只会被一个 worker 拿走；
  `node_id` 是 `主机名:随机8位`，运维中心的任务列表能看到每条是谁在跑。
- 节点被 kill，最多 `FLOW_LEASE_SECS`（默认 120 秒）后 sweeper 判孤儿重排。
- 租约每隔一半时长续一次，所以「单步最长耗时 + 心跳间隔」必须小于租约时长，否则一个任务
  会被两个节点同时跑。改 `FLOW_WORKER_CONCURRENCY` 让单步变慢时，要同步看这一项。

要按容量算的是 QPS 而不是实例数：每个 worker 每轮（`FLOW_POLL_INTERVAL`，默认 0.5 秒）打
一次库，空闲也打。实例数 × 单实例 worker 数 × (1/轮询间隔) 就是任务表的空转查询量，乘上
开发机到 RDS 那 25 ms 一个来回，这笔账在内网和外网差一个数量级。

## 九、运行参数：改哪一项要重启

设置中心一共 56 项，分 9 组。46 项标着热生效（最迟 5 秒），**10 项必须重启才认**，它们是
「常驻协程在构造时就吃掉的参数」，改了不改进程等于没改。要重启的是这 10 项：

| 组 | 必须重启的项（默认值） |
| --- | --- |
| 执行 | `FLOW_WORKER_CONCURRENCY`(3)、`FLOW_LEASE_SECS`(120s)、`FLOW_POLL_INTERVAL`(0.5s)、`FLOW_PROGRESS_FLUSH`(0.25s)、`FLOW_SWEEP_INTERVAL`(30s)、`FLOW_SHUTDOWN_DRAIN_SECS`(10s)、`FLOW_RUNTIME`(on) |
| 回调 | `CALLBACK_TIMEOUT`(10s)、`CALLBACK_POLL_INTERVAL`(2.0s)、`CALLBACK_BATCH`(20 条) |

其余 46 项里，除了本节末那一个例外，都在页面上改完就生效，包括容易以为要重启的那几项：
模型档位（`DASHSCOPE_MODEL`、`DASHSCOPE_VL_MODEL`、`TAG_LLM_MODEL`、`PROMPT_PARSE_MODEL`）、
`API_KEY`、`CALLBACK_SIGN_SECRET`、重试退避表、存储阈值
（`FLOW_RESULT_INLINE_MAX` 8192 字节等三项）、保留窗口（事件 7 天 / 步骤正文 7 天 / 终态任务
30 天 —— sweeper 每轮先 `settings.load()` 再清理，所以这三个窗口是真热的）。

「AI值守」那一组五项都是热的，其中三项**默认不启用**，部署完要按现场口径填：
`ALARM_TIMEZONE`（留空 = 认 `captured_at` 自带的偏移；宏视统一给 UTC 就必须填设备所在时区，
否则时段窗整体偏 8 小时）、`ALARM_FALLBACK_MODEL` 与 `ALARM_VL_FALLBACK_MODEL`（留空 = 主档
打不通就按七类异常码出去，不换档）。`ALARM_QUEUE_WARN` 默认 20 条，判据是**待跑 + 在跑**，
达到就在识别回执里带 `throttle: true` 与两个队列数；它不是限流闸门，任务照样登记照样跑。

`ALARM_MAX_FRAME_PIXELS` 默认 5000 万像素，**默认就启用**，是内存护栏不是业务口径：双目三目
这类拼接图要先由我方下载并解码成像素才能切，占的是内存，而字节闸门（8 MB）对此无效——一张
0.3 MB 的 PNG 可以是 1 亿像素、解码要吃 286 MB。超过这一格就当场 `IMAGE_UNAVAILABLE`，
不等解码。上限取百炼视觉侧每图最大值 1678 万像素的三倍：真实抓图（含 8000×6000 这种）都在
它以下，够不着的只有畸形图。要调就在页面上调，改完立刻生效。

有一项是例外，页面上能改、也确实标着热生效，但常驻协程只从进程环境读它：
`FLOW_EVENT_PURGE_EVERY`（每 N 轮清一次，默认 20）。判据在
[app/common/worker.py:502](file:///D:/agentscope/app/common/worker.py#L502) —— 那一行读的是
`os.environ`，不是设置中心。它只影响清理的**频率**、不影响删什么，所以后果很轻（改大改小
都不会留下该删没删的数据，只是快慢）；要让它跟着页面走是一行的事，本轮没动它，记在这里
是为了不让下一个人以为「页面上改了没生效 = 清理坏了」。

`/api/admin/health` 把「读到的值」和它的来源一起摊开（`settings_source` 每一项标出是库里、
env 还是兜底），加上 `dialect`、脱敏后的库地址、代码指纹。排查「页面上改了但行为没变」，
先看这一屏，再怀疑代码。

## 十、部署后自检：四层，从快到慢

```bash
python scripts/verify_flow.py                    # 第 1 层：契约，不碰网络不碰库
python scripts/verify_flow.py --layer e2e        # 第 2 层：活服务的真实链路
python scripts/verify_flow.py --layer admin      # 第 3 层：后台接口
python scripts/verify_flow.py --layer size       # 第 4 层：真库上的写放大与响应体积
python scripts/verify_flow.py --layer all        # 四层依次
```

分工要说清楚，否则容易拿第 1 层的全绿去声明第 2 层的事：

- **contract**：内存 SQLite 跑 22 套用例（`scripts/verify_flow.py` 里逐条登记，每套还钉着
  期望用例数），验的是「接口给的形状对不对」。
  这一层**目前不覆盖 PIA 那八套与 MCP 那一套**（`app/tests/pia_*_test.py`、
  `mcp_server_test.py` 在仓库里，但还没接进契约层的清单，接法是待办）—— 也就是说
  交付 AI 值守这几条流程时契约层是完整的，PIA 与 MCP 得单独跑（用例是 unittest 写的，
  仓库环境里没装 pytest；工作目录必须是 `app/`）。`mcp_server_test` 起的是它自己那个小
  app，和本部署是否在 `main.py` 挂 `/mcp` 无关：那层壳现在不挂载，这一套照旧要绿。

  ```bash
  cd app
  ..\.venv\Scripts\python.exe -m unittest discover -s tests -t tests -p "pia_*_test.py"
  ..\.venv\Scripts\python.exe -m unittest tests.mcp_server_test
  ```

  这两条 2026-11-11 各跑过一遍，结果分别是 `Ran 341 tests ... OK`（308 秒，比契约层慢一个
  量级，排时间预算时按五分钟算）和 `Ran 30 tests ... OK`。第二条有一个环境前提：进程
  `NO_PROXY` 里不能带 `[::1]` 这类方括号项，否则 httpx 在构造客户端时就抛
  `invalid literal for int() with base 10: ':1]'`，11 个用例一起红 —— 现象长得像代码坏了，
  实际就是第十二节故障表里「启动即 `Application startup failed`」那一行的同一个根因：
  清掉这一项再跑，不要改代码。
  别把契约层的绿当成全仓库的绿。
  用例之外还有三份离线的前端断言：`web/ssr_smoke.mjs`（用 react-dom/server 把每个组件空跑
  一遍，另有一遍静态扫被引用的标识符能不能在作用域里找到声明）、`web/tabs_smoke.mjs`
  （大页签判据与深链）、`web/contrast_smoke.mjs`（配色，含字与底的 WCAG 配对）。这三份
  需要 node，环境里没有就按 WARN 说「这一屏没验过」，不会冒充通过。
- **e2e**：真实服务 + 真实 worker + 真实回调验签，覆盖「提交即返回 → 挂起 → 续跑 → 成功 →
  回调」，加上流程能不能挂上编排台、提示词配置层对新表的读写往返。
- **admin**：两道门（API Key + 后台口令/token）、配置改了立刻生效、报表只读。写过的项在
  收尾全部 reset，跑完库回到跑前状态；清理只调 plan / dry_run，绝不真删。

要打活服务的两层（e2e 与 admin）开跑前先比一次代码指纹，服务比代码旧时按 WARN 提示跑
`scripts/restart.ps1`，不会把「旧进程答对了」当成「新代码验过了」；第 1 层离线跑，没有这
一步。

部署当天必须留档的三条最小证据：`[runtime] 就绪` 那一行（含 node_id、并发、租约、库方言）、
`/api/admin/health` 里 `code.stamp` 与发布包一致、一次真任务跑到 `succeeded` 且宏视侧收到
带 `X-Task-Signature` 的回调。

## 十一、性能验收压测

### 命令与四场景

`scripts/loadtest.py` 对着**已经在跑**的服务打，不改代码、不重启服务、全程不调大模型
（走 `alarm_recognize` + `perception_stand_in` 这条内部通道：判定链 receive → 感知清洗 →
时间窗 → 规则匹配一步不少，视觉模型跳过，钱一分不花）。

```bash
python scripts/loadtest.py                                  # 四个场景
python scripts/loadtest.py --scenario read                  # 只跑一个
python scripts/loadtest.py --total 500 --concurrency 50
python scripts/loadtest.py --scenario sse --watchers 30 --hold 60 --sse-backlog 3000
python scripts/loadtest.py --base-url http://10.0.0.5:8000 --json report.json
python scripts/loadtest.py --purge                          # 收尾直连任务库删掉本轮写的行
```

四个场景各自回答需求文档 §7.5「性能验收」里的一句话：

| 场景 | 量的对象 | 关键读数 |
| --- | --- | --- |
| `read` | 响应时间 | 三个真会被反复点的读接口各自的 p50/p95/p99 与 rps |
| `submit` | 并发 | `POST /api/ai/tasks` 的吞吐与尾延迟 |
| `drain` | 稳定性 | 一批任务从提交到全部落终态的端到端分布 + 队列消化速率 |
| `sse` | 并发订阅 | M 条长连接挂在排队任务上的首帧延迟、帧间隔、峰值同时开着几条、掉线原因 |

### 实测数字（2026-11-11 11:14–11:16）

测量环境：服务与被压点在同一台 Windows 机器上（走本机回环，这一组数里不含机房网络的耗时，
但含进程间那一次 HTTP 编解码），任务库是开发用阿里云 RDS MySQL（`demo_dev_gp`），独立实例
监听 `127.0.0.1:8123`，worker 并发 3，
代码指纹 `7a98886b87e6`，量级 `--total 120 --concurrency 30`、SSE
`--watchers 12 --hold 20 --sse-backlog 60`。原始报表 `logs/lt_all_1111b.json`。

| 场景 | 读数 |
| --- | --- |
| read · `/api/ai/runtime`（每次带一次全表状态聚合） | p50 193.8 ms · p95 293.0 ms · p99 384.8 ms · 92.8 rps |
| read · `/api/flow/list`（纯内存注册表，框架本身的底） | p50 35.7 ms · p95 286.6 ms · p99 338.3 ms · 243.5 rps |
| read · `/api/flow/config/nodes`（读库 + 现算默认值，后台最重的读） | p50 221.0 ms · p95 307.9 ms · p99 352.5 ms · 80.3 rps |
| submit · 120 条并发 30 | p50 396.3 ms · p95 679.1 ms · p99 998.6 ms · 35.1 rps · 失败 0 |
| drain · 120 条（抽样 12 条轮询） | 端到端 p50 55.9 s · p95 100.9 s · 12 条全部 `succeeded` · 队列消化 1.37 条/秒 · 耗时 87.8 s |
| sse · 12 条订阅挂在 60 条积压上，窗口 20 s | 首帧 p50 740.7 ms · 峰值同时开着 12 条 · 连接时长覆盖度 100% · 掉线 0 · 收到 25 帧 + 11 次心跳 |

### 这组数字能说明什么，不能说明什么

**能说明**：接口形状在并发下没崩（三条读接口 + 提交共 480 次请求，失败 0）；12 条 SSE 长
连接同时挂在排队任务上，一条没掉、连接时长覆盖度 100%（也就是真的开满了 20 秒 × 12 = 240
秒，读数不是「连接没建立起来」的假象）。

**不能说明**：

1. **这不是客户环境的验收数字。** 开发机到公网 RDS 一个 SQL 往返约 25 ms，而上面每一格的
   延迟都串着好几次往返 —— 同 VPC 内网部署会整体好 5~10 倍。把这一档数字搬到交付环境当
   承诺，是把网络距离算进了自己的预算。
2. **`drain` 那 1.37 条/秒量的是 worker 池，不是 HTTP。** 单实例并发 3 时就该是这个量级，
   要提吞吐加 `FLOW_WORKER_CONCURRENCY`（改完必须重启），而不是加代理或加机器内存。
3. **SSE 的上限这轮没测到。** 只证明了 12 条稳，没证明 25 条或 50 条会怎样。要量上限就
   加 `--watchers` 同时加 `--sse-backlog`，并且先看报表里的 `exhausted`：队列为空时这一轮
   量到的是队列消化速度，不是连接上限 —— 加大积压重跑。
4. **`submit` 与 `drain` 的差是设计如此。** 提交 35 条/秒、消化 1.37 条/秒，中间的差全部
   进队列排队，这正是要「提交即返回 + 回调」的原因。压测时不要用 submit 的 rps 去推断
   端到端体验。

### 跑之前和跑之后

跑之前：这会往任务表写行（`biz_key` 前缀 `lt-<时间戳>`），会占满 worker 池和连接池几分钟，
**不要在演示中途跑**。

跑之后：脚本自己打印一段可直接粘贴的清理 SQL（先删步骤、再删事件、最后删任务，
MySQL / SQLite 都能跑），核对查询三条都应为 0。带 `--purge` 时脚本直连任务库按同一前缀
删，删完再数一遍确认。这条路径今天实测过：12 条提交 → `本轮写的行：删掉 45 行，按前缀
复查剩 0 行（干净）`。

清理不是只有手工一条路。sweeper 每 `FLOW_EVENT_PURGE_EVERY`(20) 轮按保留窗口自动清 —— 按
默认 `FLOW_SWEEP_INTERVAL`(30 秒) 折算，就是大约 10 分钟一次，压测残留等不到它（窗口本身是
天级的）。窗口是 `FLOW_EVENT_RETENTION_SECS`(7 天)、`FLOW_STEP_RETENTION_DAYS`(7 天，只删
正文留预览)、`FLOW_TASK_RETENTION_DAYS`(30 天)。顺序是先步骤正文、再整任务（连带子表）、
最后事件 —— 反过来先删任务行会留下没有主人的步骤行。要看影响面而不真删，用
`GET /api/admin/cleanup/plan`；`POST /api/admin/cleanup` 默认 `dry_run=true`，明确传
`false` 才动数据。压测本轮的残留建议用 `--purge`，不要靠保留窗口等 7 天。

## 十二、常见故障对照

| 现象 | 判据 | 处置 |
| --- | --- | --- |
| 界面白屏，构建却成功 | 浏览器控制台报某个标识符未定义；`npm run build` 一声不响 | 跑 `node web/ssr_smoke.mjs`，它会指名是哪个文件的哪个名字。`index.html` 已带 `no-cache`，如果仍看到旧界面，先确认 `assets/` 下有没有新 hash 文件 |
| 改了代码但行为没变 | `/api/admin/health` 的 `code.stamp` 与仓库不一致 | 跑 `.\scripts\restart.ps1`，它的成功判据就是这两者相等 |
| 启动即 `Application startup failed. Exiting`，`:8000` 根本不监听 | 日志里 httpx 抛 `InvalidURL`，参数带着 `:1]` | 环境里的 `NO_PROXY` 含 `[::1]` 这类方括号项，httpx 0.28 会把它当 URL 解析。`restart.ps1` 已经在起进程前摘掉；手工起就自己清这一项 |
| 重启脚本抛「PID xxx 没让出 :8000」，服务停在半路 | 旧进程已经停了，端口表里还挂着它的 FinWait/CloseWait 残留 | 已修：只认 `Get-Process` 确认还活着的占用者。死进程的套接字残留不挡 `bind`，不该等它。真被别的活进程占着时，报错会带上那个 PID 和它的命令行 |
| 接口能起、任务全 500 | 启动日志有 `SchemaBlocked`，列名在报错里 | 缺列。`python scripts/schema_ddl.py` 打印待执行 DDL，交给有 `ALTER` 权限的账号跑 |
| 每次步骤写入都报数据库错 | 报错里有 bytes 转义相关字样，且日志**没有**「已补上 aiomysql 的 bytes 转义」 | 驱动组合变了。确认 `PyMySQL` 1.2.x + `aiomysql` 的组合，或把那行兼容层的适配补上；这条只在真 MySQL 上暴露，SQLite 测不出来 |
| 点了取消，任务却还是 `succeeded` | 任务很短，取消回执是 `canceling`，终态却是成功 | 取消是协作式的，检查点挂在心跳上（租约的三分之一，默认 40 秒）。比这短的流程会在检查点之前跑完，属于「取消来晚了」，不是卡住。实测：感知替身的识别流程 2 秒跑完，24 条里 7 条撞上竞态窗口，这 7 条全部以 `succeeded` 收尾 |
| 高并发下大量 `database is locked` | 任务库指向 SQLite 文件 | 换 MySQL。同一套场景在 SQLite 上跑了三轮，日志里 `database is locked` 共 1026 次（其中 worker 抢活失败 97 次，其余是 sweeper 与回调投递轮），切到 MySQL 那一轮这个数字是 0、SSE 掉线 0、提交失败 0。SQLite 只适合单机自测，不适合接真实推送 |
| 宏视验签失败 | 回调头 `X-Task-Signature` 对不上 | 两边同一把 `CALLBACK_SIGN_SECRET`；算法是 `hex(hmac_sha256(secret, f"{timestamp}.{body}"))`，配合 `X-Task-Timestamp` 防重放。注意签名的是**原样字节**，中间代理重排过 JSON 就对不上 |
| 回调一直不投 | `/api/admin/health` 的 `callbacks_failed` 在涨 | 看 `flow_tasks.callback_code / callback_last_error`；重试表 `CALLBACK_RETRY_BACKOFF`(60,300,900,3600,21600) 最多 `CALLBACK_MAX_ATTEMPTS`(5) 次。补投用 `POST /api/admin/tasks/{id}/replay_callback` |
| 任务卡在 `running` 不动 | 租约过期时间已过、`processing_node` 还在 | sweeper 会在 `FLOW_LEASE_SECS` 内重排；反复出现说明单步耗时超过了租约，按第八节调这一项 |
| 任务卡在 `canceling` 不动 | 取消请求落在步骤落库之前，日志有「租约已丢失，拒绝写入步骤结果；放弃任务」 | 已修：步骤落库的租约校验放行 `canceling`（与心跳、进度刷写、终态写入同口径），worker 得以协作退出并落 `canceled`；worker 整个死掉的情况由 sweeper 兜底判 `canceled`，不退回重跑。旧版本遗留的 `canceling` 行会在重启后第一轮回收里自动收尾 |

对外返回的错误分七类，码表在 `app/common/error_codes.py` 一处定义，接口信封里多一个机器
可读的 `code` 字段（`error` 只留可读原因）。宏视侧按码分支，不要按中文句子分支 —— 句子
是为了让人看懂而写的，会改。

## 十三、升级与回滚

**升级**：拉代码 → `python scripts/schema_ddl.py` 看有没有缺列（缺就先执行 DDL，DDL 一定
走在换代码前面，反过来是一段停机时间）→ 前端有改动就 `npm run build` →
`.\scripts\restart.ps1` → `python scripts/verify_flow.py --layer e2e`。

**回滚**：库结构只加列、不改不删列，所以旧代码可以在新结构上跑，回滚只需要退回代码重
启。已经写进新列的数据在旧代码下会被忽略，不会产生脏读。要退回的是配置：设置中心每一项
都能 `POST /api/admin/settings/reset` 回默认值，提示词的分段覆盖有
`flow_prompt_override_hist` 记账，编排台上「上一版可回滚 + 生效对照」就是这一层。

**不能靠退回部署包找回的一件事**：超管密码只存在 `flow_login_accounts.passcode_hash` 那一行，
`.env` 和设置中心都没有可以「覆盖它」的项了 —— 口令没人记得时界面进不去，唯一出口是
`python scripts/reset_passcode.py`（要数据库凭证）。这一条和上一版一样，只是它现在只有一处
可写，不再有「改了 `.env` 到底算哪一份」那种事。

**这一批（登录改「登录名 + 密码」+ 一家多个账号）的切换顺序**：连着同一个库的进程都换成新
代码之后再逐个重启。原因是老的那两份口令真相（`flow_admin_accounts` 一家一行、
`flow_settings.ADMIN_PASSCODE` 那一格）在新代码里已经不再是运行期依赖：账号表
`flow_login_accounts` 是唯一那一份。还在跑旧代码的进程读的是老的两处，一旦搬家把它们删掉，
它下一次登录就会读到空，界面回一句「后台口令尚未设置」而它没有地方去设。

搬家这件事 2026-11-22 起**不在启动路径上**，而是一条要显式跑的命令，所以升级顺序里多一步、
也少一步意外：

```bash
python scripts/migrate_login_accounts.py                          # 预演：这台库会搬什么，不写
python scripts/migrate_login_accounts.py --export logs/mig.json   # 预演 + 留一份老行快照
python scripts/migrate_login_accounts.py --apply --export logs/mig.json --drop-legacy
powershell scripts/restart.ps1                                    # 最后重启
```

预演那一步不是礼节：哈希是原样搬而不是重算，所以搬完所有人手里的旧口令照登；判据是
「这一家在新表里有没有行」，跑第二遍是 0 个。`--drop-legacy` 是不可逆的那一步，脚本要求它
必须和 `--export` 同条命令出现 —— 没留快照就不给删。宏视 ECS 那台是独立库，第一次升级同样
先预演再 `--apply`；已经搬过的库再跑一遍只是打 0 个。

**回滚这一批代码**：新表只做新增，退回旧代码时旧代码读 `flow_admin_accounts` 和
`ADMIN_PASSCODE` 那两处，所以只要还没执行 `--drop-legacy`，回滚就是把代码退回去重启，
数据一格没少。已经 drop 了老表，就先用那次 `--export` 的快照把老行建回去（快照文件里
`flow_admin_accounts` 就是原样的列），否则旧代码那台上「一家一个管理口令」的登录名会全部消失、
超管也只能重新引导一个新口令。这是这批改动里唯一一处「删了就得靠快照才能回来」的地方，
所以它被卡在 `--export` 上。

其余回滚口径不变：库结构只加列不改删列，配置项都能从设置中心复位，提示词的分段覆盖有
`flow_prompt_override_hist` 记账，编排台上「上一版可回滚 + 生效对照」就是这一层。

