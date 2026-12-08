"""换物站核心业务逻辑。

状态机（inquiries.status）：
    confirming -- 全部户确认且交接校验/执行成功 --> completed
    confirming -- 某户拒绝 / 交接复核发现玩具已被别组换走等 --> failed（释放本组暂留）

关键保证：
1. 创建征询时把闭环顺序与各户意愿固化为 inquiry_participants 快照（“入账时的状态”）。
2. 暂留有两种模式：reserve_locks=True 时把闭环玩具置 held（其他征询搜不到）；
   False 时玩具保持 available，允许并行征询，冲突在交接提交时复核拦截。
3. 最后一户确认在同一个 ``BEGIN IMMEDIATE`` 事务内复核并原子完成整组交接；
   handover_orders.inquiry_no 唯一 + 征询状态守卫，保证同户重报确认绝不重复出单。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from . import config, db, graph
from .models import (
    ConfirmRequest,
    CreateInquiryRequest,
    ExchangeStep,
    HandoverItemView,
    HandoverView,
    InquiryResult,
    ParticipantView,
    RegisterRequest,
    RegisterResult,
)


class ApiError(Exception):
    def __init__(self, http_status: int, code: str, message: str):
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.message = message


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- 登记

def register_household(req: RegisterRequest) -> RegisterResult:
    with db.WRITE_LOCK, db.immediate_tx() as conn:
        # 先判重：已存在的户/玩具重复上报应给出精确冲突，而不是被“户数上限”掩盖。
        if conn.execute("SELECT 1 FROM households WHERE household_no=?", (req.household_no,)).fetchone():
            raise ApiError(409, "HOUSEHOLD_EXISTS", f"户编号 {req.household_no} 已登记，一户只能带来一件玩具。")

        if conn.execute("SELECT 1 FROM toys WHERE toy_no=?", (req.toy_no,)).fetchone():
            raise ApiError(409, "TOY_EXISTS", f"玩具编号 {req.toy_no} 已被登记。")

        count = conn.execute("SELECT COUNT(*) AS c FROM households").fetchone()["c"]
        if count >= config.MAX_HOUSEHOLDS:
            raise ApiError(
                409,
                "HOUSEHOLD_LIMIT_REACHED",
                f"本站最多登记 {config.MAX_HOUSEHOLDS} 户，当前已达上限，无法再登记新户。",
            )

        if req.wanted_toy_no == req.toy_no:
            raise ApiError(422, "SELF_WANT_NOT_ALLOWED", "愿收玩具编号不能就是本户自带的玩具编号。")

        ts = now_iso()
        conn.execute(
            "INSERT INTO households(household_no, name, created_at) VALUES (?, ?, ?)",
            (req.household_no, req.household_name, ts),
        )
        conn.execute(
            """
            INSERT INTO toys(toy_no, name, household_no, wanted_toy_no, owner_household_no,
                             status, registered_at)
            VALUES (?, ?, ?, ?, ?, 'available', ?)
            """,
            (req.toy_no, req.toy_name, req.household_no, req.wanted_toy_no,
             req.household_no, ts),
        )
        total = conn.execute("SELECT COUNT(*) AS c FROM households").fetchone()["c"]

    return RegisterResult(
        household_no=req.household_no,
        household_name=req.household_name,
        toy_no=req.toy_no,
        toy_name=req.toy_name,
        wanted_toy_no=req.wanted_toy_no,
        household_count=total,
        max_households=config.MAX_HOUSEHOLDS,
    )


def list_registry() -> dict:
    with db.session() as conn:
        rows = conn.execute(
            """
            SELECT h.household_no AS household_no, h.name AS household_name, h.created_at,
                   t.toy_no AS toy_no, t.name AS toy_name, t.wanted_toy_no AS wanted_toy_no,
                   t.owner_household_no AS owner_household_no, t.status AS toy_status,
                   t.held_by_inquiry_no AS held_by_inquiry_no,
                   t.exchanged_by_inquiry_no AS exchanged_by_inquiry_no
            FROM households h
            JOIN toys t ON t.household_no = h.household_no
            ORDER BY h.household_no
            """
        ).fetchall()
        count = conn.execute("SELECT COUNT(*) AS c FROM households").fetchone()["c"]
    return {
        "household_count": count,
        "max_households": config.MAX_HOUSEHOLDS,
        "households": [dict(r) for r in rows],
    }


# ---------------------------------------------------------------- DTO 组装

def _participant_views(conn: sqlite3.Connection, inquiry_no: str) -> list[ParticipantView]:
    rows = conn.execute(
        """
        SELECT p.position, p.household_no, p.household_name, p.toy_no, p.toy_name,
               p.wanted_toy_no, p.receives_toy_no, p.confirm_status, p.confirm_note,
               p.confirmed_at, t.status AS toy_status,
               t.held_by_inquiry_no AS toy_held_by,
               t.exchanged_by_inquiry_no AS toy_exchanged_by
        FROM inquiry_participants p
        LEFT JOIN toys t ON t.toy_no = p.toy_no
        WHERE p.inquiry_no = ?
        ORDER BY p.position
        """,
        (inquiry_no,),
    ).fetchall()
    return [ParticipantView(**dict(r)) for r in rows]


def _exchange_steps(parts: list[ParticipantView]) -> list[ExchangeStep]:
    """按“先满足发起人”的顺序给出交接步骤。

    闭环位置 0 是发起人玩具 T0；位置 i 的户交出 Ti，
    而 Ti 正是位置 i-1 户愿收的玩具。因此第 k 步（k 从 1 开始）：
    位置 k mod n 的户把自己的玩具交给位置 k-1 的户。
    """
    n = len(parts)
    steps: list[ExchangeStep] = []
    for k in range(1, n + 1):
        giver = parts[k % n]
        receiver = parts[k - 1]
        steps.append(
            ExchangeStep(
                step=k,
                giver_household_no=giver.household_no,
                giver_household_name=giver.household_name,
                toy_no=giver.toy_no,
                toy_name=giver.toy_name,
                receiver_household_no=receiver.household_no,
                receiver_household_name=receiver.household_name,
                received_toy_no=giver.toy_no,
            )
        )
    return steps


def _handover_view(conn: sqlite3.Connection, inquiry_no: str) -> HandoverView | None:
    order = conn.execute(
        "SELECT * FROM handover_orders WHERE inquiry_no=?", (inquiry_no,)
    ).fetchone()
    if order is None:
        return None
    items = conn.execute(
        "SELECT * FROM handover_items WHERE order_no=? ORDER BY step", (order["order_no"],)
    ).fetchall()
    return HandoverView(
        order_no=order["order_no"],
        inquiry_no=order["inquiry_no"],
        cycle_size=order["cycle_size"],
        created_at=order["created_at"],
        items=[HandoverItemView(**dict(i)) for i in items],
    )


def _summary(views: list[ParticipantView]) -> dict[str, int]:
    summary = {"total": len(views), "pending": 0, "confirmed": 0, "rejected": 0}
    for p in views:
        summary[p.confirm_status] += 1
    return summary


def build_inquiry_result(
    conn: sqlite3.Connection,
    inq: sqlite3.Row,
    *,
    message: str,
    event: str | None = None,
    replay: bool = False,
) -> InquiryResult:
    parts = _participant_views(conn, inq["inquiry_no"])
    steps = _exchange_steps(parts)
    initiator_row = conn.execute(
        "SELECT name FROM households WHERE household_no=?", (inq["initiator_household_no"],)
    ).fetchone()
    return InquiryResult(
        found=True,
        message=message,
        reason=inq["reason"],
        inquiry_no=inq["inquiry_no"],
        seq=inq["seq"],
        status=inq["status"],
        initiator_household_no=inq["initiator_household_no"],
        initiator_household_name=initiator_row["name"] if initiator_row else None,
        reserve_locks=bool(inq["reserve_locks"]),
        hold_mode="locked" if inq["reserve_locks"] else "shared",
        cycle_size=inq["cycle_size"],
        created_at=inq["created_at"],
        finished_at=inq["finished_at"],
        note=inq["note"] if "note" in inq.keys() else None,
        cycle=parts,
        exchange_steps=steps,
        confirmation_summary=_summary(parts),
        handover=_handover_view(conn, inq["inquiry_no"]),
        replay=replay,
        event=event,
    )


def get_inquiry(inquiry_no: str) -> InquiryResult:
    with db.session() as conn:
        inq = conn.execute("SELECT * FROM inquiries WHERE inquiry_no=?", (inquiry_no,)).fetchone()
        if inq is None:
            raise ApiError(404, "INQUIRY_NOT_FOUND", f"征询号 {inquiry_no} 不存在，请核对后再查。")
        if inq["status"] == "completed":
            message = "该征询已全部确认，整组交接已按入账快照一次办妥。"
        elif inq["status"] == "failed":
            message = f"该征询已结束（未办成）：{inq['reason']}"
        else:
            message = "征询进行中：请各户按征询号提交确认；全部确认后自动一次办妥交接。"
            if inq["reason"]:
                message += f"（备注：{inq['reason']}）"
        return build_inquiry_result(conn, inq, message=message, event="query")


def list_inquiries() -> list[dict]:
    with db.session() as conn:
        rows = conn.execute(
            """
            SELECT i.inquiry_no, i.seq, i.status, i.initiator_household_no,
                   h.name AS initiator_name, i.reserve_locks, i.cycle_size,
                   i.reason, i.created_at, i.finished_at,
                   (SELECT COUNT(*) FROM inquiry_participants p
                      WHERE p.inquiry_no=i.inquiry_no AND p.confirm_status='confirmed') AS confirmed_count,
                   (SELECT COUNT(*) FROM inquiry_participants p
                      WHERE p.inquiry_no=i.inquiry_no AND p.confirm_status='rejected') AS rejected_count
            FROM inquiries i
            JOIN households h ON h.household_no = i.initiator_household_no
            ORDER BY i.seq DESC
            """
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 创建征询

def create_inquiry(req: CreateInquiryRequest) -> InquiryResult:
    with db.WRITE_LOCK, db.immediate_tx() as conn:
        initiator = conn.execute(
            "SELECT * FROM households WHERE household_no=?", (req.initiator_household_no,)
        ).fetchone()
        if initiator is None:
            raise ApiError(404, "HOUSEHOLD_NOT_FOUND", f"发起户 {req.initiator_household_no} 尚未登记。")

        init_toy = conn.execute(
            "SELECT * FROM toys WHERE household_no=?", (req.initiator_household_no,)
        ).fetchone()
        if init_toy is None:  # 理论上被 UNIQUE 约束保证不会发生
            raise ApiError(409, "INITIATOR_HAS_NO_TOY", "发起户名下没有登记玩具。")

        rows = [dict(r) for r in conn.execute("SELECT * FROM toys").fetchall()]
        search = graph.find_cycle_for_initiator(init_toy["toy_no"], rows)

        if not search.found or not search.cycle:
            return InquiryResult(
                found=False,
                message="未能从发起人出发组成人数最少的闭环，本次不生成征询号。",
                reason=search.reason,
                trace=search.trace or [],
                initiator_household_no=req.initiator_household_no,
                reserve_locks=req.reserve_locks,
                hold_mode="locked" if req.reserve_locks else "shared",
            )

        cycle = search.cycle
        n = len(cycle)
        toy_by_no = {r["toy_no"]: r for r in rows}

        seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS s FROM inquiries").fetchone()["s"]
        inquiry_no = f"XQ-{seq:04d}"
        ts = now_iso()

        conn.execute(
            """
            INSERT INTO inquiries(inquiry_no, seq, initiator_household_no, reserve_locks,
                                  status, cycle_size, created_at, note)
            VALUES (?, ?, ?, ?, 'confirming', ?, ?, ?)
            """,
            (inquiry_no, seq, req.initiator_household_no, 1 if req.reserve_locks else 0,
             n, ts, req.note),
        )

        for pos, toy_no in enumerate(cycle):
            t = toy_by_no[toy_no]
            receives = cycle[(pos + 1) % n]
            conn.execute(
                """
                INSERT INTO inquiry_participants
                    (inquiry_no, position, household_no, household_name, toy_no, toy_name,
                     wanted_toy_no, receives_toy_no)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (inquiry_no, pos, t["household_no"],
                 conn.execute("SELECT name FROM households WHERE household_no=?",
                              (t["household_no"],)).fetchone()["name"],
                 t["toy_no"], t["name"], t["wanted_toy_no"], receives),
            )

        if req.reserve_locks:
            conn.executemany(
                "UPDATE toys SET status='held', held_by_inquiry_no=? WHERE toy_no=?",
                [(inquiry_no, toy_no) for toy_no in cycle],
            )
            hold_desc = "已暂留（锁定）本组全部玩具，其他征询不会再选用它们。"
        else:
            hold_desc = "未锁定本组玩具，它们仍可参加其他征询；若被别组先办妥换走，本组交接会在复核时落空。"

        inq = conn.execute("SELECT * FROM inquiries WHERE inquiry_no=?", (inquiry_no,)).fetchone()
        message = (
            f"已从发起人 {initiator['name']}（{req.initiator_household_no}）出发找到 "
            f"{n} 户、{n} 件玩具的最少人数闭环，征询号 {inquiry_no}。"
            f"交换顺序见 exchange_steps（第 1 步先让发起人收到愿收玩具）。"
            f"请各户用 POST /api/inquiries/{inquiry_no}/confirm 逐户确认；"
            f"全部确认后将按入账快照一次办妥整组交接。{hold_desc}"
        )
        return build_inquiry_result(conn, inq, message=message, event="inquiry_created")


# ---------------------------------------------------------------- 失败/交接

def _fail_inquiry(conn: sqlite3.Connection, inquiry_no: str, reason: str) -> None:
    """把征询置为 failed 并释放本组锁定的暂留玩具。"""
    ts = now_iso()
    conn.execute(
        "UPDATE inquiries SET status='failed', reason=?, finished_at=? WHERE inquiry_no=?",
        (reason, ts, inquiry_no),
    )
    # 只释放由本征询暂留的玩具；共享模式下没有 held 行，此语句为空操作。
    conn.execute(
        "UPDATE toys SET status='available', held_by_inquiry_no=NULL "
        "WHERE held_by_inquiry_no=?",
        (inquiry_no,),
    )


def _execute_handover(conn: sqlite3.Connection, inq: sqlite3.Row) -> dict:
    """在当前事务内复核入账状态并原子完成整组交接。返回 {'ok': bool, ...}。"""
    inquiry_no = inq["inquiry_no"]
    parts = conn.execute(
        "SELECT * FROM inquiry_participants WHERE inquiry_no=? ORDER BY position",
        (inquiry_no,),
    ).fetchall()
    n = len(parts)

    # 1) 按入账时快照回查每件玩具的当前状态。
    problems: list[str] = []
    for p in parts:
        t = conn.execute("SELECT * FROM toys WHERE toy_no=?", (p["toy_no"],)).fetchone()
        if t is None:
            problems.append(f"玩具 {p['toy_no']}（{p['toy_name']}）记录已缺失")
            continue
        if t["status"] == "exchanged":
            by = t["exchanged_by_inquiry_no"] or "其他征询"
            problems.append(f"玩具 {p['toy_no']}（{p['toy_name']}）已被征询 {by} 换走")
        elif t["status"] == "held" and t["held_by_inquiry_no"] != inquiry_no:
            problems.append(
                f"玩具 {p['toy_no']}（{p['toy_name']}）正被征询 {t['held_by_inquiry_no']} 暂留"
            )
        if t["owner_household_no"] != p["household_no"]:
            problems.append(
                f"玩具 {p['toy_no']} 当前持有人已不是入账时的 {p['household_no']}"
            )

    if problems:
        reason = "各户均已确认，但按入账时状态复核交接条件失败：" + "；".join(problems) + "。"
        _fail_inquiry(conn, inquiry_no, reason)
        return {"ok": False, "reason": reason}

    # 2) 一次性出交接单 + 明细（order_no 唯一、inquiry_no 唯一，杜绝重复出单）。
    hseq = conn.execute(
        "SELECT COALESCE(MAX(CAST(SUBSTR(order_no, 4) AS INTEGER)), 0) + 1 AS s "
        "FROM handover_orders"
    ).fetchone()["s"]
    order_no = f"JD-{hseq:04d}"
    ts = now_iso()
    conn.execute(
        "INSERT INTO handover_orders(order_no, inquiry_no, cycle_size, created_at) "
        "VALUES (?, ?, ?, ?)",
        (order_no, inquiry_no, n, ts),
    )

    # 3) 按交换顺序写交接明细，并原子地轮换玩具持有人、标记已换走。
    for k in range(1, n + 1):
        giver = parts[k % n]
        receiver = parts[k - 1]
        conn.execute(
            """
            INSERT INTO handover_items
                (order_no, step, giver_household_no, giver_household_name, toy_no, toy_name,
                 receiver_household_no, receiver_household_name, received_toy_no)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (order_no, k, giver["household_no"], giver["household_name"],
             giver["toy_no"], giver["toy_name"],
             receiver["household_no"], receiver["household_name"], giver["toy_no"]),
        )
        conn.execute(
            "UPDATE toys SET owner_household_no=? WHERE toy_no=?",
            (receiver["household_no"], giver["toy_no"]),
        )
        conn.execute(
            "UPDATE toys SET status='exchanged', held_by_inquiry_no=NULL, "
            "exchanged_by_inquiry_no=? WHERE toy_no=?",
            (inquiry_no, giver["toy_no"]),
        )

    conn.execute(
        "UPDATE inquiries SET status='completed', reason=NULL, finished_at=? WHERE inquiry_no=?",
        (ts, inquiry_no),
    )
    return {"ok": True, "order_no": order_no}


# ---------------------------------------------------------------- 确认

def submit_confirmation(inquiry_no: str, req: ConfirmRequest) -> InquiryResult:
    with db.WRITE_LOCK, db.immediate_tx() as conn:
        inq = conn.execute("SELECT * FROM inquiries WHERE inquiry_no=?", (inquiry_no,)).fetchone()
        if inq is None:
            raise ApiError(404, "INQUIRY_NOT_FOUND", f"征询号 {inquiry_no} 不存在。")

        # 先核验该户确实在本征询闭环名单中（外部户不能代为确认/回放）。
        part = conn.execute(
            "SELECT * FROM inquiry_participants WHERE inquiry_no=? AND household_no=?",
            (inquiry_no, req.household_no),
        ).fetchone()
        if part is None:
            raise ApiError(
                404,
                "PARTICIPANT_NOT_IN_INQUIRY",
                f"户 {req.household_no} 不在征询 {inquiry_no} 的闭环名单中，无法代为确认。",
            )

        # 已终态：名单内各户的任何重报都只回放结果，绝不再次出单。
        if inq["status"] == "completed":
            return build_inquiry_result(
                conn, inq,
                message="征询已全部确认并办妥交接；本次为同户重复上报，不重复出单。",
                event="inquiry_already_completed", replay=True,
            )
        if inq["status"] == "failed":
            return build_inquiry_result(
                conn, inq,
                message=f"征询已结束：{inq['reason']}；重复上报不再改变结果。",
                event="inquiry_already_failed", replay=True,
            )

        ts = now_iso()

        # 拒绝：无论此前是否确认过，最新意愿为拒绝即结束征询并释放暂留。
        if req.decision == "reject":
            if part["confirm_status"] == "rejected":
                return build_inquiry_result(
                    conn, inq,
                    message=f"户 {part['household_name']} 已拒绝，征询此前已结束；重复拒绝不重复处理。",
                    event="rejection_replayed", replay=True,
                )
            reason = (
                f"户 {part['household_name']}（{req.household_no}，"
                f"应交出 {part['toy_no']} {part['toy_name']}）拒绝确认参加本次征询"
                + (f"：{req.note}。" if req.note else "。")
                + "征询结束，本组暂留的玩具已释放。"
            )
            conn.execute(
                "UPDATE inquiry_participants SET confirm_status='rejected', confirm_note=?, "
                "confirmed_at=? WHERE id=?",
                (req.note, ts, part["id"]),
            )
            _fail_inquiry(conn, inquiry_no, reason)
            inq = conn.execute("SELECT * FROM inquiries WHERE inquiry_no=?", (inquiry_no,)).fetchone()
            return build_inquiry_result(
                conn, inq, message="已记录拒绝，征询结束并释放本组暂留玩具。",
                event="inquiry_failed_by_rejection",
            )

        # 确认
        if part["confirm_status"] == "confirmed":
            return build_inquiry_result(
                conn, inq,
                message=f"户 {part['household_name']} 此前已确认；同户重报确认是幂等的，不会重复出单。",
                event="confirmation_replayed", replay=True,
            )
        if part["confirm_status"] == "rejected":
            # 理论上征询已 failed（上面的拒绝分支会终态化），兜底回放。
            return build_inquiry_result(
                conn, inq,
                message="该户已拒绝，征询已结束。",
                event="rejection_replayed", replay=True,
            )

        cur = conn.execute(
            "UPDATE inquiry_participants SET confirm_status='confirmed', confirm_note=?, confirmed_at=? "
            "WHERE id=? AND confirm_status='pending'",
            (req.note, ts, part["id"]),
        )
        if cur.rowcount != 1:  # 并发下被别的请求抢先改变状态
            inq = conn.execute("SELECT * FROM inquiries WHERE inquiry_no=?", (inquiry_no,)).fetchone()
            return build_inquiry_result(
                conn, inq, message="该户确认状态已变化，请凭征询号查询最新结果。",
                event="confirmation_state_changed", replay=True,
            )

        pending = conn.execute(
            "SELECT COUNT(*) AS c FROM inquiry_participants "
            "WHERE inquiry_no=? AND confirm_status='pending'",
            (inquiry_no,),
        ).fetchone()["c"]

        if pending > 0:
            inq = conn.execute("SELECT * FROM inquiries WHERE inquiry_no=?", (inquiry_no,)).fetchone()
            confirmed = conn.execute(
                "SELECT COUNT(*) AS c FROM inquiry_participants "
                "WHERE inquiry_no=? AND confirm_status='confirmed'",
                (inquiry_no,),
            ).fetchone()["c"]
            return build_inquiry_result(
                conn, inq,
                message=f"户 {part['household_name']} 已确认（{confirmed}/{len(_participant_views(conn, inquiry_no))} 户）；"
                        f"尚有 {pending} 户待确认，全部确认后自动一次办妥交接。",
                event="confirmed_waiting",
            )

        # 最后一户确认：在同一事务内复核并原子交接。
        outcome = _execute_handover(conn, inq)
        inq = conn.execute("SELECT * FROM inquiries WHERE inquiry_no=?", (inquiry_no,)).fetchone()
        if outcome["ok"]:
            return build_inquiry_result(
                conn, inq,
                message=f"全部 {inq['cycle_size']} 户已确认，整组交接已按入账时状态一次办妥，"
                        f"交接单号 {outcome['order_no']}。可凭征询号 {inquiry_no} 查询。",
                event="handover_completed",
            )
        return build_inquiry_result(
            conn, inq,
            message="全部户虽已确认，但交接复核未通过，征询结束并释放本组暂留玩具，详见 reason。",
            event="inquiry_failed_at_handover",
        )
