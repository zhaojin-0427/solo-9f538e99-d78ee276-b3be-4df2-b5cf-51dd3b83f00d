# 社区玩具换物站（FastAPI + SQLite + Docker Compose）

社区换物站把几户的玩具愿望串成**最短闭环**：小车家想拿 **小车 T01** 换 **拼图 T02**，
拼图家想要 **积木 T03**，积木家想要 **小车 T01** —— 三户闭环即可每户交出一件、收下愿收的一件，
由站点在各户确认后**一次办妥整组交接**。

## 功能一览

- `POST /api/register`：登记一户及其带来的**一件玩具**和**愿收玩具编号**；SQLite 最多 **12 户**。
- `POST /api/inquiries`：从发起户出发，只使用“还能参加征询”的玩具，BFS 求**人数最少的有向闭环**；
  返回征询号（`XQ-0001`…）、闭环顺序、逐步交换顺序。凑不成立刻告知原因，不发征询号。
- 两种征询期间策略（`reserve_locks`）：
  - `true`（默认，**暂留/锁定**）：本组玩具置 `held`，其他征询的搜索不再选用，征询结束自动释放或随交接转 `exchanged`；
  - `false`（**共享**）：玩具保持 `available`，允许同时参加其他征询；若被别组先办妥换走，本组在最后确认的事务复核中落空并说明原因。
- `POST /api/inquiries/{征询号}/confirm`：各户 `confirm` / `reject`。
  - 同户重复确认**幂等**（`replay=true`，不重复出单）；
  - 有人拒绝 → 征询 `failed`，记录原因并释放本组暂留玩具；
  - 全部确认 → 在一个 `BEGIN IMMEDIATE` 事务内按**入账时快照**复核当前状态，原子生成交接单（`JD-0001`…）与明细、轮换玩具持有人；
  - 复核发现玩具已被别组换走/被其他征询暂留/持有人变化 → 征询 `failed`、写明原因、释放本组暂留。
- `GET /api/inquiries/{征询号}`：**凭征询号查**完整结果（顺序、确认进度、失败原因、交接单与明细）。
- `GET /api/households`、`GET /api/inquiries`、`GET /api/health`：登记总览、征询列表、健康检查。
- `/docs`：Swagger UI（静态资源随应用打包，**不依赖外网 CDN**），可直接在页面上点 “Try it out” 演示全流程；`/` 是简易中文入口页。

## 用 Docker Compose 启动（推荐）

```bash
docker compose up --build
# 首次启动会自动写入 12 户演示数据（SEED_ON_START=1）
# 打开 http://localhost:8000/docs
```

- 数据保存在命名卷 `toy-exchange-data`（容器内 `/app/data/toy_exchange.db`），重建容器不丢。
- 查看日志：`docker compose logs -f toy-exchange`
- 停止：`docker compose down`；**连数据一起重置**：`docker compose down -v` 后重新 `up`。
- 健康检查：`curl http://localhost:8000/api/health`。

> 镜像基于 `python:3.11-slim`，仅安装 `requirements.txt`（FastAPI、Uvicorn）；SQLite 用标准库。

## 本机直接运行（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt          # 或使用虚拟环境
TOY_DB_PATH=./data/toy_exchange.db SEED_ON_START=1 \
  python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
# 打开 http://localhost:8000/docs
```

可选环境变量：`TOY_DB_PATH`（库路径）、`MAX_HOUSEHOLDS`（默认 12）、`SEED_ON_START`（默认 1）、`HOST`、`PORT`。

## 在 /docs 里的演示顺序

1. `GET /api/households`：可见预置 12 户（H01–H12，T01–T12）。
2. `POST /api/inquiries`，请求体：
   ```json
   {"initiator_household_no": "H01", "reserve_locks": true}
   ```
   返回 `inquiry_no = XQ-0001`、`cycle = [T01,T02,T03]` 与 3 步 `exchange_steps`：
   - 第 1 步 H02 拼图(T02) → H01 小车家（发起人立刻收到愿收的拼图）
   - 第 2 步 H03 积木(T03) → H02 拼图家
   - 第 3 步 H01 小车(T01) → H03 积木家
3. 对 `XQ-0001` 依次用 H01、H02、H03 调 `POST /api/inquiries/XQ-0001/confirm`，
   body 分别为 `{"household_no":"H01","decision":"confirm"}` 等；可把 H01 再发一次看 `replay=true`。
4. `GET /api/inquiries/XQ-0001`：`status=completed`，含交接单 `JD-0001` 与 3 条明细；
   再查 `GET /api/households` 可见 T02 归 H01、T03 归 H02、T01 归 H03。
5. 落空演示：对 H04/H05 的 `XQ-....` 让 H05 发 `decision:"reject"`，观察 `status=failed`、原因与 T04/T05 释放；
   或用 `reserve_locks:false` 为 H09 连建两个同环征询，先完成第一个，再确认第二个，观察“玩具已被 XQ-.... 换走”的交接复核失败。

## 命令行演示与自动化实测

```bash
# 依赖 httpx（仅测试脚本需要）
python3 -m pip install -r requirements-dev.txt

# 一键端到端实测：自动拉起两个真实 uvicorn 服务（播种库 + 空库），70 项断言
python3 scripts/verify_e2e.py

# 对已运行的服务跑主套件（服务需已播种 12 户）
python3 scripts/verify_e2e.py --base-url http://localhost:8000

# curl 版完整演示（针对 localhost:8000 的播种服务，会真实改写数据；重置请重启/清库）
bash scripts/demo.sh
```

- 最新一次实测断言清单：`scripts/verify_report.txt`（70 passed, 0 failed）。
- 最新一次 `demo.sh` 真实输出存档：`scripts/demo_output.txt`。
