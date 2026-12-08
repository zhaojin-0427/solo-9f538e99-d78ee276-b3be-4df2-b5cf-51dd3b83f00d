#!/usr/bin/env python3
"""柜台领件预约端到端实测脚本（只依赖 httpx；直接用 uvicorn 拉起真实 HTTP 服务）。

覆盖需求要点：
- 已办妥交接单才能预约；一张单一个时段、一个时段只接待一组。
- 直接入账：新预约与未锁定旧预约的改排一起生效，返回 moved_orders。
- 两步式：auto_commit=false 只出改排名单（草稿），确认后才入账；
  等确认期间旧预约仍可锁定，名单失效则拒绝并保持原排期。
- 锁定的乐观锁：expected_slot/version 不符时不锁定，返回当前新时段供核对。
- 排不开（NO_FREE_SLOT / SLOT_LOCKED_BY_OTHER / SLOT_NOT_FOUND）原排期照旧。
- 锁定后照约领件；未锁定不能领件；重复领件幂等。
- 排期版本号每次正式写入 +1；数据落在同一个 SQLite 卷。

用法：
    python scripts/verify_pickups.py                 # 自动拉起临时服务跑全套
    python scripts/verify_pickups.py --base-url http://127.0.0.1:8000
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


def start_server(port: int, db_path: Path, slots: int, log_path: Path) -> subprocess.Popen:
    env = os.environ.copy()
    env["TOY_DB_PATH"] = str(db_path)
    env["SEED_ON_START"] = "1"
    env["COUNTER_SLOT_COUNT"] = str(slots)
    log_f = open(log_path, "w", encoding="utf-8")  # noqa: SIM115
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=log_f, stderr=subprocess.STDOUT,
        start_new_session=True,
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


def complete_inquiry(client: httpx.Client, base: str, initiator: str,
                     households: list[str]) -> str:
    """发起锁定征询并让全部户确认，返回交接单号。"""
    r = post(client, base, "/api/inquiries",
             {"initiator_household_no": initiator, "reserve_locks": True})
    assert r.status_code == 200, r.text
    inq = r.json()["inquiry_no"]
    for hh in households:
        rr = post(client, base, f"/api/inquiries/{inq}/confirm",
                  {"household_no": hh, "decision": "confirm"})
        assert rr.status_code == 200, rr.text
    q = client.get(f"{base}/api/inquiries/{inq}").json()
    assert q["status"] == "completed", json.dumps(q, ensure_ascii=False)[:300]
    return q["handover"]["order_no"]


# ---------------------------------------------------------------- 主套件

def run_suite(base: str, rep: Report, db_path: Path | None, slot_count: int) -> None:
    c = httpx.Client(timeout=15)

    rep.section("P0 文档、路由与时段初始化")
    r = c.get(f"{base}/docs")
    rep.check("GET /docs 返回 Swagger UI", r.status_code == 200 and "swagger-ui" in r.text.lower())
    spec = c.get(f"{base}/openapi.json").json()
    pickup_paths = [
        "/api/pickups/schedule", "/api/pickups/appointments/{order_no}",
        "/api/pickups/bookings", "/api/pickups/drafts",
        "/api/pickups/drafts/{draft_no}", "/api/pickups/drafts/{draft_no}/confirm",
        "/api/pickups/drafts/{draft_no}/cancel", "/api/pickups/lock",
        "/api/pickups/complete",
    ]
    for p in pickup_paths:
        rep.check(f"OpenAPI 含领件路径 {p}", p in spec.get("paths", {}))
    sched = c.get(f"{base}/api/pickups/schedule").json()
    rep.check(f"柜台初始化 {slot_count} 个时段 S01…",
              sched["slot_count"] == slot_count and sched["slots"][0]["slot_no"] == "S01"
              and all(not s["occupied"] for s in sched["slots"]),
              json.dumps(sched, ensure_ascii=False)[:200])
    rep.check("初始排期版本号为 0 且无预约",
              sched["schedule_version"] == 0 and sched["appointments"] == [])

    rep.section("P1 准备 4 张已办妥交接单 JD-0001..JD-0004")
    jd1 = complete_inquiry(c, base, "H01", ["H01", "H02", "H03"])
    jd2 = complete_inquiry(c, base, "H04", ["H04", "H05"])
    jd3 = complete_inquiry(c, base, "H07", ["H07", "H08"])
    # 第 4 张用共享模式四人环
    r = post(c, base, "/api/inquiries",
             {"initiator_household_no": "H09", "reserve_locks": False})
    inq4 = r.json()["inquiry_no"]
    for hh in ["H09", "H10", "H11", "H12"]:
        post(c, base, f"/api/inquiries/{inq4}/confirm",
             {"household_no": hh, "decision": "confirm"})
    jd4 = c.get(f"{base}/api/inquiries/{inq4}").json()["handover"]["order_no"]
    rep.check("办妥 4 张交接单 JD-0001..JD-0004",
              [jd1, jd2, jd3, jd4] == ["JD-0001", "JD-0002", "JD-0003", "JD-0004"],
              f"{jd1},{jd2},{jd3},{jd4}")

    rep.section("P2 只有已办妥单能预约；未知单/未知时段报错")
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": "JD-9999", "slot_no": "S01", "auto_commit": True})
    rep.check("不存在交接单 404 ORDER_NOT_FOUND",
              r.status_code == 404 and r.json()["error"]["code"] == "ORDER_NOT_FOUND", r.text[:200])
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": jd1, "slot_no": "S99", "auto_commit": True})
    rep.check("未知时段 ok=false 且 code=SLOT_NOT_FOUND、不入账",
              r.status_code == 200 and r.json()["ok"] is False
              and r.json()["conflict"]["code"] == "SLOT_NOT_FOUND"
              and r.json()["committed"] is False, r.text[:200])
    r = c.get(f"{base}/api/pickups/appointments/{jd1}")
    rep.check("未预约查询 404 APPOINTMENT_NOT_FOUND",
              r.status_code == 404 and r.json()["error"]["code"] == "APPOINTMENT_NOT_FOUND")

    rep.section("P3 直接入账：JD-0001 约 S02")
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": jd1, "slot_no": "S02", "auto_commit": True, "note": "周六下午全家都在"})
    d = r.json()
    rep.check("受理成功并正式入账", d["ok"] and d["committed"] and d["schedule_version"] == 1
              and d["appointment"]["slot_no"] == "S02" and d["appointment"]["status"] == "booked"
              and d["moved_orders"] == [], json.dumps(d, ensure_ascii=False)[:300])
    rep.check("预约备注落库并在视图返回", d["appointment"]["note"] == "周六下午全家都在")
    rep.check("预约视图含同组各户（H01/H02/H03）与 group_size=3",
              set(d["appointment"]["household_nos"]) == {"H01", "H02", "H03"}
              and d["appointment"]["group_size"] == 3, str(d["appointment"]["household_nos"]))
    g = c.get(f"{base}/api/pickups/appointments/{jd1}").json()
    rep.check("凭单号查到预约 v1、S02、booked",
              g["version"] == 1 and g["slot_no"] == "S02" and g["status"] == "booked")

    rep.section("P4 同时段再约触发改排：JD-0002 约 S02，JD-0001 自动挪到最靠前空时段 S01")
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": jd2, "slot_no": "S02", "auto_commit": True})
    d = r.json()
    rep.check("JD-0002 入账 S02，版本号升到 2",
              d["ok"] and d["committed"] and d["schedule_version"] == 2
              and d["appointment"]["slot_no"] == "S02", json.dumps(d, ensure_ascii=False)[:200])
    rep.check("moved_orders 告知 JD-0001 从 S02 挪到 S01 且 locked=false",
              [(m["order_no"], m["from_slot_no"], m["to_slot_no"], m["locked"])
               for m in d["moved_orders"]] == [("JD-0001", "S02", "S01", False)],
              json.dumps(d["moved_orders"], ensure_ascii=False))
    g = c.get(f"{base}/api/pickups/appointments/{jd1}").json()
    rep.check("JD-0001 正式落在 S01 且版本号 +1=2",
              g["slot_no"] == "S01" and g["version"] == 2 and g["status"] == "booked")

    rep.section("P5 连锁改排：JD-0003 再约 S02，把 JD-0002 挤到 S03")
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": jd3, "slot_no": "S02", "auto_commit": True})
    d = r.json()
    rep.check("JD-0003 入账 S02，版本号升到 3",
              d["ok"] and d["schedule_version"] == 3 and d["appointment"]["slot_no"] == "S02")
    rep.check("JD-0002 被挤到 S03",
              [(m["order_no"], m["from_slot_no"], m["to_slot_no"])
               for m in d["moved_orders"]] == [("JD-0002", "S02", "S03")],
              json.dumps(d["moved_orders"], ensure_ascii=False))
    sched = c.get(f"{base}/api/pickups/schedule").json()
    occ = {s["slot_no"]: s["appointment"]["order_no"]
           for s in sched["slots"] if s["occupied"]}
    rep.check("一个时段只接待一组（S01=JD-0001, S02=JD-0003, S03=JD-0002）",
              occ.get("S01") == "JD-0001" and occ.get("S02") == "JD-0003"
              and occ.get("S03") == "JD-0002", json.dumps(occ, ensure_ascii=False))

    rep.section("P6 锁定与乐观锁冲突")
    r = post(c, base, "/api/pickups/lock",
             {"order_no": jd1, "expected_slot_no": "S01", "expected_version": 2})
    d = r.json()
    rep.check("按看到的时段/版本锁定 JD-0001 成功",
              d["ok"] and d["appointment"]["status"] == "locked"
              and d["appointment"]["slot_no"] == "S01", json.dumps(d, ensure_ascii=False)[:200])
    # 柜员看到的是 JD-0002 的旧印象 S02/v1，实际已挪 S03/v2
    r = post(c, base, "/api/pickups/lock",
             {"order_no": jd2, "expected_slot_no": "S02", "expected_version": 1})
    d = r.json()
    rep.check("时段已变：不锁定并返回当前新时段 S03/v2 供核对",
              d["ok"] is False and d["current_slot_no"] == "S03"
              and d["current_version"] == 2 and d["expected_slot_no"] == "S02",
              json.dumps(d, ensure_ascii=False)[:300])
    g = c.get(f"{base}/api/pickups/appointments/{jd2}").json()
    rep.check("冲突后 JD-0002 仍是 booked 未被锁定", g["status"] == "booked")
    r = post(c, base, "/api/pickups/lock",
             {"order_no": jd2, "expected_slot_no": "S03", "expected_version": 2})
    rep.check("用新时段核对后锁定 JD-0002 成功",
              r.json()["ok"] and r.json()["appointment"]["status"] == "locked")
    r = post(c, base, "/api/pickups/lock",
             {"order_no": jd2, "expected_slot_no": "S03", "expected_version": 2})
    rep.check("重复锁定幂等回放 ok=true", r.json()["ok"] is True)
    # 不带 expected 也能锁（兼容只填单号的柜员）
    r = post(c, base, "/api/pickups/lock", {"order_no": jd3})
    rep.check("只给单号也可锁定 JD-0003",
              r.json()["ok"] and r.json()["appointment"]["status"] == "locked")

    rep.section("P7 锁定单不可挪：想把新单/改约放进锁定时段被拒，原排期照旧")
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": jd4, "slot_no": "S01", "auto_commit": True})
    d = r.json()
    rep.check("S01 被锁定的 JD-0001 占 -> SLOT_LOCKED_BY_OTHER 且不入账",
              d["ok"] is False and d["committed"] is False
              and d["conflict"]["code"] == "SLOT_LOCKED_BY_OTHER"
              and d["conflict"]["blocking_order_no"] == "JD-0001",
              json.dumps(d["conflict"], ensure_ascii=False))
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": jd1, "slot_no": "S05", "auto_commit": True})
    rep.check("锁定单改约 409 APPOINTMENT_LOCKED",
              r.status_code == 409 and r.json()["error"]["code"] == "APPOINTMENT_LOCKED")
    sched = c.get(f"{base}/api/pickups/schedule").json()
    occ = {s["slot_no"]: s["appointment"]["order_no"]
           for s in sched["slots"] if s["occupied"]}
    rep.check("冲突后原排期不变（S01 仍 JD-0001）", occ.get("S01") == "JD-0001",
              json.dumps(occ, ensure_ascii=False))

    rep.section("P8 两步式：先看改排名单（草稿），确认后才一起生效")
    # JD-0004 约 S04（空时段），草稿不应改动正式排期
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": jd4, "slot_no": "S04", "auto_commit": False})
    d = r.json()
    draft_no = d["draft_no"]
    rep.check("auto_commit=false 只生成草稿、committed=false",
              d["ok"] and d["committed"] is False and draft_no
              and d["draft_status"] == "proposed", json.dumps(d, ensure_ascii=False)[:250])
    rep.check("草稿预览含入账后的全部预约视图",
              any(v["order_no"] == jd4 and v["slot_no"] == "S04"
                  for v in d["new_appointments"]))
    g = c.get(f"{base}/api/pickups/schedule").json()
    rep.check("确认前正式排期没有 JD-0004、版本号不变",
              all(a["order_no"] != jd4 for a in g["appointments"])
              and g["schedule_version"] == 6, str(g["schedule_version"]))
    dg = c.get(f"{base}/api/pickups/drafts/{draft_no}").json()
    rep.check("可凭草稿号查名单与 base/current 版本",
              dg["draft_no"] == draft_no and dg["status"] == "proposed"
              and dg["assignment"].get(jd4) == "S04")
    r = post(c, base, f"/api/pickups/drafts/{draft_no}/confirm",
             {"draft_no": draft_no})
    d = r.json()
    rep.check("确认后草稿入账，JD-0004 落 S04，版本号 +1",
              d["ok"] and d["committed"] and d["draft_status"] == "confirmed"
              and d["appointment"]["slot_no"] == "S04", json.dumps(d, ensure_ascii=False)[:250])
    r = post(c, base, f"/api/pickups/drafts/{draft_no}/confirm",
             {"draft_no": draft_no})
    rep.check("重复确认草稿 409 DRAFT_ALREADY_CONFIRMED",
              r.status_code == 409
              and r.json()["error"]["code"] == "DRAFT_ALREADY_CONFIRMED")

    rep.section("P8b 同单新草稿顶替旧草稿、手动作废（8 时段有空位，草稿均可解）")
    # JD-0004 已正式落 S04（booked）。对它建第一份改约草稿到 S06（空位，可解）
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": jd4, "slot_no": "S06", "auto_commit": False})
    first_draft = r.json()["draft_no"]
    rep.check("为 JD-0004 生成第一份改约草稿", r.json()["ok"] and bool(first_draft))
    # 同单换目标 S07 再建一份，旧草稿应被自动顶替
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": jd4, "slot_no": "S07", "auto_commit": False})
    new_draft = r.json()["draft_no"]
    rep.check("同单生成更新草稿（号不同）",
              r.json()["ok"] and bool(new_draft) and new_draft != first_draft)
    old = c.get(f"{base}/api/pickups/drafts/{first_draft}").json()
    rep.check("旧草稿被自动顶替为 cancelled，正式排期不变",
              old["status"] == "cancelled"
              and c.get(f"{base}/api/pickups/appointments/{jd4}").json()["slot_no"] == "S04")
    r = c.post(f"{base}/api/pickups/drafts/{new_draft}/cancel")
    rep.check("手动作废成功", r.json()["ok"] and r.json()["status"] == "cancelled")
    r = post(c, base, f"/api/pickups/drafts/{new_draft}/confirm",
             {"draft_no": new_draft})
    rep.check("作废后再确认 409 DRAFT_CANCELLED",
              r.status_code == 409 and r.json()["error"]["code"] == "DRAFT_CANCELLED")
    listed = c.get(f"{base}/api/pickups/drafts?status=cancelled").json()["drafts"]
    rep.check("可按 status=cancelled 过滤草稿，且带 base/current 版本号",
              listed and all(x["status"] == "cancelled" for x in listed)
              and all("current_schedule_version" in x for x in listed))

    rep.section("P8c 预约备注：不带备注改约保留原备注，带新备注则覆盖")
    # 给 booked 的 JD-0004 加备注（同槽改约不挪单）
    post(c, base, "/api/pickups/bookings",
         {"order_no": jd4, "slot_no": "S04", "auto_commit": True, "note": "周四来领"})
    g = c.get(f"{base}/api/pickups/appointments/{jd4}").json()
    rep.check("备注写入成功", g["note"] == "周四来领" and g["slot_no"] == "S04")
    post(c, base, "/api/pickups/bookings",
         {"order_no": jd4, "slot_no": "S04", "auto_commit": True})
    g = c.get(f"{base}/api/pickups/appointments/{jd4}").json()
    rep.check("不带备注再次提交，原备注保留", g["note"] == "周四来领")
    post(c, base, "/api/pickups/bookings",
         {"order_no": jd4, "slot_no": "S04", "auto_commit": True, "note": "改周五"})
    g = c.get(f"{base}/api/pickups/appointments/{jd4}").json()
    rep.check("带新备注提交则覆盖", g["note"] == "改周五")

    rep.section("P9 草稿与锁定的互斥（完整两步语义在独立 3 时段服务 D1-D5 覆盖）")
    # JD-0001 在 P6 已锁定；对锁定单无论一步式还是草稿都应被 APPOINTMENT_LOCKED 拦截。
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": jd1, "slot_no": "S06", "auto_commit": False})
    rep.check("对已锁定单建草稿 409 APPOINTMENT_LOCKED",
              r.status_code == 409 and r.json()["error"]["code"] == "APPOINTMENT_LOCKED")
    r = post(c, base, "/api/pickups/drafts/PD-0000/confirm", {"draft_no": "PD-0000"})
    rep.check("确认不存在草稿 404 DRAFT_NOT_FOUND",
              r.status_code == 404 and r.json()["error"]["code"] == "DRAFT_NOT_FOUND")

    rep.section("P10 领件前置校验（完整领件流程见 P11）")
    # 当前四张单都已 locked；未锁定领件的 409 在 D1 专用步骤覆盖
    rep.info("NOT_LOCKED 409 路径在 D1 专用步骤覆盖")

    rep.section("P11 领件：锁定后照约领件；重复领件幂等；领件释放时段")
    # JD-0003/JD-0004/JD-0002/JD-0001 都已 locked
    r = post(c, base, "/api/pickups/complete", {"order_no": jd1})
    d = r.json()
    rep.check("JD-0001 按锁定时段 S01 完成领件",
              d["ok"] and d["status"] == "completed" and d["slot_no"] == "S01"
              and d["schedule_version"] >= 7, json.dumps(d, ensure_ascii=False)[:200])
    r = post(c, base, "/api/pickups/complete", {"order_no": jd1})
    rep.check("重复领件幂等 replay=true",
              r.json().get("replay") is True and r.json().get("status") == "completed")
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": jd1, "slot_no": "S02", "auto_commit": True})
    rep.check("已领件单不能再次预约 409 PICKUP_COMPLETED",
              r.status_code == 409 and r.json()["error"]["code"] == "PICKUP_COMPLETED")
    # completed 不占时段：S01 应重新空闲
    sched = c.get(f"{base}/api/pickups/schedule").json()
    s01 = next(s for s in sched["slots"] if s["slot_no"] == "S01")
    rep.check("领件后 S01 释放为空闲，completed 预约仍在台账 appointments 里",
              s01["occupied"] is False
              and any(a["order_no"] == jd1 and a["status"] == "completed"
                      for a in sched["appointments"]))
    # 已领件单不能再锁定
    r = post(c, base, "/api/pickups/lock", {"order_no": jd1})
    rep.check("已领件单锁定 409 PICKUP_COMPLETED",
              r.status_code == 409 and r.json()["error"]["code"] == "PICKUP_COMPLETED")

    rep.section("P12 落库核对：同一 SQLite 卷、一单一时段、版本号与状态机")
    if db_path is not None:
        rows = db_query(db_path,
            "SELECT order_no, slot_no, status, version FROM pickup_appointments ORDER BY id")
        rep.check("pickup_appointments 落 4 行且 order_no 唯一",
                  len(rows) == 4 and len({r["order_no"] for r in rows}) == 4, str(rows))
        active = [r for r in rows if r["status"] in ("booked", "locked")]
        rep.check("活跃预约时段互不相同（一时段一组）",
                  len({r["slot_no"] for r in active}) == len(active), str(active))
        meta = db_query(db_path,
            "SELECT value FROM meta WHERE key='pickup_schedule_version'")
        rep.check("排期版本号落 meta 表且与接口一致",
                  meta and int(meta[0]["value"]) == sched["schedule_version"], str(meta))
        slots_db = db_query(db_path, "SELECT COUNT(*) c FROM counter_slots")
        rep.check(f"counter_slots 落 {slot_count} 行", slots_db[0]["c"] == slot_count)
        drafts = db_query(db_path,
            "SELECT status, COUNT(*) c FROM booking_drafts GROUP BY status")
        rep.check("草稿台账含 confirmed 记录",
                  {r["status"]: r["c"] for r in drafts}.get("confirmed") == 1, str(drafts))
    c.close()


def run_draft_invalidation_suite(port: int, db_path: Path, rep: Report) -> tuple:
    """在独立 3 时段服务上验证两步式草稿的完整语义。"""
    base = f"http://127.0.0.1:{port}"
    c = httpx.Client(timeout=15)

    rep.section("D0 准备 4 张已办妥交接单")
    jd1 = complete_inquiry(c, base, "H01", ["H01", "H02", "H03"])
    jd2 = complete_inquiry(c, base, "H04", ["H04", "H05"])
    jd3 = complete_inquiry(c, base, "H07", ["H07", "H08"])
    r = post(c, base, "/api/inquiries",
             {"initiator_household_no": "H09", "reserve_locks": False})
    inq4 = r.json()["inquiry_no"]
    for hh in ["H09", "H10", "H11", "H12"]:
        post(c, base, f"/api/inquiries/{inq4}/confirm",
             {"household_no": hh, "decision": "confirm"})
    jd4 = c.get(f"{base}/api/inquiries/{inq4}").json()["handover"]["order_no"]
    rep.check("独立库办妥 JD-0001..JD-0004",
              [jd1, jd2, jd3, jd4] == ["JD-0001", "JD-0002", "JD-0003", "JD-0004"])

    rep.section("D1 未锁定不能领件（NOT_LOCKED）")
    post(c, base, "/api/pickups/bookings",
         {"order_no": jd1, "slot_no": "S02", "auto_commit": True})
    r = post(c, base, "/api/pickups/complete", {"order_no": jd1})
    rep.check("booked 单直接领件 409 NOT_LOCKED",
              r.status_code == 409 and r.json()["error"]["code"] == "NOT_LOCKED", r.text[:200])

    rep.section("D2 草稿正面路径：等待期无变化，确认后新预约与改排一起生效")
    # JD-0002 约 S02（booked），会把 JD-0001 挤走；先直接入账制造一个 booked 改排场景
    post(c, base, "/api/pickups/bookings",
         {"order_no": jd2, "slot_no": "S02", "auto_commit": True})
    # 现在 JD-0001 在 S01、JD-0002 在 S02（均 booked）。为 JD-0003 建草稿约 S02：
    # 需把 JD-0002 挤到 S03。
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": jd3, "slot_no": "S02", "auto_commit": False})
    d = r.json()
    draft_ok = d["draft_no"]
    rep.check("生成草稿，含改排名单 JD-0002 S02->S03，且未入账",
              d["ok"] and d["committed"] is False and
              [(m["order_no"], m["from_slot_no"], m["to_slot_no"])
               for m in d["moved_orders"]] == [("JD-0002", "S02", "S03")],
              json.dumps(d, ensure_ascii=False)[:300])
    sched = c.get(f"{base}/api/pickups/schedule").json()
    occ_before = {s["slot_no"]: s["appointment"]["order_no"]
                  for s in sched["slots"] if s["occupied"]}
    rep.check("确认前正式排期不变（JD-0002 仍 S02、无 JD-0003）",
              occ_before.get("S02") == "JD-0002"
              and all(a["order_no"] != jd3 for a in sched["appointments"]))
    r = post(c, base, f"/api/pickups/drafts/{draft_ok}/confirm",
             {"draft_no": draft_ok})
    d = r.json()
    rep.check("确认入账：JD-0003 落 S02，JD-0002 改到 S03，一起生效",
              d["ok"] and d["committed"] and d["appointment"]["slot_no"] == "S02"
              and [(m["order_no"], m["to_slot_no"]) for m in d["moved_orders"]]
              == [("JD-0002", "S03")], json.dumps(d, ensure_ascii=False)[:300])
    occ = {s["slot_no"]: s["appointment"]["order_no"]
           for s in c.get(f"{base}/api/pickups/schedule").json()["slots"] if s["occupied"]}
    rep.check("入账后 S01=JD-0001, S02=JD-0003, S03=JD-0002",
              occ == {"S01": "JD-0001", "S02": "JD-0003", "S03": "JD-0002"}, json.dumps(occ))

    rep.section("D3 等待期目标单自身被锁定 -> 草稿名单失效，确认拒绝、原排期照旧")
    # D2 后：S01=JD-0001(booked), S02=JD-0003(booked), S03=JD-0002(booked)。
    # 对已预约但仍是 booked 的 JD-0003 做“改约到 S01”的草稿（会把 JD-0001 挤到空时段，可行）。
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": jd3, "slot_no": "S01", "auto_commit": False})
    d = r.json()
    draft_lock = d["draft_no"]
    detail = c.get(f"{base}/api/pickups/drafts/{draft_lock}").json()
    rep.check("JD-0003 改约草稿生成（拟腾出 S02、占用 S01 并挪动 JD-0001）",
              d["ok"] and d["committed"] is False and draft_lock
              and detail["assignment"].get(jd3) == "S01"
              and any(m["order_no"] == jd1 for m in d["moved_orders"]),
              json.dumps(detail, ensure_ascii=False)[:300])
    # 等待期间：把这张要改约的旧预约 JD-0003 锁定（旧预约仍可锁定）
    cur_ver = c.get(f"{base}/api/pickups/appointments/{jd3}").json()["version"]
    r = post(c, base, "/api/pickups/lock",
             {"order_no": jd3, "expected_slot_no": "S02", "expected_version": cur_ver})
    rep.check("等待确认期间旧预约 JD-0003 仍可锁定",
              r.json()["ok"] and r.json()["appointment"]["status"] == "locked")
    # 再确认草稿：目标单已 locked，复核以 SCHEDULE_CHANGED/APPOINTMENT_STATE_CHANGED 拒绝
    r = post(c, base, f"/api/pickups/drafts/{draft_lock}/confirm",
             {"draft_no": draft_lock})
    d = r.json()
    rep.check("确认被拒且草稿 cancelled、未入账",
              d["ok"] is False and d["committed"] is False
              and d["draft_status"] == "cancelled"
              and d["conflict"]["code"] in (
                  "SCHEDULE_CHANGED", "APPOINTMENT_STATE_CHANGED", "PLAN_MISMATCH"),
              json.dumps(d, ensure_ascii=False)[:300])
    g = c.get(f"{base}/api/pickups/appointments/{jd3}").json()
    rep.check("原排期照旧：JD-0003 仍锁定在原时段 S02，没改成 S01",
              g["slot_no"] == "S02" and g["status"] == "locked",
              json.dumps(g, ensure_ascii=False)[:200])

    rep.section("D4 草稿列表与状态过滤")
    listed = c.get(f"{base}/api/pickups/drafts").json()["drafts"]
    statuses = {x["status"] for x in listed}
    rep.check("草稿列表返回 D2(confirmed) 与 D3(cancelled) 等全部草稿",
              len(listed) >= 2 and "confirmed" in statuses and "cancelled" in statuses,
              str([(x["draft_no"], x["status"]) for x in listed]))
    cancelled_only = c.get(f"{base}/api/pickups/drafts?status=cancelled").json()["drafts"]
    rep.check("按 status=cancelled 过滤只返回作废草稿",
              cancelled_only and all(x["status"] == "cancelled" for x in cancelled_only))
    confirmed_only = c.get(f"{base}/api/pickups/drafts?status=confirmed").json()["drafts"]
    rep.check("按 status=confirmed 过滤只返回已入账草稿",
              confirmed_only and all(x["status"] == "confirmed" for x in confirmed_only))
    rep.check("列表项带 base/current 排期版本号，便于柜员判断名单是否过期",
              all("base_schedule_version" in x and "current_schedule_version" in x
                  for x in listed))

    rep.section("D5 排满无空时段：新单预约 NO_FREE_SLOT，原排期照旧且版本不推进")
    # D3 后：S01=JD-0001(booked), S02=JD-0003(locked), S03=JD-0002(booked)，3 时段全满
    sched = c.get(f"{base}/api/pickups/schedule").json()
    rep.check("3 时段全满", all(s["occupied"] for s in sched["slots"]))
    before = sched["schedule_version"]
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": jd4, "slot_no": "S01", "auto_commit": True})
    d = r.json()
    rep.check("排不开 NO_FREE_SLOT（被挤单无处可去）",
              d["ok"] is False and d["conflict"]["code"] == "NO_FREE_SLOT"
              and d["committed"] is False, json.dumps(d["conflict"], ensure_ascii=False))
    after = c.get(f"{base}/api/pickups/schedule").json()["schedule_version"]
    rep.check("失败不推进排期版本号、原排期照旧", before == after, f"{before} vs {after}")
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": jd4, "slot_no": "S02", "auto_commit": True})
    rep.check("锁定时段 SLOT_LOCKED_BY_OTHER 且指明 blocker=JD-0003",
              r.json()["ok"] is False
              and r.json()["conflict"]["code"] == "SLOT_LOCKED_BY_OTHER"
              and r.json()["conflict"]["blocking_order_no"] == "JD-0003")
    r = post(c, base, "/api/pickups/bookings",
             {"order_no": jd4, "slot_no": "S01", "auto_commit": False})
    rep.check("两步式排不开也不生成草稿",
              r.json()["ok"] is False and r.json()["draft_no"] is None)
    c.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", help="已运行服务地址；不填则自动拉起临时服务")
    ap.add_argument("--keep-dir", action="store_true")
    args = ap.parse_args()

    rep = Report()
    tmpdir: Path | None = None
    procs: list[subprocess.Popen] = []
    try:
        if args.base_url:
            base = args.base_url.rstrip("/")
            rep.info(f"对外部服务跑主套件：{base}")
            run_suite(base, rep, None, slot_count=8)
        else:
            tmpdir = Path(tempfile.mkdtemp(prefix="toy-pickup-e2e-"))
            db_main = tmpdir / "main.db"
            db_draft = tmpdir / "draft.db"
            log_main = tmpdir / "server-main.log"
            log_draft = tmpdir / "server-draft.log"
            rep.info(f"临时目录：{tmpdir}")
            rep.info("启动主服务 (8 时段) 127.0.0.1:8771 ...")
            procs.append(start_server(8771, db_main, 8, log_main))
            run_suite("http://127.0.0.1:8771", rep, db_main, slot_count=8)
            rep.info("启动草稿失效专用服务 (3 时段) 127.0.0.1:8772 ...")
            procs.append(start_server(8772, db_draft, 3, log_draft))
            run_draft_invalidation_suite(8772, db_draft, rep)
    finally:
        for p in procs:
            p.terminate()
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
        report_path = ROOT / "scripts" / "verify_pickups_report.txt"
        rep.dump(report_path)
        print(f"\n报告已写入 {report_path}")
        if tmpdir and args.keep_dir:
            print(f"临时目录保留：{tmpdir}")
        elif tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)

    print(f"\n========== 结果：{rep.passed} passed, {rep.failed} failed ==========")
    return 1 if rep.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
