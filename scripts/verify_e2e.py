#!/usr/bin/env python3
"""换物站端到端实测脚本（只依赖 httpx；直接用 uvicorn 拉起真实 HTTP 服务）。

用法：
    python scripts/verify_e2e.py                 # 自动拉起两个临时服务跑全套
    python scripts/verify_e2e.py --base-url http://127.0.0.1:8000
                                                 # 对已运行（已播种 12 户）的服务跑主套件

退出码 0 表示全部断言通过。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class Report:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0
        self.lines: list[str] = []

    def section(self, title: str) -> None:
        line = f"\n===== {title} ====="
        print(line)
        self.lines.append(line)

    def info(self, msg: str) -> None:
        print(f"  · {msg}")
        self.lines.append(f"  · {msg}")

    def check(self, name: str, cond: bool, detail: str = "") -> None:
        if cond:
            self.passed += 1
            line = f"  [PASS] {name}"
        else:
            self.failed += 1
            line = f"  [FAIL] {name}"
            if detail:
                line += f" — {detail}"
        print(line)
        self.lines.append(line)
        if detail and not cond:
            self.lines.append(f"         detail: {detail}")

    def dump(self, path: Path) -> None:
        path.write_text("\n".join(self.lines) + "\n", encoding="utf-8")


def wait_health(client: httpx.Client, base: str, timeout: float = 30) -> None:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            r = client.get(f"{base}/api/health", timeout=2)
            if r.status_code == 200 and r.json().get("ok"):
                return
            last = f"status={r.status_code} body={r.text[:200]}"
        except Exception as exc:  # noqa: BLE001
            last = repr(exc)
        time.sleep(0.4)
    raise RuntimeError(f"server not ready at {base}: {last}")


def start_server(port: int, db_path: Path, seed: bool, log_path: Path) -> subprocess.Popen:
    env = os.environ.copy()
    env["TOY_DB_PATH"] = str(db_path)
    env["SEED_ON_START"] = "1" if seed else "0"
    env["MAX_HOUSEHOLDS"] = "12"
    log_f = open(log_path, "w", encoding="utf-8")  # noqa: SIM115
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=log_f, stderr=subprocess.STDOUT,
    )
    client = httpx.Client(timeout=10)
    wait_health(client, f"http://127.0.0.1:{port}")
    client.close()
    return proc


def db_query(db_path: Path, sql: str, args: tuple = ()) -> list[dict]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def post(client: httpx.Client, base: str, path: str, body: dict) -> httpx.Response:
    return client.post(f"{base}{path}", json=body)


def confirm(client: httpx.Client, base: str, inq: str, household: str,
            decision: str = "confirm", note: str | None = None) -> dict:
    r = post(client, base, f"/api/inquiries/{inq}/confirm",
             {"household_no": household, "decision": decision, "note": note})
    assert r.status_code == 200, f"confirm {household} -> {r.status_code}: {r.text}"
    return r.json()


# ---------------------------------------------------------------- 主套件（播种库）

def run_seeded_suite(base: str, rep: Report, db_path: Path | None) -> None:
    c = httpx.Client(timeout=15)

    rep.section("S0 服务与 /docs")
    r = c.get(f"{base}/api/health")
    rep.check("GET /api/health 200 ok", r.status_code == 200 and r.json().get("ok") is True, r.text)
    r = c.get(f"{base}/docs")
    rep.check("GET /docs 返回 Swagger UI", r.status_code == 200 and "swagger-ui" in r.text.lower(),
              f"{r.status_code}")
    r = c.get(f"{base}/openapi.json")
    spec = r.json()
    for path in ["/api/register", "/api/inquiries", "/api/inquiries/{inquiry_no}",
                 "/api/inquiries/{inquiry_no}/confirm", "/api/households"]:
        rep.check(f"OpenAPI 含路径 {path}", path in spec.get("paths", {}))

    rep.section("S1 剧情主线：H01 小车 -> H02 拼图 -> H03 积木 -> 小车（锁定暂留，全部确认办妥）")
    reg = c.get(f"{base}/api/households").json()
    rep.check("播种 12 户", reg["household_count"] == 12 and reg["max_households"] == 12,
              str(reg["household_count"]))

    r = post(c, base, "/api/inquiries",
             {"initiator_household_no": "H01", "reserve_locks": True})
    rep.check("创建征询 HTTP 200", r.status_code == 200, r.text)
    created = r.json()
    rep.check("返回 found=true 与征询号 XQ-0001",
              created["found"] and created["inquiry_no"] == "XQ-0001", json.dumps(created, ensure_ascii=False)[:400])
    rep.check("最少闭环为 3 户", created["cycle_size"] == 3 and len(created["cycle"]) == 3,
              str(created.get("cycle_size")))
    cyc_toys = [p["toy_no"] for p in created["cycle"]]
    rep.check("闭环顺序 T01->T02->T03", cyc_toys == ["T01", "T02", "T03"], str(cyc_toys))
    steps = [(s["step"], s["giver_household_no"], s["toy_no"], s["receiver_household_no"])
             for s in created["exchange_steps"]]
    rep.check("交换顺序先满足发起人：H02 交 T02 给 H01；H03 交 T03 给 H02；H01 交 T01 给 H03",
              steps == [(1, "H02", "T02", "H01"), (2, "H03", "T03", "H02"), (3, "H01", "T01", "H03")],
              str(steps))
    rep.check("锁定模式 hold_mode=locked", created["hold_mode"] == "locked")
    rep.check("三户初始均 pending",
              all(p["confirm_status"] == "pending" for p in created["cycle"]))

    d1 = confirm(c, base, "XQ-0001", "H01")
    rep.check("H01 确认后等待其余户", d1["event"] == "confirmed_waiting"
              and d1["confirmation_summary"]["confirmed"] == 1
              and d1["confirmation_summary"]["pending"] == 2, json.dumps(d1["confirmation_summary"]))
    d1b = confirm(c, base, "XQ-0001", "H01")
    rep.check("同户重复确认幂等（不报错、不推进异常）",
              d1b["replay"] is True and d1b["event"] == "confirmation_replayed"
              and d1b["confirmation_summary"]["confirmed"] == 1, d1b["event"])
    d2 = confirm(c, base, "XQ-0001", "H02")
    rep.check("H02 确认后 2/3", d2["confirmation_summary"]["confirmed"] == 2
              and d2["confirmation_summary"]["pending"] == 1)
    d3 = confirm(c, base, "XQ-0001", "H03")
    rep.check("最后一户确认触发一次办妥", d3["event"] == "handover_completed"
              and d3["status"] == "completed", d3.get("event"))
    rep.check("生成交接单 JD-0001 且含 3 条明细",
              d3["handover"] is not None and d3["handover"]["order_no"] == "JD-0001"
              and len(d3["handover"]["items"]) == 3, str(d3.get("handover")))

    q = c.get(f"{base}/api/inquiries/XQ-0001").json()
    rep.check("凭征询号查询为 completed", q["status"] == "completed" and q["handover"]["order_no"] == "JD-0001")
    dup = confirm(c, base, "XQ-0001", "H01")
    rep.check("办妥后同户重报确认只回放、不出新单",
              dup["replay"] is True and dup["event"] == "inquiry_already_completed"
              and dup["handover"]["order_no"] == "JD-0001", dup["event"])

    reg = c.get(f"{base}/api/households").json()["households"]
    by_toy = {h["toy_no"]: h for h in reg}
    rep.check("交接后 T02 拼图归 H01（小车家收到愿收拼图）",
              by_toy["T02"]["owner_household_no"] == "H01"
              and by_toy["T02"]["toy_status"] == "exchanged"
              and by_toy["T02"]["exchanged_by_inquiry_no"] == "XQ-0001", str(by_toy["T02"]))
    rep.check("交接后 T03 积木归 H02（拼图家收到愿收积木）",
              by_toy["T03"]["owner_household_no"] == "H02")
    rep.check("交接后 T01 小车归 H03（积木家收到愿收小车）",
              by_toy["T01"]["owner_household_no"] == "H03")

    if db_path is not None:
        orders = db_query(db_path, "SELECT order_no, inquiry_no FROM handover_orders ORDER BY order_no")
        items = db_query(db_path, "SELECT COUNT(*) c FROM handover_items WHERE order_no='JD-0001'")
        rep.check("落库：handover_orders 仅 1 张单且关联 XQ-0001",
                  orders == [{"order_no": "JD-0001", "inquiry_no": "XQ-0001"}], str(orders))
        rep.check("落库：JD-0001 恰 3 条交接明细", items[0]["c"] == 3, str(items))

    rep.section("S2 落空-拒绝：H04/H05 二人闭环锁定，H05 拒绝 -> 征询失败并释放暂留")
    r = post(c, base, "/api/inquiries",
             {"initiator_household_no": "H04", "reserve_locks": True})
    cr = r.json()
    rep.check("创建 XQ-0002 二人闭环 [T04,T05]",
              cr["found"] and cr["inquiry_no"] == "XQ-0002" and cr["cycle_size"] == 2
              and [p["toy_no"] for p in cr["cycle"]] == ["T04", "T05"],
              json.dumps(cr, ensure_ascii=False)[:300])
    rep.check("步骤1 为 H05 交 T05 皮球给发起人 H04",
              (cr["exchange_steps"][0]["giver_household_no"], cr["exchange_steps"][0]["toy_no"],
               cr["exchange_steps"][0]["receiver_household_no"]) == ("H05", "T05", "H04"))
    confirm(c, base, "XQ-0002", "H04", "confirm")
    rej = confirm(c, base, "XQ-0002", "H05", "reject", note="这周不想换了")
    rep.check("拒绝后征询 failed 且原因含拒绝户 H05",
              rej["status"] == "failed" and rej["event"] == "inquiry_failed_by_rejection"
              and "H05" in (rej["reason"] or "") and "拒绝" in (rej["reason"] or ""),
              rej.get("reason"))
    q2 = c.get(f"{base}/api/inquiries/XQ-0002").json()
    rep.check("凭号查询到失败原因与拒绝计数",
              q2["status"] == "failed" and q2["confirmation_summary"]["rejected"] == 1
              and "释放" in (q2["reason"] or ""), q2.get("reason"))
    reg = {h["toy_no"]: h for h in c.get(f"{base}/api/households").json()["households"]}
    rep.check("释放后 T04/T05 回到 available 且无暂留征询",
              reg["T04"]["toy_status"] == "available" and reg["T04"]["held_by_inquiry_no"] is None
              and reg["T05"]["toy_status"] == "available" and reg["T05"]["held_by_inquiry_no"] is None,
              f"{reg['T04']['toy_status']}/{reg['T05']['toy_status']}")
    replay_rej = confirm(c, base, "XQ-0002", "H05", "reject")
    rep.check("重复拒绝幂等回放（不重复处理、不生成单据）",
              replay_rej["replay"] is True
              and replay_rej["event"] in ("rejection_replayed", "inquiry_already_failed")
              and replay_rej["status"] == "failed",
              f"{replay_rej['event']}")
    late = confirm(c, base, "XQ-0002", "H04", "confirm")
    rep.check("终态后迟到确认只回放", late["replay"] is True and late["event"] == "inquiry_already_failed")
    if db_path is not None:
        orders = db_query(db_path, "SELECT COUNT(*) c FROM handover_orders WHERE inquiry_no='XQ-0002'")
        rep.check("拒绝的征询没有生成交接单", orders[0]["c"] == 0, str(orders))

    rep.section("S3 凑不成：H06 玩偶链进入 T07/T08 二人环但不经过 H06")
    r = post(c, base, "/api/inquiries",
             {"initiator_household_no": "H06", "reserve_locks": True})
    nr = r.json()
    rep.check("H06 返回 found=false 且不发征询号",
              r.status_code == 200 and nr["found"] is False and nr["inquiry_no"] is None,
              json.dumps(nr, ensure_ascii=False)[:300])
    rep.check("原因解释链路与不闭合",
              "T06" in (nr["reason"] or "") and "不经过发起人" in (nr["reason"] or ""), nr.get("reason"))
    r = post(c, base, "/api/inquiries", {"initiator_household_no": "H99", "reserve_locks": True})
    rep.check("未知发起户返回 404 错误码 HOUSEHOLD_NOT_FOUND",
              r.status_code == 404 and r.json()["error"]["code"] == "HOUSEHOLD_NOT_FOUND", r.text[:200])
    r = c.get(f"{base}/api/inquiries/NO-SUCH")
    rep.check("查不存在征询号返回 404 INQUIRY_NOT_FOUND",
              r.status_code == 404 and r.json()["error"]["code"] == "INQUIRY_NOT_FOUND")
    r = post(c, base, f"/api/inquiries/XQ-0001/confirm",
              {"household_no": "H99", "decision": "confirm"})
    rep.check("非闭环户确认返回 404 PARTICIPANT_NOT_IN_INQUIRY",
              r.status_code == 404 and r.json()["error"]["code"] == "PARTICIPANT_NOT_IN_INQUIRY",
              f"{r.status_code} {r.text[:200]}")

    rep.section("S4 落空-玩具已被别组换走：H09..H12 共享模式建两个同环征询 A/B")
    a = post(c, base, "/api/inquiries",
             {"initiator_household_no": "H09", "reserve_locks": False}).json()
    b = post(c, base, "/api/inquiries",
             {"initiator_household_no": "H09", "reserve_locks": False}).json()
    rep.check("共享模式连续建出 XQ-0003(A) 与 XQ-0004(B)，同为 4 人环",
              a["found"] and a["inquiry_no"] == "XQ-0003" and a["cycle_size"] == 4
              and b["inquiry_no"] == "XQ-0004"
              and [p["toy_no"] for p in a["cycle"]] == [p["toy_no"] for p in b["cycle"]]
              == ["T09", "T10", "T11", "T12"],
              f"{a.get('inquiry_no')}/{b.get('inquiry_no')}")
    rep.check("共享模式不改玩具状态（仍 available）",
              all(h["toy_status"] == "available"
                  for h in c.get(f"{base}/api/households").json()["households"]
                  if h["toy_no"] in {"T09", "T10", "T11", "T12"}))
    for hh in ["H09", "H10", "H11"]:
        confirm(c, base, "XQ-0003", hh)
    a_done = confirm(c, base, "XQ-0003", "H12")
    rep.check("A 组四户确认后办妥 JD-0002",
              a_done["event"] == "handover_completed" and a_done["handover"]["order_no"] == "JD-0002",
              a_done.get("event"))
    reg = {h["toy_no"]: h for h in c.get(f"{base}/api/households").json()["households"]}
    rep.check("T09..T12 已被 XQ-0003 换走",
              all(reg[t]["toy_status"] == "exchanged"
                  and reg[t]["exchanged_by_inquiry_no"] == "XQ-0003"
                  for t in ["T09", "T10", "T11", "T12"]))
    for hh in ["H09", "H10", "H11"]:
        confirm(c, base, "XQ-0004", hh)
    b_last = confirm(c, base, "XQ-0004", "H12")
    rep.check("B 组全部确认但交接复核拦截 -> failed",
              b_last["status"] == "failed" and b_last["event"] == "inquiry_failed_at_handover",
              b_last.get("event"))
    rep.check("失败原因明确指出玩具已被 XQ-0003 换走",
              "XQ-0003" in (b_last["reason"] or "") and "换走" in (b_last["reason"] or ""),
              b_last.get("reason"))
    qb = c.get(f"{base}/api/inquiries/XQ-0004").json()
    rep.check("凭 XQ-0004 查询为 failed 且无交接单",
              qb["status"] == "failed" and qb["handover"] is None, str(qb.get("status")))
    if db_path is not None:
        orders = db_query(db_path, "SELECT inquiry_no FROM handover_orders ORDER BY order_no")
        rep.check("落库：只有 XQ-0001、XQ-0003 两张交接单，B(XQ-0004) 未出单",
                  [r["inquiry_no"] for r in orders] == ["XQ-0001", "XQ-0003"], str(orders))

    rep.section("S5 锁定互斥与办完后发起人不可再发起（复用 S2 释放后的 H04/H05）")
    cc = post(c, base, "/api/inquiries",
              {"initiator_household_no": "H04", "reserve_locks": True}).json()
    rep.check("H04/H05 释放后可再建锁定征询 XQ-0005",
              cc["found"] and cc["inquiry_no"] == "XQ-0005" and cc["cycle_size"] == 2,
              cc.get("inquiry_no"))
    reg = {h["toy_no"]: h for h in c.get(f"{base}/api/households").json()["households"]}
    rep.check("T04/T05 被 XQ-0005 暂留 held",
              reg["T04"]["toy_status"] == "held" and reg["T04"]["held_by_inquiry_no"] == "XQ-0005"
              and reg["T05"]["toy_status"] == "held", str(reg["T04"]))
    dd = post(c, base, "/api/inquiries",
              {"initiator_household_no": "H05", "reserve_locks": True}).json()
    rep.check("被暂留的玩具不能进入新征询（found=false 且原因含暂留）",
              dd["found"] is False and "暂留" in (dd["reason"] or ""), dd.get("reason"))
    f1 = confirm(c, base, "XQ-0005", "H04")
    f2 = confirm(c, base, "XQ-0005", "H05")
    rep.check("XQ-0005 两户确认后办妥 JD-0003",
              f2["event"] == "handover_completed" and f2["handover"]["order_no"] == "JD-0003",
              f2.get("event"))
    again = post(c, base, "/api/inquiries",
                 {"initiator_household_no": "H04", "reserve_locks": True}).json()
    rep.check("已换走玩具的发起人再次征询被拒（原因含已完成征询号）",
              again["found"] is False and "XQ-0005" in (again["reason"] or ""), again.get("reason"))

    rep.section("S6 12 户上限与登记冲突")
    r = post(c, base, "/api/register",
             {"household_no": "H13", "household_name": "第十三户", "toy_no": "T13",
              "toy_name": "新玩具", "wanted_toy_no": "T01"})
    rep.check("第 13 户登记返回 409 HOUSEHOLD_LIMIT_REACHED",
              r.status_code == 409 and r.json()["error"]["code"] == "HOUSEHOLD_LIMIT_REACHED", r.text[:200])
    r = post(c, base, "/api/register",
             {"household_no": "H01", "household_name": "重复户", "toy_no": "T99",
              "toy_name": "X", "wanted_toy_no": "T02"})
    rep.check("重复户编号返回 409 HOUSEHOLD_EXISTS",
              r.status_code == 409 and r.json()["error"]["code"] == "HOUSEHOLD_EXISTS", r.text[:200])
    r = post(c, base, "/api/register",
             {"household_no": "H13!", "household_name": "非法编号", "toy_no": "T13",
              "toy_name": "X", "wanted_toy_no": "T01"})
    rep.check("非法户编号（含感叹号）被 422 拒绝", r.status_code == 422, f"{r.status_code} {r.text[:160]}")
    r = post(c, base, "/api/register",
             {"household_no": "H13", "household_name": "", "toy_no": "T13",
              "toy_name": "X", "wanted_toy_no": "T01"})
    rep.check("空白户名称被 422 拒绝", r.status_code == 422, f"{r.status_code} {r.text[:160]}")
    c.close()


# ---------------------------------------------------------------- 空库注册套件

STORY = [
    ("H01", "小车家", "T01", "小车", "T02"),
    ("H02", "拼图家", "T02", "拼图", "T03"),
    ("H03", "积木家", "T03", "积木", "T01"),
]


def run_registration_suite(base: str, rep: Report, db_path: Path | None) -> None:
    c = httpx.Client(timeout=15)
    rep.section("R1 空库纯 API 登记题目剧情三户并跑通交接")
    for hh, name, toy, tname, wanted in STORY:
        r = post(c, base, "/api/register",
                 {"household_no": hh, "household_name": name, "toy_no": toy,
                  "toy_name": tname, "wanted_toy_no": wanted})
        rep.check(f"登记 {hh}/{toy}", r.status_code == 200 and r.json()["ok"] is True, r.text[:200])
    reg = c.get(f"{base}/api/households").json()
    rep.check("登记后共 3 户，上限仍为 12", reg["household_count"] == 3 and reg["max_households"] == 12)

    r = post(c, base, "/api/register",
             {"household_no": "H01", "household_name": "小车家", "toy_no": "T99",
              "toy_name": "重复户玩具", "wanted_toy_no": "T02"})
    rep.check("同户二次登记 409 HOUSEHOLD_EXISTS",
              r.status_code == 409 and r.json()["error"]["code"] == "HOUSEHOLD_EXISTS", r.text[:200])
    r = post(c, base, "/api/register",
             {"household_no": "H04", "household_name": "重复玩具家", "toy_no": "T01",
              "toy_name": "另一辆小车", "wanted_toy_no": "T02"})
    rep.check("重复玩具编号 409 TOY_EXISTS",
              r.status_code == 409 and r.json()["error"]["code"] == "TOY_EXISTS", r.text[:200])
    r = post(c, base, "/api/register",
             {"household_no": "H05", "household_name": "自转家", "toy_no": "T05",
              "toy_name": "陀螺", "wanted_toy_no": "T05"})
    rep.check("愿收自己的玩具 422 SELF_WANT_NOT_ALLOWED",
              r.status_code == 422 and r.json()["error"]["code"] == "SELF_WANT_NOT_ALLOWED", r.text[:200])
    r = post(c, base, "/api/register",
             {"household_no": "bad house", "household_name": "x", "toy_no": "T1",
              "toy_name": "x", "wanted_toy_no": "T2"})
    rep.check("非法户编号被 422 拒绝", r.status_code == 422, r.text[:200])

    cr = post(c, base, "/api/inquiries",
              {"initiator_household_no": "H01", "reserve_locks": False}).json()
    rep.check("纯登记数据上找到剧情 3 人环并生成 XQ-0001",
              cr["found"] and cr["inquiry_no"] == "XQ-0001"
              and [p["toy_no"] for p in cr["cycle"]] == ["T01", "T02", "T03"],
              json.dumps(cr, ensure_ascii=False)[:300])
    for hh in ["H01", "H02", "H03"]:
        confirm(c, base, "XQ-0001", hh)
    q = c.get(f"{base}/api/inquiries/XQ-0001").json()
    rep.check("剧情环办妥 completed/JD-0001",
              q["status"] == "completed" and q["handover"]["order_no"] == "JD-0001")
    by_toy = {h["toy_no"]: h for h in c.get(f"{base}/api/households").json()["households"]}
    rep.check("归属轮换正确：T02->H01、T03->H02、T01->H03",
              by_toy["T02"]["owner_household_no"] == "H01"
              and by_toy["T03"]["owner_household_no"] == "H02"
              and by_toy["T01"]["owner_household_no"] == "H03")

    rep.section("R2 愿收编号尚未登记时给出明确凑不成原因")
    r = post(c, base, "/api/register",
             {"household_no": "H10", "household_name": "待配家", "toy_no": "T10",
              "toy_name": "风筝", "wanted_toy_no": "T999"})
    rep.check("可登记悬空愿收编号（登记不强制目标存在）", r.status_code == 200, r.text[:200])
    nr = post(c, base, "/api/inquiries",
              {"initiator_household_no": "H10", "reserve_locks": True}).json()
    rep.check("悬空目标导致 found=false 且原因含尚未登记",
              nr["found"] is False and "尚未在本站登记" in (nr["reason"] or ""), nr.get("reason"))
    c.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", help="已运行服务地址；不填则自动拉起临时服务")
    ap.add_argument("--keep-dir", action="store_true", help="保留临时目录与服务日志")
    args = ap.parse_args()

    rep = Report()
    tmpdir: Path | None = None
    procs: list[subprocess.Popen] = []
    db_a = db_b = None
    try:
        if args.base_url:
            base_a = args.base_url.rstrip("/")
            rep.info(f"对外部服务跑主套件：{base_a}")
            run_seeded_suite(base_a, rep, None)
        else:
            tmpdir = Path(tempfile.mkdtemp(prefix="toy-e2e-"))
            db_a = tmpdir / "seeded.db"
            db_b = tmpdir / "clean.db"
            log_a = tmpdir / "server-seeded.log"
            log_b = tmpdir / "server-clean.log"
            rep.info(f"临时目录：{tmpdir}")
            rep.info("启动播种服务 (12 户) 127.0.0.1:8765 ...")
            procs.append(start_server(8765, db_a, True, log_a))
            rep.info("启动空库服务 127.0.0.1:8766 ...")
            procs.append(start_server(8766, db_b, False, log_b))
            run_seeded_suite("http://127.0.0.1:8765", rep, db_a)
            run_registration_suite("http://127.0.0.1:8766", rep, db_b)
    finally:
        for p in procs:
            p.terminate()
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
        report_path = ROOT / "scripts" / "verify_report.txt"
        rep.dump(report_path)
        print(f"\n报告已写入 {report_path}")
        if tmpdir and args.keep_dir:
            print(f"临时目录保留：{tmpdir}")
        elif tmpdir and not args.keep_dir:
            shutil.rmtree(tmpdir, ignore_errors=True)

    print(f"\n========== 结果：{rep.passed} passed, {rep.failed} failed ==========")
    return 1 if rep.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
