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

from . import config, db, seed, service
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
    if config.SEED_ON_START:
        inserted = seed.seed_if_empty()
        if inserted:
            print("[toy-exchange] 已写入 12 户演示数据（小车/拼图/积木 3 户闭环等）")
        else:
            print("[toy-exchange] 检测到已有数据，跳过演示播种")
    print(f"[toy-exchange] SQLite: {config.DB_PATH}（最多 {config.MAX_HOUSEHOLDS} 户）")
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
        "5. `GET /api/inquiries/{征询号}` 凭号查结果。"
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
