"""柜台领件预约核心业务逻辑。

规则（对应需求）：
1. 只有“已办妥”的交接单（handover_orders，其征询 status=completed）才能预约领件。
2. 一张单只占一个时段；每个时段只接待一组（一个户组/一张单）。
3. 柜员填同组各户都能来的时段号。能排开就受理；必要时把“未锁定”的旧预约挪到
   其他空时段（按原时段就近、确定性安置）；锁定（locked）的预约不可挪、
   completed 台账不参与排期。
4. 两种入账方式：
   - auto_commit=true：新预约和改排在同一个 BEGIN IMMEDIATE 事务里一起生效，
     返回哪些单挪了时段；
   - auto_commit=false：只落草稿、返回改排名单，正式排期不变；柜员确认后再生效。
5. 等确认期间旧预约仍可被锁定；确认时重新求解并比对排期版本号，
   只有“名单还能照办”才入账，否则报冲突、原排期照旧。
6. 柜员打电话前按看到的时段锁定预约；时段已变（乐观锁：expected_slot/version 不符）
   则返回当前新时段供核对，不锁定。
7. 排不开：给出冲突说明（被哪张锁定单/哪张单挡住），原排期照旧，不写任何正式数据。

并发：所有写操作都在进程内 WRITE_LOCK + BEGIN IMMEDIATE 中串行完成；
排期版本号 schedule_version 存 meta 表，每次正式写入 +1。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from . import config, db
from .appointment_models import (
    AppointmentView,
    BookingResult,
    CompletePickupRequest,
    LockPickupRequest,
    LockResult,
    MovedOrderView,
    ScheduleView,
    SchedulingConflict,
    SlotView,
)
from .service import ApiError

SCHEDULE_VERSION_KEY = "pickup_schedule_version"


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- 时段与版本

def ensure_counter_slots(conn: sqlite3.Connection) -> None:
    """启动时确保柜台时段表有 config.COUNTER_SLOT_COUNT 个时段（幂等，不删旧时段）。"""
    existing = conn.execute("SELECT COUNT(*) AS c FROM counter_slots").fetchone()["c"]
    if existing >= config.COUNTER_SLOT_COUNT:
        return
    ts = now_iso()
    have = {r["slot_no"] for r in conn.execute("SELECT slot_no FROM counter_slots").fetchall()}
    for idx in range(config.COUNTER_SLOT_COUNT):
        slot_no = f"S{idx + 1:02d}"
        if slot_no in have:
            continue
        conn.execute(
            "INSERT INTO counter_slots(slot_no, slot_index, label, created_at) VALUES (?, ?, ?, ?)",
            (slot_no, idx, f"第 {idx + 1} 时段", ts),
        )


def ensure_counter_slots_boot() -> None:
    with db.WRITE_LOCK, db.immediate_tx() as conn:
        ensure_counter_slots(conn)


def _get_schedule_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (SCHEDULE_VERSION_KEY,)).fetchone()
    return int(row["value"]) if row else 0


def _bump_schedule_version(conn: sqlite3.Connection) -> int:
    """排期版本号 +1 并返回新版本。只在正式写入（非草稿）事务里调用。"""
    new_version = _get_schedule_version(conn) + 1
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (SCHEDULE_VERSION_KEY, str(new_version)),
    )
    return new_version


# ---------------------------------------------------------------- 视图组装

def _group_households(conn: sqlite3.Connection, order_no: str) -> tuple[list[str], list[str]]:
    rows = conn.execute(
        "SELECT DISTINCT giver_household_no AS hh, giver_household_name AS name "
        "FROM handover_items WHERE order_no=? ORDER BY step",
        (order_no,),
    ).fetchall()
    nos = [r["hh"] for r in rows]
    names = [r["name"] for r in rows]
    return nos, names


def _appointment_view(conn: sqlite3.Connection, row: sqlite3.Row) -> AppointmentView:
    slot = conn.execute(
        "SELECT slot_index, label FROM counter_slots WHERE slot_no=?", (row["slot_no"],)
    ).fetchone()
    order = conn.execute(
        "SELECT inquiry_no FROM handover_orders WHERE order_no=?", (row["order_no"],)
    ).fetchone()
    nos, names = _group_households(conn, row["order_no"])
    return AppointmentView(
        order_no=row["order_no"],
        inquiry_no=order["inquiry_no"] if order else "",
        slot_no=row["slot_no"],
        slot_index=slot["slot_index"] if slot else -1,
        slot_label=slot["label"] if slot else row["slot_no"],
        status=row["status"],
        version=row["version"],
        note=row["note"] if "note" in row.keys() else None,
        locked_at=row["locked_at"],
        completed_at=row["completed_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        household_nos=nos,
        household_names=names,
        group_size=len(nos),
    )


def _load_active_appointments(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """参与排期的预约：booked（可挪）与 locked（固定）。completed 为历史台账，不占位。"""
    return conn.execute(
        "SELECT * FROM pickup_appointments WHERE status IN ('booked','locked') ORDER BY id"
    ).fetchall()


def get_schedule() -> ScheduleView:
    with db.session() as conn:
        slots = conn.execute("SELECT * FROM counter_slots ORDER BY slot_index").fetchall()
        active = {r["slot_no"]: r for r in _load_active_appointments(conn)}
        completed = conn.execute(
            "SELECT * FROM pickup_appointments WHERE status='completed' ORDER BY id"
        ).fetchall()
        slot_views: list[SlotView] = []
        for s in slots:
            appt = active.get(s["slot_no"])
            slot_views.append(
                SlotView(
                    slot_no=s["slot_no"],
                    slot_index=s["slot_index"],
                    slot_label=s["label"],
                    occupied=appt is not None,
                    appointment=_appointment_view(conn, appt) if appt else None,
                )
            )
        appt_views = [_appointment_view(conn, r) for r in active.values()]
        appt_views += [_appointment_view(conn, r) for r in completed]
        appt_views.sort(key=lambda v: (v.slot_index, v.order_no))
        return ScheduleView(
            schedule_version=_get_schedule_version(conn),
            slot_count=len(slots),
            slots=slot_views,
            appointments=appt_views,
        )


def get_appointment(order_no: str) -> AppointmentView:
    with db.session() as conn:
        row = conn.execute(
            "SELECT * FROM pickup_appointments WHERE order_no=?", (order_no,)
        ).fetchone()
        if row is None:
            raise ApiError(
                404, "APPOINTMENT_NOT_FOUND",
                f"交接单 {order_no} 还没有柜台领件预约。",
            )
        return _appointment_view(conn, row)


# ---------------------------------------------------------------- 排期求解器

class _NoSolution(Exception):
    def __init__(self, conflict: SchedulingConflict):
        super().__init__(conflict.message)
        self.conflict = conflict


def _solve(
    slots: list[str],
    existing: list[sqlite3.Row],
    new_order_no: str,
    requested_slot: str,
) -> dict[str, str]:
    """求一个可行排期：返回 {order_no: slot_no}（含全部 active 单与新单）。

    约束：
    - locked 单固定在当前时段，不可挪；它占的时段别人不能用。
    - booked 单默认保留原时段（柜员原先填的时段）；当新单要用的时段被 booked 单占用时，
      把被挤的 booked 单改到其他空时段（优先最靠前的空时段，结果确定且尽量贴近原时段）。
    - 新单必须落在 requested_slot（柜员指定该组各户都能来的时段）。
    - 没有空时段安置被挤单 => 排不开（NO_FREE_SLOT）；requested_slot 被 locked 单占用
      => 直接冲突（SLOT_LOCKED_BY_OTHER）。
    """
    assignment: dict[str, str] = {}
    occupied_by: dict[str, str] = {}

    locked_orders = [r for r in existing if r["status"] == "locked"]
    booked_orders = [r for r in existing if r["status"] == "booked"]

    if requested_slot not in set(slots):
        raise _NoSolution(SchedulingConflict(
            code="SLOT_NOT_FOUND",
            message=f"时段号 {requested_slot} 不存在；可选时段：{', '.join(slots)}。",
            slot_no=requested_slot,
        ))

    # 1) 锁定单固定占位（最先放置，任何别的单都不能进这些时段）。
    for r in locked_orders:
        if r["slot_no"] in occupied_by:
            raise _NoSolution(SchedulingConflict(
                code="SLOT_DOUBLE_LOCKED",
                message=f"时段 {r['slot_no']} 同时被两张锁定预约占用，数据异常。",
                slot_no=r["slot_no"],
            ))
        assignment[r["order_no"]] = r["slot_no"]
        occupied_by[r["slot_no"]] = r["order_no"]

    # 2) 新单目标时段若被锁定单占用：直接冲突，锁定不可挪。
    blocker = occupied_by.get(requested_slot)
    if blocker is not None:
        blocker_row = next(r for r in locked_orders if r["order_no"] == blocker)
        raise _NoSolution(SchedulingConflict(
            code="SLOT_LOCKED_BY_OTHER",
            message=(
                f"时段 {requested_slot} 已被交接单 {blocker} 的锁定预约占用，"
                "锁定预约不能挪动；请另选时段或先与该组协调。"
            ),
            slot_no=requested_slot,
            blocking_order_no=blocker,
            blocking_status=blocker_row["status"],
        ))

    # 3) 登记 booked 单的原时段；找出 requested_slot 上需要搬走的 booked 单。
    victims: list[sqlite3.Row] = []
    for r in booked_orders:
        if r["slot_no"] == requested_slot:
            victims.append(r)
            continue
        # 数据完整性兜底：若两张 booked 单占同一时段（不应发生），后者也算待安置。
        if r["slot_no"] in occupied_by:
            victims.append(r)
            continue
        assignment[r["order_no"]] = r["slot_no"]
        occupied_by[r["slot_no"]] = r["order_no"]

    # 4) 被挤的 booked 单按原 slot_index 就近排序，依次放进当前最靠前的空时段。
    #    requested_slot 是新单的保留位，绝不能再分给被挤单。
    slot_index_of = {s: i for i, s in enumerate(slots)}
    for r in sorted(victims, key=lambda x: slot_index_of[x["slot_no"]]):
        free = [s for s in slots if s not in occupied_by and s != requested_slot]
        if not free:
            raise _NoSolution(SchedulingConflict(
                code="NO_FREE_SLOT",
                message=(
                    f"要把交接单 {r['order_no']} 从时段 {r['slot_no']} 挪走，"
                    "但已没有其他空时段可安置；本次预约排不开，原排期保持不变。"
                ),
                slot_no=r["slot_no"],
                blocking_order_no=r["order_no"],
                blocking_status="booked",
            ))
        target = free[0]
        assignment[r["order_no"]] = target
        occupied_by[target] = r["order_no"]

    # 5) 新单占用 requested_slot（此刻它一定空着）。
    if requested_slot in occupied_by:
        raise _NoSolution(SchedulingConflict(
            code="SLOT_COLLISION",
            message=f"时段 {requested_slot} 仍被 {occupied_by[requested_slot]} 占用，无法安置新单。",
            slot_no=requested_slot,
            blocking_order_no=occupied_by[requested_slot],
        ))
    assignment[new_order_no] = requested_slot
    occupied_by[requested_slot] = new_order_no

    # 一致性自检：一张单一个时段、一个时段一组。
    if len(set(assignment.values())) != len(assignment):
        dupes = sorted({s for s in assignment.values()
                        if list(assignment.values()).count(s) > 1})
        raise _NoSolution(SchedulingConflict(
            code="SLOT_COLLISION",
            message=f"排期自检发现时段碰撞：{', '.join(dupes)}。",
        ))
    return assignment


def _build_moves(
    existing: list[sqlite3.Row], assignment: dict[str, str]
) -> list[MovedOrderView]:
    views: list[MovedOrderView] = []
    by_order = {r["order_no"]: r for r in existing}
    for order_no, slot_no in assignment.items():
        old = by_order.get(order_no)
        if old is not None and old["slot_no"] != slot_no:
            views.append(MovedOrderView(
                order_no=order_no,
                from_slot_no=old["slot_no"],
                to_slot_no=slot_no,
                locked=old["status"] == "locked",
            ))
    views.sort(key=lambda m: (m.from_slot_no, m.order_no))
    return views


# ---------------------------------------------------------------- 预约（新建/改排）

def _load_order_for_booking(conn: sqlite3.Connection, order_no: str) -> sqlite3.Row:
    order = conn.execute(
        "SELECT ho.*, i.status AS inquiry_status FROM handover_orders ho "
        "JOIN inquiries i ON i.inquiry_no = ho.inquiry_no WHERE ho.order_no=?",
        (order_no,),
    ).fetchone()
    if order is None:
        raise ApiError(404, "ORDER_NOT_FOUND", f"交接单号 {order_no} 不存在，请核对后再约。")
    if order["inquiry_status"] != "completed":
        raise ApiError(
            409, "ORDER_NOT_READY",
            f"交接单 {order_no} 对应的征询尚未办妥（状态 {order['inquiry_status']}），"
            "只有已办妥的交接单才能安排柜台领件。",
        )
    return order


def _next_draft_seq(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS s FROM booking_drafts").fetchone()["s"]


def _proposal_payload(
    order_no: str, requested_slot: str, assignment: dict[str, str],
    existing: list[sqlite3.Row], moved: list[MovedOrderView], base_version: int,
) -> dict:
    return {
        "order_no": order_no,
        "requested_slot_no": requested_slot,
        "base_schedule_version": base_version,
        "assignment": assignment,
        "moved_orders": [m.model_dump() for m in moved],
        "existing_orders": [r["order_no"] for r in existing],
    }


def book_pickup(req) -> BookingResult:
    """安排领件预约：直接入账或仅出改排名单（草稿）。"""
    with db.WRITE_LOCK, db.immediate_tx() as conn:
        ensure_counter_slots(conn)
        _load_order_for_booking(conn, req.order_no)

        slots = [r["slot_no"] for r in conn.execute(
            "SELECT slot_no FROM counter_slots ORDER BY slot_index").fetchall()]
        existing = _load_active_appointments(conn)

        # 同一单已有有效预约：本次视为“改约”，先校验状态再纳入重排。
        current = conn.execute(
            "SELECT * FROM pickup_appointments WHERE order_no=?", (req.order_no,)
        ).fetchone()
        if current is not None:
            if current["status"] == "locked":
                raise ApiError(
                    409, "APPOINTMENT_LOCKED",
                    f"交接单 {req.order_no} 的预约已锁定在时段 {current['slot_no']}，"
                    "锁定后不能改约；如需调整请先核对当前时段。",
                )
            if current["status"] == "completed":
                raise ApiError(
                    409, "PICKUP_COMPLETED",
                    f"交接单 {req.order_no} 已照约领件，无需再次预约。",
                )
            # booked 改约：从现有集合中取出，作为“新单”重新求解。
            existing = [r for r in existing if r["order_no"] != req.order_no]

        try:
            assignment = _solve(slots, existing, req.order_no, req.slot_no)
        except _NoSolution as exc:
            return BookingResult(
                ok=False, committed=False,
                message=f"排不开：{exc.conflict.message} 原排期照旧，未做任何改动。",
                schedule_version=_get_schedule_version(conn),
                order_no=req.order_no, requested_slot_no=req.slot_no,
                conflict=exc.conflict,
            )

        moved = _build_moves(existing, assignment)
        base_version = _get_schedule_version(conn)

        # ---- 两步式：只落草稿，不动正式排期 ----
        if not req.auto_commit:
            seq = _next_draft_seq(conn)
            draft_no = f"PD-{seq:04d}"
            ts = now_iso()
            # 同一单此前若有待确认草稿，先作废（只保留最新名单）。
            conn.execute(
                "UPDATE booking_drafts SET status='cancelled', decided_at=? "
                "WHERE order_no=? AND status='proposed'",
                (ts, req.order_no),
            )
            payload = _proposal_payload(
                req.order_no, req.slot_no, assignment, existing, moved, base_version)
            conn.execute(
                "INSERT INTO booking_drafts(draft_no, seq, order_no, requested_slot_no, status, "
                "base_schedule_version, proposal_json, created_at) "
                "VALUES (?, ?, ?, ?, 'proposed', ?, ?, ?)",
                (draft_no, seq, req.order_no, req.slot_no, base_version,
                 json.dumps(payload, ensure_ascii=False), ts),
            )
            draft_row = conn.execute(
                "SELECT * FROM booking_drafts WHERE draft_no=?", (draft_no,)).fetchone()
            new_views = _preview_views(conn, draft_row)
            return BookingResult(
                ok=True, committed=False,
                message=(
                    f"已生成改排名单（草稿 {draft_no}），正式排期未变。"
                    f"请柜员核对后调 POST /api/pickups/drafts/{draft_no}/confirm 入账；"
                    f"本次需挪动 {len(moved)} 张旧预约。"
                ),
                schedule_version=base_version,
                order_no=req.order_no, requested_slot_no=req.slot_no,
                draft_no=draft_no, draft_status="proposed",
                moved_orders=moved, new_appointments=new_views,
            )

        # ---- 一步式：新预约与改排一起原子生效 ----
        _apply_assignment(conn, req.order_no, req.slot_no, assignment, existing, req.note)
        new_version = _bump_schedule_version(conn)
        appt_row = conn.execute(
            "SELECT * FROM pickup_appointments WHERE order_no=?", (req.order_no,)).fetchone()
        appt = _appointment_view(conn, appt_row)
        msg = (
            f"已受理：交接单 {req.order_no} 预约时段 {req.slot_no}。"
            if not moved else
            f"已受理：交接单 {req.order_no} 预约时段 {req.slot_no}；为腾出该时段，"
            f"已把 {len(moved)} 张未锁定旧预约改排（见 moved_orders）。"
        )
        return BookingResult(
            ok=True, committed=True, message=msg,
            schedule_version=new_version,
            order_no=req.order_no, requested_slot_no=req.slot_no,
            appointment=appt, moved_orders=moved,
        )


def _apply_assignment(
    conn: sqlite3.Connection, order_no: str, requested_slot: str,
    assignment: dict[str, str], existing: list[sqlite3.Row], note: str | None,
) -> None:
    """在当前事务内把求解结果落到正式表（含改排 + 新预约/改约）。"""
    ts = now_iso()
    by_order = {r["order_no"]: r for r in existing}

    # 1) 改排：只更新 booked 且时段确有变化的单；locked 单不会出现在 moved 里。
    for moved_order, target_slot in assignment.items():
        if moved_order == order_no:
            continue
        old = by_order.get(moved_order)
        if old is None or old["slot_no"] == target_slot or old["status"] != "booked":
            continue
        conn.execute(
            "UPDATE pickup_appointments SET slot_no=?, version=version+1, updated_at=? "
            "WHERE id=? AND status='booked'",
            (target_slot, ts, old["id"]),
        )

    # 2) 新预约或改约。
    current = conn.execute(
        "SELECT * FROM pickup_appointments WHERE order_no=?", (order_no,)).fetchone()
    if current is None:
        conn.execute(
            "INSERT INTO pickup_appointments(order_no, slot_no, status, version, note, "
            "created_at, updated_at) VALUES (?, ?, 'booked', 1, ?, ?, ?)",
            (order_no, requested_slot, note, ts, ts),
        )
    else:
        # 改约：备注以本次提交为准（未带备注则保留原备注）。
        conn.execute(
            "UPDATE pickup_appointments SET slot_no=?, status='booked', version=version+1, "
            "note=COALESCE(?, note), locked_at=NULL, updated_at=? WHERE id=?",
            (requested_slot, note, ts, current["id"]),
        )


def _preview_views(conn: sqlite3.Connection, draft_row: sqlite3.Row) -> list[AppointmentView]:
    """根据草稿方案构造“入账后会是什么样”的预约视图（不落正式表）。"""
    payload = json.loads(draft_row["proposal_json"])
    views: list[AppointmentView] = []
    for order_no, slot_no in sorted(payload["assignment"].items(),
                                    key=lambda kv: kv[0]):
        slot = conn.execute(
            "SELECT slot_index, label FROM counter_slots WHERE slot_no=?", (slot_no,)).fetchone()
        real = conn.execute(
            "SELECT * FROM pickup_appointments WHERE order_no=?", (order_no,)).fetchone()
        nos, names = _group_households(conn, order_no)
        inquiry = conn.execute(
            "SELECT inquiry_no FROM handover_orders WHERE order_no=?", (order_no,)).fetchone()
        views.append(AppointmentView(
            order_no=order_no,
            inquiry_no=inquiry["inquiry_no"] if inquiry else "",
            slot_no=slot_no,
            slot_index=slot["slot_index"] if slot else -1,
            slot_label=slot["label"] if slot else slot_no,
            status=real["status"] if real else "booked",
            version=(real["version"] + 1) if real else 1,
            note=real["note"] if real else None,
            locked_at=real["locked_at"] if real else None,
            completed_at=real["completed_at"] if real else None,
            created_at=real["created_at"] if real else draft_row["created_at"],
            updated_at=draft_row["created_at"],
            household_nos=nos, household_names=names, group_size=len(nos),
        ))
    return views


# ---------------------------------------------------------------- 草稿确认/作废

def list_drafts(status: str | None = None) -> dict:
    with db.session() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM booking_drafts WHERE status=? ORDER BY seq DESC", (status,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM booking_drafts ORDER BY seq DESC").fetchall()
        out = []
        for r in rows:
            payload = json.loads(r["proposal_json"])
            out.append({
                "draft_no": r["draft_no"],
                "order_no": r["order_no"],
                "requested_slot_no": r["requested_slot_no"],
                "status": r["status"],
                "base_schedule_version": r["base_schedule_version"],
                "current_schedule_version": _get_schedule_version(conn),
                "moved_orders": payload.get("moved_orders", []),
                "created_at": r["created_at"],
                "decided_at": r["decided_at"],
            })
        return {"drafts": out}


def get_draft(draft_no: str) -> dict:
    with db.session() as conn:
        r = conn.execute(
            "SELECT * FROM booking_drafts WHERE draft_no=?", (draft_no,)).fetchone()
        if r is None:
            raise ApiError(404, "DRAFT_NOT_FOUND", f"改排草稿 {draft_no} 不存在。")
        payload = json.loads(r["proposal_json"])
        return {
            "draft_no": r["draft_no"],
            "order_no": r["order_no"],
            "requested_slot_no": r["requested_slot_no"],
            "status": r["status"],
            "base_schedule_version": r["base_schedule_version"],
            "current_schedule_version": _get_schedule_version(conn),
            "assignment": payload.get("assignment", {}),
            "moved_orders": payload.get("moved_orders", []),
            "created_at": r["created_at"],
            "decided_at": r["decided_at"],
        }


def confirm_draft(draft_no: str) -> BookingResult:
    """柜员确认改排名单：重新求解复核，名单还能照办才入账，否则原排期照旧。"""
    with db.WRITE_LOCK, db.immediate_tx() as conn:
        ensure_counter_slots(conn)
        draft = conn.execute(
            "SELECT * FROM booking_drafts WHERE draft_no=?", (draft_no,)).fetchone()
        if draft is None:
            raise ApiError(404, "DRAFT_NOT_FOUND", f"改排草稿 {draft_no} 不存在。")
        if draft["status"] == "confirmed":
            raise ApiError(409, "DRAFT_ALREADY_CONFIRMED",
                           f"草稿 {draft_no} 已确认入账，不能重复确认。")
        if draft["status"] == "cancelled":
            raise ApiError(409, "DRAFT_CANCELLED",
                           f"草稿 {draft_no} 已作废（同单生成了更新的名单），请使用最新草稿。")

        payload = json.loads(draft["proposal_json"])
        order_no = draft["order_no"]
        requested_slot = draft["requested_slot_no"]
        current_version = _get_schedule_version(conn)

        # 复核 1：等确认期间排期若已被别的正式写入改变，版本号必然不同。
        if current_version != draft["base_schedule_version"]:
            conn.execute(
                "UPDATE booking_drafts SET status='cancelled', decided_at=? WHERE draft_no=?",
                (now_iso(), draft_no),
            )
            return BookingResult(
                ok=False, committed=False,
                message=(
                    f"排期在草稿 {draft_no} 生成后已变化（版本 {draft['base_schedule_version']} "
                    f"-> {current_version}），原改排名单不能直接照办，已作废该草稿；"
                    "请重新查看当前排期并再约。原排期照旧。"
                ),
                schedule_version=current_version,
                order_no=order_no, requested_slot_no=requested_slot,
                draft_no=draft_no, draft_status="cancelled",
                conflict=SchedulingConflict(
                    code="SCHEDULE_CHANGED",
                    message="等待确认期间排期已被其他操作改变。",
                ),
            )

        # 复核 2：基于当前正式预约重新求解，确认名单仍可行且结果一致。
        existing = _load_active_appointments(conn)
        current_order = conn.execute(
            "SELECT * FROM pickup_appointments WHERE order_no=?", (order_no,)).fetchone()
        if current_order is not None:
            if current_order["status"] in ("locked", "completed"):
                conn.execute(
                    "UPDATE booking_drafts SET status='cancelled', decided_at=? WHERE draft_no=?",
                    (now_iso(), draft_no),
                )
                return BookingResult(
                    ok=False, committed=False,
                    message=(
                        f"等待确认期间，交接单 {order_no} 的预约已被{ '锁定' if current_order['status']=='locked' else '领件'}，"
                        "草稿不能照办，已作废；原排期照旧。"
                    ),
                    schedule_version=current_version,
                    order_no=order_no, requested_slot_no=requested_slot,
                    draft_no=draft_no, draft_status="cancelled",
                    conflict=SchedulingConflict(
                        code="APPOINTMENT_STATE_CHANGED",
                        message=f"该单预约当前状态为 {current_order['status']}。",
                        blocking_order_no=order_no,
                        blocking_status=current_order["status"],
                    ),
                )
            existing = [r for r in existing if r["order_no"] != order_no]

        slots = [r["slot_no"] for r in conn.execute(
            "SELECT slot_no FROM counter_slots ORDER BY slot_index").fetchall()]
        try:
            assignment = _solve(slots, existing, order_no, requested_slot)
        except _NoSolution as exc:
            conn.execute(
                "UPDATE booking_drafts SET status='cancelled', decided_at=? WHERE draft_no=?",
                (now_iso(), draft_no),
            )
            return BookingResult(
                ok=False, committed=False,
                message=f"复核时排不开：{exc.conflict.message} 草稿作废，原排期照旧。",
                schedule_version=current_version,
                order_no=order_no, requested_slot_no=requested_slot,
                draft_no=draft_no, draft_status="cancelled", conflict=exc.conflict,
            )

        # 名单与草稿一致才照办（等确认期间旧预约被锁定会改变可行解）。
        if assignment != payload["assignment"]:
            conn.execute(
                "UPDATE booking_drafts SET status='cancelled', decided_at=? WHERE draft_no=?",
                (now_iso(), draft_no),
            )
            return BookingResult(
                ok=False, committed=False,
                message=(
                    "等待确认期间有旧预约被锁定或改排，复核得到的安排与草稿名单不一致，"
                    "草稿作废；请重新查看当前排期并再约。原排期照旧。"
                ),
                schedule_version=current_version,
                order_no=order_no, requested_slot_no=requested_slot,
                draft_no=draft_no, draft_status="cancelled",
                conflict=SchedulingConflict(
                    code="PLAN_MISMATCH",
                    message="复核排期与草稿名单不一致。",
                ),
            )

        moved = _build_moves(existing, assignment)
        _apply_assignment(conn, order_no, requested_slot, assignment, existing, None)
        new_version = _bump_schedule_version(conn)
        conn.execute(
            "UPDATE booking_drafts SET status='confirmed', decided_at=? WHERE draft_no=?",
            (now_iso(), draft_no),
        )
        appt_row = conn.execute(
            "SELECT * FROM pickup_appointments WHERE order_no=?", (order_no,)).fetchone()
        return BookingResult(
            ok=True, committed=True,
            message=f"草稿 {draft_no} 已确认入账：新预约与 {len(moved)} 张改排一起生效。",
            schedule_version=new_version,
            order_no=order_no, requested_slot_no=requested_slot,
            appointment=_appointment_view(conn, appt_row),
            draft_no=draft_no, draft_status="confirmed", moved_orders=moved,
        )


def cancel_draft(draft_no: str) -> dict:
    with db.WRITE_LOCK, db.immediate_tx() as conn:
        draft = conn.execute(
            "SELECT * FROM booking_drafts WHERE draft_no=?", (draft_no,)).fetchone()
        if draft is None:
            raise ApiError(404, "DRAFT_NOT_FOUND", f"改排草稿 {draft_no} 不存在。")
        if draft["status"] != "proposed":
            return {"ok": True, "draft_no": draft_no, "status": draft["status"],
                    "message": f"草稿已处于 {draft['status']}，无需作废。"}
        conn.execute(
            "UPDATE booking_drafts SET status='cancelled', decided_at=? WHERE draft_no=?",
            (now_iso(), draft_no),
        )
        return {"ok": True, "draft_no": draft_no, "status": "cancelled",
                "message": f"草稿 {draft_no} 已作废，正式排期未受影响。"}


# ---------------------------------------------------------------- 锁定与领件

def lock_pickup(req: LockPickupRequest) -> LockResult:
    """柜员打电话前按看到的时段锁定；时段/版本已变则返回当前新时段供核对。"""
    with db.WRITE_LOCK, db.immediate_tx() as conn:
        row = conn.execute(
            "SELECT * FROM pickup_appointments WHERE order_no=?", (req.order_no,)).fetchone()
        if row is None:
            raise ApiError(404, "APPOINTMENT_NOT_FOUND",
                           f"交接单 {req.order_no} 还没有柜台领件预约，无法锁定。")

        version = _get_schedule_version(conn)

        # 已锁定：幂等回放，返回当前锁定情况。
        if row["status"] == "locked":
            return LockResult(
                ok=True,
                message=f"交接单 {req.order_no} 已锁定在时段 {row['slot_no']}（幂等回放）。",
                schedule_version=version, order_no=req.order_no,
                appointment=_appointment_view(conn, row),
                current_slot_no=row["slot_no"], current_version=row["version"],
                expected_slot_no=req.expected_slot_no, expected_version=req.expected_version,
            )
        if row["status"] == "completed":
            raise ApiError(409, "PICKUP_COMPLETED",
                           f"交接单 {req.order_no} 已完成领件，不能再锁定。")

        # 乐观锁：柜员看到的时段/版本与当前不符 => 不锁定，给新时段核对。
        mismatch_slot = req.expected_slot_no is not None and req.expected_slot_no != row["slot_no"]
        mismatch_version = req.expected_version is not None and req.expected_version != row["version"]
        if mismatch_slot or mismatch_version:
            return LockResult(
                ok=False,
                message=(
                    f"预约已变化：柜员看到的是时段 {req.expected_slot_no}/版本 {req.expected_version}，"
                    f"当前为时段 {row['slot_no']}/版本 {row['version']}。请按当前新时段核对后再锁定。"
                ),
                schedule_version=version, order_no=req.order_no,
                appointment=_appointment_view(conn, row),
                current_slot_no=row["slot_no"], current_version=row["version"],
                expected_slot_no=req.expected_slot_no, expected_version=req.expected_version,
            )

        ts = now_iso()
        conn.execute(
            "UPDATE pickup_appointments SET status='locked', locked_at=?, "
            "version=version+1, updated_at=? WHERE id=? AND status='booked'",
            (ts, ts, row["id"]),
        )
        new_version = _bump_schedule_version(conn)
        row = conn.execute(
            "SELECT * FROM pickup_appointments WHERE order_no=?", (req.order_no,)).fetchone()
        return LockResult(
            ok=True,
            message=f"已锁定：交接单 {req.order_no} 的领件时段 {row['slot_no']} 锁定成功，不可再改排。",
            schedule_version=new_version, order_no=req.order_no,
            appointment=_appointment_view(conn, row),
            current_slot_no=row["slot_no"], current_version=row["version"],
            expected_slot_no=req.expected_slot_no, expected_version=req.expected_version,
        )


def complete_pickup(req: CompletePickupRequest) -> dict:
    """锁定后照约领件。"""
    with db.WRITE_LOCK, db.immediate_tx() as conn:
        row = conn.execute(
            "SELECT * FROM pickup_appointments WHERE order_no=?", (req.order_no,)).fetchone()
        if row is None:
            raise ApiError(404, "APPOINTMENT_NOT_FOUND",
                           f"交接单 {req.order_no} 没有领件预约。")
        if row["status"] == "completed":
            return {"ok": True, "order_no": req.order_no, "status": "completed",
                    "slot_no": row["slot_no"], "replay": True,
                    "message": "该单已领件，重复上报为幂等回放。"}
        if row["status"] != "locked":
            raise ApiError(
                409, "NOT_LOCKED",
                f"交接单 {req.order_no} 的预约尚未锁定（当前 {row['status']}），"
                "请先在打电话前锁定预约，再照约领件。",
            )
        ts = now_iso()
        conn.execute(
            "UPDATE pickup_appointments SET status='completed', completed_at=?, "
            "version=version+1, updated_at=? WHERE id=?",
            (ts, ts, row["id"]),
        )
        new_version = _bump_schedule_version(conn)
        return {"ok": True, "order_no": req.order_no, "status": "completed",
                "slot_no": row["slot_no"], "replay": False,
                "schedule_version": new_version,
                "message": f"交接单 {req.order_no} 已按锁定时段 {row['slot_no']} 完成领件。"}
