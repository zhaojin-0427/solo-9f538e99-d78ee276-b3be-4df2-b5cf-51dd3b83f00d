"""社区玩具换物站 —— FastAPI 入口。

启动（本机）：
    python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
启动（容器）：
    docker compose up --build
然后打开 http://localhost:8000/docs 交互式演示。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.staticfiles import StaticFiles

from . import appointment_service, config, db, seed, service
from .appointment_models import (
    BookPickupRequest,
    BookingResult,
    CommitDraftRequest,
    CompletePickupRequest,
    LockPickupRequest,
    LockResult,
    ScheduleView,
)
from .models import (
    ConfirmRequest,
    CreateInquiryRequest,
    InquiryResult,
    RegisterRequest,
    RegisterResult,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    appointment_service.ensure_counter_slots_boot()
    if config.SEED_ON_START:
        inserted = seed.seed_if_empty()
        if inserted:
            print("[toy-exchange] 已写入 12 户演示数据（小车/拼图/积木 3 户闭环等）")
        else:
            print("[toy-exchange] 检测到已有数据，跳过演示播种")
    print(f"[toy-exchange] SQLite: {config.DB_PATH}（最多 {config.MAX_HOUSEHOLDS} 户，"
          f"柜台时段 {config.COUNTER_SLOT_COUNT} 个）")
    yield


app = FastAPI(
    title="社区玩具换物站 API",
    description=(
        "拿小车换拼图、拼图主人想要积木——把社区里几户的愿望串成最短闭环。\n\n"
        "核心流程：\n"
        "1. `POST /api/register` 登记每户带来的一件玩具与愿收编号（至多 12 户）；\n"
        "2. `POST /api/inquiries` 从发起人出发找人数最少的闭环，返回交换顺序与征询号；\n"
        "3. 各户 `POST /api/inquiries/{征询号}/confirm` 确认或拒绝（同户重报确认幂等）；\n"
        "4. 全部确认后按入账快照一次办妥整组交接；拒绝或玩具被别组换走则结束征询、释放暂留；\n"
        "5. `GET /api/inquiries/{征询号}` 凭号查结果。\n\n"
        "## 柜台领件预约（已办妥交接单 JD）\n"
        "- 一张单只占一个时段，每个时段只接待一组；柜员填同组各户都能来的时段号。\n"
        "- `POST /api/pickups/bookings`：有排法就受理；必要时把未锁定旧预约挪到其他时段。\n"
        "  `auto_commit=true` 直接入账并告知哪些单挪了时段；`false` 只给改排名单（草稿），确认后才入账。\n"
        "- `POST /api/pickups/lock`：打电话前按看到的时段锁定；时段已变返回新时段供核对（乐观锁）。\n"
        "- `POST /api/pickups/complete`：锁定后照约领件。\n"
        "- 排不开会说明冲突（如时段被锁定单占用、无空时段），原排期照旧。"
    ),
    version="1.0.0",
    lifespan=lifespan,
    # 关闭默认 CDN 版 /docs，改用随应用打包的本地 Swagger UI 静态资源（离线/内网可用）。
    docs_url=None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# 随包发布的本地 Swagger UI 资源，/docs 不依赖外网 CDN。
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/docs", include_in_schema=False, tags=["页面"])
def custom_swagger_docs() -> HTMLResponse:
    return get_swagger_ui_html(
        openapi_url="/openapi.json",
        title=f"{app.title} - Swagger UI",
        swagger_js_url="/static/swagger-ui/swagger-ui-bundle.js",
        swagger_css_url="/static/swagger-ui/swagger-ui.css",
        swagger_favicon_url="/static/swagger-ui/favicon.png",
    )


@app.exception_handler(service.ApiError)
async def api_error_handler(request: Request, exc: service.ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.http_status,
        content={"error": {"code": exc.code, "message": exc.message}},
    )


@app.get("/api/health", tags=["运维"], summary="健康检查")
def health() -> dict:
    return {"ok": True, "service": "toy-exchange-station", "version": app.version}


@app.get("/", response_class=HTMLResponse, tags=["页面"], summary="简易入口页")
def index() -> HTMLResponse:
    return HTMLResponse(
        """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>社区玩具换物站</title>
<style>body{font-family:-apple-system,"Noto Sans CJK SC",sans-serif;max-width:760px;
margin:48px auto;padding:0 20px;line-height:1.7;color:#1f2937}
a.btn{display:inline-block;margin:8px 8px 8px 0;padding:10px 18px;background:#2563eb;color:#fff;
border-radius:8px;text-decoration:none}
code{background:#f3f4f6;padding:2px 6px;border-radius:4px}</style></head>
<body><h1>🧸 社区玩具换物站</h1>
<p>小车家想用 <b>小车 T01</b> 换 <b>拼图 T02</b>；拼图家想要 <b>积木 T03</b>；
积木家想要 <b>小车 T01</b>。三户串成闭环即可一次办妥。</p>
<p>交互式接口文档（Swagger UI）：<a class="btn" href="/docs">打开 /docs 演示征询与交接</a></p>
<p>OpenAPI 描述：<a href="/openapi.json">/openapi.json</a>　健康检查：<a href="/api/health">/api/health</a></p>
<h3>建议演示顺序</h3>
<ol>
<li><code>GET /api/households</code> 查看已播种的 12 户与玩具；</li>
<li><code>POST /api/inquiries</code>，initiator_household_no 填 <code>H01</code>，reserve_locks 填 <code>true</code>，得到征询号 <code>XQ-0001</code> 与 3 步交换顺序；</li>
<li>对 <code>H01/H02/H03</code> 分别调用 <code>POST /api/inquiries/XQ-0001/confirm</code>（decision=confirm）；</li>
<li><code>GET /api/inquiries/XQ-0001</code> 查看 completed 与交接单 <code>JD-0001</code>；重复提交 H01 确认验证幂等。</li>
</ol>
<p>落空演示：对 <code>H04/H05</code> 的征询让一户 reject；或用 <code>reserve_locks=false</code> 建两个同环征询，
先完成其一，再确认其二，观察“玩具已被别组换走”。</p>
<h3>柜台领件预约演示（交接单办妥后）</h3>
<ol>
<li>先按上面流程办妥至少一张交接单（如 <code>JD-0001</code>）；</li>
<li><code>GET /api/pickups/schedule</code> 查看柜台时段 <code>S01…</code> 与排期版本号；</li>
<li><code>POST /api/pickups/bookings</code>，body <code>{"order_no":"JD-0001","slot_no":"S02","auto_commit":true}</code>
直接入账；再约 <code>JD-0002</code> 到同一时段，观察未锁定的 <code>JD-0001</code> 被自动挪到其他时段（<code>moved_orders</code>）；</li>
<li>把 <code>auto_commit</code> 改 <code>false</code> 先拿草稿号 <code>PD-…</code> 看改排名单，再调
<code>POST /api/pickups/drafts/{草稿号}/confirm</code> 入账；</li>
<li><code>POST /api/pickups/lock</code> 带上 <code>expected_slot_no/expected_version</code> 锁定；
故意填错时段可看到“时段已变、返回新时段核对”的冲突；</li>
<li><code>POST /api/pickups/complete</code> 照约领件。</li>
</ol>
</body></html>"""
    )


@app.post("/api/register", tags=["登记"], response_model=RegisterResult,
          summary="登记一户及其一件玩具和愿收编号（至多 12 户）")
def register(req: RegisterRequest) -> RegisterResult:
    return service.register_household(req)


@app.get("/api/households", tags=["登记"], summary="查看全部已登记户、玩具与当前状态")
def households() -> dict:
    return service.list_registry()


@app.post("/api/inquiries", tags=["征询"], response_model=InquiryResult,
          summary="从发起户出发找最少人数闭环并创建征询")
def create_inquiry(req: CreateInquiryRequest) -> InquiryResult:
    return service.create_inquiry(req)


@app.get("/api/inquiries", tags=["征询"], summary="列出全部征询及其状态")
def list_inquiries() -> dict:
    return {"inquiries": service.list_inquiries()}


@app.get("/api/inquiries/{inquiry_no}", tags=["征询"], response_model=InquiryResult,
         summary="凭征询号查询交换顺序、确认进度与交接结果")
def get_inquiry(inquiry_no: str) -> InquiryResult:
    return service.get_inquiry(inquiry_no)


@app.post("/api/inquiries/{inquiry_no}/confirm", tags=["征询"], response_model=InquiryResult,
          summary="某户确认/拒绝；同户重复确认幂等，不会重复出单")
def confirm(inquiry_no: str, req: ConfirmRequest) -> InquiryResult:
    return service.submit_confirmation(inquiry_no, req)


# ============================================================
# 柜台领件预约（已办妥交接单）
# ============================================================

@app.get("/api/pickups/schedule", tags=["柜台领件"], response_model=ScheduleView,
         summary="查看柜台排期：全部时段、各时段占用与预约（含排期版本号）")
def pickup_schedule() -> ScheduleView:
    return appointment_service.get_schedule()


@app.get("/api/pickups/appointments/{order_no}", tags=["柜台领件"],
         summary="凭交接单号查领件预约（时段、状态、版本、同组各户）")
def pickup_appointment(order_no: str) -> dict:
    return appointment_service.get_appointment(order_no).model_dump()


@app.post("/api/pickups/bookings", tags=["柜台领件"], response_model=BookingResult,
          summary="为已办妥交接单安排领件时段；可直接入账或先出改排名单（草稿）")
def book_pickup(req: BookPickupRequest) -> BookingResult:
    return appointment_service.book_pickup(req)


@app.get("/api/pickups/drafts", tags=["柜台领件"], summary="列出改排草稿（可按状态过滤）")
def list_pickup_drafts(status: str | None = None) -> dict:
    return appointment_service.list_drafts(status)


@app.get("/api/pickups/drafts/{draft_no}", tags=["柜台领件"], summary="凭草稿号查看改排名单")
def get_pickup_draft(draft_no: str) -> dict:
    return appointment_service.get_draft(draft_no)


@app.post("/api/pickups/drafts/{draft_no}/confirm", tags=["柜台领件"],
          response_model=BookingResult,
          summary="确认改排名单并入账；等确认期间排期已变则拒绝并保持原排期")
def confirm_pickup_draft(draft_no: str, req: CommitDraftRequest) -> BookingResult:
    if req.draft_no != draft_no:
        raise service.ApiError(
            422, "DRAFT_NO_MISMATCH",
            f"路径草稿号 {draft_no} 与请求体 {req.draft_no} 不一致。",
        )
    return appointment_service.confirm_draft(draft_no)


@app.post("/api/pickups/drafts/{draft_no}/cancel", tags=["柜台领件"],
          summary="作废旧草稿（正式排期不受影响）")
def cancel_pickup_draft(draft_no: str) -> dict:
    return appointment_service.cancel_draft(draft_no)


@app.post("/api/pickups/lock", tags=["柜台领件"], response_model=LockResult,
          summary="打电话前按看到的时段锁定预约；时段已变则返回新时段供核对")
def lock_pickup(req: LockPickupRequest) -> LockResult:
    return appointment_service.lock_pickup(req)


@app.post("/api/pickups/complete", tags=["柜台领件"],
          summary="锁定后照约领件（预约置 completed，台账保留）")
def complete_pickup(req: CompletePickupRequest) -> dict:
    return appointment_service.complete_pickup(req)


def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    app.openapi_schema = schema
    return schema


app.openapi = custom_openapi  # type: ignore[method-assign]
