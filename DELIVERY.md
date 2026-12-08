# 交付报告：社区玩具换物站（FastAPI + SQLite + Docker Compose）

日期：2026-12-07　工作区：`/workspace`（git 仓库 `main` 分支，初始提交 `a91ce4c`，本次改动均在工作区未提交）

## 一、任务要求与落实对照

| 题目要求 | 落实情况 | 位置 |
|---|---|---|
| 小车换拼图、拼图主人想要积木，社区站串联几户 | 内置 12 户剧情数据：H01 小车 T01 愿收 T02 拼图；H02 拼图 T02 愿收 T03 积木；H03 积木 T03 愿收 T01 小车，构成 3 户闭环 | `app/seed.py` |
| FastAPI 接口 | FastAPI 0.165，7 个业务路由 + `/docs` + `/` + `/api/health`，Pydantic v2 模型与中文 OpenAPI 描述 | `app/main.py`、`app/models.py` |
| SQLite 存至多 12 户、每户一件玩具及愿收玩具编号 | `households`/`toys` 表；`toys.household_no UNIQUE` 保证一户一件；服务层强制 `MAX_HOUSEHOLDS=12`（第 13 户 409） | `app/db.py`、`app/service.py:register_household` |
| 从发起人出发，用还能参加征询的玩具找人数最少闭环 | 仅以 `status='available'` 的玩具建图（边 `玩具 -> 愿收编号`），BFS 求经过发起玩具的最短有向环；返回闭环与交换顺序 | `app/graph.py` |
| 给出交换顺序和征询号，凑不成就告知 | 成功返回 `XQ-0001` 形式征询号、`cycle` 与 `exchange_steps`（第 1 步先让发起人收到愿收玩具）；失败返回 `found:false` + 人读原因与链路轨迹，不发号 | `app/service.py:create_inquiry` |
| 征询期间可暂留本组玩具，也可允许参加其他征询 | `reserve_locks=true`（默认）置 `held` 锁定、其他征询搜不到；`false` 保持 `available` 共享，冲突留到交接复核 | `app/service.py`、E2E S4/S5 |
| 各户都确认后，按入账时状态一次办妥整组交接 | 创建时固化 `inquiry_participants` 快照；最后一户确认在同一 `BEGIN IMMEDIATE` 事务内回查状态 → 写 `handover_orders/items` → 原子轮换持有人并标记 `exchanged` | `app/service.py:_execute_handover` |
| 有人拒绝或玩具已被别组换走 → 结束征询、说明原因、释放本组暂留 | 拒绝分支与交接复核失败分支均把征询置 `failed`、写中文原因，并把 `held_by=本征询` 的玩具释放为 `available` | `app/service.py:_fail_inquiry` |
| 凭征询号查结果 | `GET /api/inquiries/{no}` 返回状态、顺序、确认进度、原因、交接单 | `app/service.py:get_inquiry` |
| 同户重报确认不会重复出单 | 参与者 `UNIQUE(inquiry_no, household_no)`；确认只允许 `pending→confirmed` 一次；终态后任何重报回放；`handover_orders.inquiry_no UNIQUE` + 状态守卫 + 进程写锁/立即事务 | `app/db.py`、`app/service.py:submit_confirmation` |
| Docker Compose 启动，在 /docs 演示 | `Dockerfile`（python:3.11-slim + uvicorn）、`docker-compose.yml`（端口 8000、命名卷、健康检查、启动播种）；`/docs` 使用随包本地化的 Swagger UI，不依赖 CDN | `Dockerfile`、`docker-compose.yml`、`app/static/swagger-ui/` |
| 交付前核对改动、实测办成与落空、写清功能/结果/待补 | 见本报告第三、四节；自动化实测 `scripts/verify_e2e.py` 70 项断言全过，curl 演示 `scripts/demo.sh` 全场景跑通并存档输出 | `scripts/`、`scripts/verify_report.txt`、`scripts/demo_output.txt` |

## 二、做好的功能（交付清单）

**后端**
- 登记：户/玩具/愿收编号的字段校验（编号字符集、名称非空、自愿收拒绝、重复户/重复玩具/12 户上限），统一错误体 `{"error":{"code","message"}}`。
- 闭环搜索：最短环 BFS；对“目标未登记 / 目标被暂留 / 目标已换走 / 链路进入不含发起人的环 / 自环”等情况给出可解释原因。预置数据覆盖 3 人主线环、2 人环（H04/H05、H07/H08）、4 人环（H09–H12）、凑不成链（H06）。
- 征询生命周期：创建（快照 + 可选锁定）→ 逐户确认/拒绝（进度、幂等回放、拒绝即终态）→ 全部确认后的原子交接或复核失败；列表与凭号查询。
- 交接台账：`handover_orders`（单号 `JD-0001`，一征询一单）+ `handover_items`（逐步交出/接收明细），玩具当前持有人与状态（`available/held/exchanged`）全程可查。
- 并发与一致性：SQLite WAL、`PRAGMA foreign_keys`、写操作在进程内 `RLock` + `BEGIN IMMEDIATE` 关键区段串行；交接为单事务，失败整体回滚/终态化。
- 运维：`/api/health`、compose healthcheck、启动自动播种（已有数据则跳过）、`TOY_DB_PATH/MAX_HOUSEHOLDS/SEED_ON_START` 环境变量。
- 文档：中文 OpenAPI 描述、可交互 `/docs`（本地 Swagger UI 资源，已实测 JS/CSS/图标 200）、中文入口页 `/`。

**工程与验证**
- `Dockerfile`、`docker-compose.yml`、`.dockerignore`、`.gitignore`、`requirements.txt`（固定实测版本 fastapi==0.165.2 / uvicorn[standard]==0.56.0）、`requirements-dev.txt`（httpx==0.29.0）。
- `scripts/verify_e2e.py`：自动拉起两个真实 uvicorn 子进程（12 户播种库 :8765、空库 :8766），用 httpx 走真实 HTTP，并直接查 SQLite 核对落库；也支持 `--base-url` 测已运行服务。
- `scripts/demo.sh` + `scripts/demo_view.py`：curl  guided 演示，输出存档 `scripts/demo_output.txt`。
- 文档：`README.md`（启动与演示手册）、本报告。

## 三、实测结果（均在本机真实执行）

### 3.1 自动化端到端：70 passed, 0 failed

命令：`python3 scripts/verify_e2e.py`（退出码 0；完整断言清单见 `scripts/verify_report.txt`）。
覆盖 8 组场景：

- **S0 文档与路由（7 项）**：`/api/health` 200；`/docs` 返回 Swagger UI；`/openapi.json` 含全部 5 个业务路径。
- **S1 主线办成（21 项）**：H01 发起 → `XQ-0001`、3 户环 `[T01,T02,T03]`；交换步骤精确为
  `H02 交 T02 拼图→H01`、`H03 交 T03 积木→H02`、`H01 交 T01 小车→H03`；
  H01 重复确认返回 `confirmation_replayed/replay=true`；H03 最后确认触发 `handover_completed` 与 `JD-0001`（3 条明细）；
  凭号查询 completed；办妥后再确认只回放；HTTP 与直接查库双重确认归属轮换（T02→H01、T03→H02、T01→H03）、
  `handover_orders` 仅 1 单、明细 3 条。
- **S2 拒绝落空（8 项）**：H04/H05 二人锁定环 `XQ-0002`；H05 带备注拒绝 → `failed`，原因含“H05/拒绝”；
  `GET` 可见拒绝计数 1 与释放说明；T04/T05 恢复 `available`、`held_by=NULL`；重复拒绝/终态后迟到确认均幂等回放；该征询无交接单。
- **S3 凑不成与错误码（5 项）**：H06 返回 `found=false`，原因说明 `T06→T07→T08` 进入 `T07↔T08` 环且不经过发起人；
  未知发起户 404 `HOUSEHOLD_NOT_FOUND`；未知征询号 404 `INQUIRY_NOT_FOUND`；名单外户确认 404 `PARTICIPANT_NOT_IN_INQUIRY`。
- **S4 玩具被别组换走（8 项）**：H09 共享模式连建同环 `XQ-0003(A)`、`XQ-0004(B)`，玩具保持 available；
  A 四户确认后办妥 `JD-0002`，T09–T12 标记 `exchanged_by=XQ-0003`；B 四户全部确认时交接复核拦截 →
  `XQ-0004 failed`，原因逐条指出“玩具 T09…已被征询 XQ-0003 换走”；B 无交接单；
  查库确认 `handover_orders` 只有 `XQ-0001、XQ-0003` 两单。
- **S5 锁定互斥（5 项）**：S2 释放后的 T04/T05 可再建锁定征询 `XQ-0005` 并置 held；
  从 H05 对被暂留玩具发起新征询得到 `found=false`（原因含“暂留”）；`XQ-0005` 两户确认办妥 `JD-0003`；
  已换走玩具的 H04 再次发起被明确告知已在 `XQ-0005` 完成交接。
- **S6 上限与校验（4 项）**：第 13 户 → 409 `HOUSEHOLD_LIMIT_REACHED`；重复 H01 → 409 `HOUSEHOLD_EXISTS`；
  非法编号 `H13!`、空白名称 → 422。
- **R1 空库纯 API 建剧情（11 项）**：不经种子、只用登记接口录入 H01–H03 后跑通同一 3 户闭环与归属轮换；
  同户重复登记 409、重复玩具号 409 `TOY_EXISTS`、自愿收 422 `SELF_WANT_NOT_ALLOWED`、非法编号 422。
- **R2 悬空愿收（2 项）**：可登记指向尚未登记编号的愿望；发起征询时给出“尚未在本站登记，链路断开”的原因。

### 3.2 真实 HTTP 演示脚本

对本机 `127.0.0.1:8000` 上以最终代码启动、自动播种的服务执行 `bash scripts/demo.sh`，退出码 0，
完整带时间戳 JSON 输出存档于 `scripts/demo_output.txt`。关键真实片段：

- 主线确认序列：`H01 -> confirmed_waiting (1/3)`；`H01 重发 -> confirmation_replayed`；
  `H02 -> confirmed_waiting (2/3)`；`H03 -> handover_completed … 交接单号 JD-0001`。
- 查询：`status = completed`，交接单 `JD-0001`，明细三步与设计顺序一致。
- 拒绝：`status = failed`，`reason = 户 皮球家（H05，应交出 T05 皮球）拒绝确认参加本次征询：这周不想换了。征询结束，本组暂留的玩具已释放。`；
  随后 `T04 绘本: available held_by=None owner=H04`、`T05 皮球: available held_by=None owner=H05`。
- 凑不成：`found = False`，原因给出完整链路与“不经过发起人 T06”的解释。
- 竞态落空：共享征询 `A=XQ-0003` 先办妥，`B=XQ-0004` 最后确认返回
  `inquiry_failed_at_handover / failed`，原因含 `玩具 T09（恐龙玩具）已被征询 XQ-0003 换走 …`（T09–T12 逐条列出）。
- `/docs` 本地资源核验：`GET /docs` 引用 `/static/swagger-ui/{swagger-ui.css,favicon.png,swagger-ui-bundle.js}`，
  三个资源分别 200（1806268 / 205828 / 5043 字节，正确 MIME），`/openapi.json` 200（7 条路径）。

### 3.3 交付前核对

- `python3 -m py_compile app/*.py scripts/*.py` 全部通过；`bash -n scripts/demo.sh` 通过；
  `docker-compose.yml` 经 PyYAML 解析，服务/端口/卷/健康检查结构正确。
- 依赖在 Python 3.11.2（Debian 12）用户环境安装并按 `requirements.txt` 固定版本；
  实测服务以与容器 `CMD` 完全相同的入口 `python -m uvicorn app.main:app --host 0.0.0.0 --port 8000` 启动。
- 另用 `python3 scripts/verify_e2e.py --base-url http://127.0.0.1:8000` 对独立运行的服务跑播种主套件，
  退出码 0、**53 项 HTTP 断言全部通过**（该模式不含空库注册套件与直接查库断言；全自动模式为 70 项）。
- 临时测试服务与临时库由脚本自动拉起/清理；`data/`、`__pycache__/`、`*.db` 已被 `.gitignore`/`.dockerignore` 排除；
  交付文件树见 `git status`（新增 `app/`、`scripts/`、`Dockerfile`、`docker-compose.yml`、`README.md`、`DELIVERY.md` 等，均为未跟踪/未提交状态）。

## 四、待补事项与已知限制（如实说明）

1. **本沙箱无法实际运行 Docker Compose**：环境内没有 `docker`/`dockerd`/compose 二进制、没有 `/var/run/docker.sock`、
   当前用户非 root 且无 sudo、内核禁用用户命名空间（`unshare -U` EPERM）、无任何 capability，rootless 容器运行时也缺前置工具。
   因此 `docker compose up --build` 的**容器级构建与运行未在本机执行**；已用相同 Python 版本、相同依赖版本和相同 uvicorn 入口完成全量 HTTP+SQLite 实测，
   并对 Compose YAML/Dockerfile 做了静态核对。请在装有 Docker Engine + Compose v2 的环境执行 `docker compose up --build` 做一次容器验收
   （预期：约数秒后 `http://localhost:8000/docs` 可打开，日志出现“已写入 12 户演示数据”，healthcheck 转 healthy）。
2. **确认身份仅以户编号标识**，没有登录/令牌/签名；符合社区站演示与题目口径，但若对外生产使用需加身份认证与操作鉴权、审计日志。
3. 按题意每户只登记**一个愿收玩具编号**，图中每节点出度为 1；`graph.py` 仍按通用邻接表 BFS 实现最短环，
   数据模型也便于后续扩展为多个可接受编号（届时最短环搜索的价值会更充分）。
4. 部署形态为单容器 + SQLite 命名卷；进程内写锁面向单 uvicorn worker。SQLite `BEGIN IMMEDIATE` + busy_timeout
   对多进程写入也有串行保护，但高并发/多副本场景建议迁移 PostgreSQL 并把锁与状态机放到数据库事务。
5. 未引入 pytest/CI；`scripts/verify_e2e.py` 是可重复运行的集成实测（70 断言、退出码语义），可直接接入 CI。
6. 时间戳为 UTC ISO8601；演示数据为固定 12 户剧情，首次启动自动播种，重置需 `docker compose down -v` 或删除库文件。
7. Swagger UI 静态资源（Apache-2.0 的 swagger-ui-dist 5，含 LICENSE 与许可声明）已 vendoring 到 `app/static/swagger-ui/`；
   应用本身没有自研前端页面，交互演示以 `/docs` 与脚本为准（题目要求即是在 `/docs` 演示）。

## 五、复现实验（三条命令）

```bash
# 1) 容器方式（需 Docker）
docker compose up --build        # 然后浏览器打开 http://localhost:8000/docs

# 2) 自动化实测（本机 Python 3.11，先 pip install -r requirements.txt -r requirements-dev.txt）
python3 scripts/verify_e2e.py    # 期望：70 passed, 0 failed

# 3) curl 全流程演示（另起一个播种服务后）
python3 -m uvicorn app.main:app --port 8000 &
bash scripts/demo.sh
```
