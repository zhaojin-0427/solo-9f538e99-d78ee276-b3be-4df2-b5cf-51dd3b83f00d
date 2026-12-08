"""柜台领件预约的请求/响应模型（/docs 中可见、可试）。

术语：
- 交接单（order_no，JD-xxxx）办妥后，其同组各户共用一个柜台领件预约。
- 时段（slot_no，S01…）：每个时段只接待一组（一张单）。
- 预约状态：booked=已入账但未锁定（可被改排）；locked=柜员打电话前锁定（不可挪）；
  completed=已照约领件。
- 排期版本号 schedule_version：每次正式写入（新建/改排/锁定/领件）都 +1，
  柜员凭它判断“自己看到的时段是否已经变了”。
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

_CODE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,31}$"


class BookPickupRequest(BaseModel):
    """为一张已办妥交接单安排柜台领件预约。

    - slot_no：柜员填的、同组各户都能来的时段号；一张单只占一个时段。
    - auto_commit=true（默认）：能排开就直接入账，并在 moved_orders 里告知哪些单被挪了时段；
    - auto_commit=false：只生成改排名单（草稿），不正式入账，等柜员再调确认接口。
    """

    order_no: str = Field(..., pattern=_CODE_PATTERN, description="已办妥交接单号，如 JD-0001")
    slot_no: str = Field(..., pattern=_CODE_PATTERN, description="同组各户都能来的时段号，如 S02")
    auto_commit: bool = Field(
        True,
        description="true=有排法直接入账（新预约和改排一起生效）；false=只给改排名单，等确认",
    )
    note: str | None = Field(None, max_length=200, description="可选备注")

    @field_validator("note")
    @classmethod
    def _strip_note(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None


class CommitDraftRequest(BaseModel):
    """柜员看过改排名单后确认入账（两步式的第二步）。"""

    draft_no: str = Field(..., pattern=_CODE_PATTERN, description="预约接口返回的草稿号，如 PD-0001")


class LockPickupRequest(BaseModel):
    """柜员打电话前按“看到的时段”锁定预约。

    expected_slot_no / expected_version 都可选但建议一起带上：
    若预约已被别的操作改到别的时段（或版本已变），返回 409 冲突并给出当前新时段供核对。
    """

    order_no: str = Field(..., pattern=_CODE_PATTERN, description="要锁定的交接单号")
    expected_slot_no: str | None = Field(None, pattern=_CODE_PATTERN, description="柜员看到的时段号")
    expected_version: int | None = Field(None, ge=1, description="柜员看到的预约版本号")


class CompletePickupRequest(BaseModel):
    """锁定后照约领件：把预约置为 completed（台账保留）。"""

    order_no: str = Field(..., pattern=_CODE_PATTERN)


class AppointmentView(BaseModel):
    order_no: str
    inquiry_no: str
    slot_no: str
    slot_index: int
    slot_label: str
    status: Literal["booked", "locked", "completed"]
    version: int
    note: str | None = None
    locked_at: str | None = None
    completed_at: str | None = None
    created_at: str
    updated_at: str
    # 同组各户（领件人）与组内户数，方便柜员核对“同组各户都能来”。
    household_nos: list[str] = []
    household_names: list[str] = []
    group_size: int = 0


class SlotView(BaseModel):
    slot_no: str
    slot_index: int
    slot_label: str
    occupied: bool
    appointment: AppointmentView | None = None


class MovedOrderView(BaseModel):
    """改排名单中的一条：某张旧预约从哪个时段挪到哪个时段。"""

    order_no: str
    from_slot_no: str
    to_slot_no: str
    locked: bool = False


class SchedulingConflict(BaseModel):
    code: str
    message: str
    slot_no: str | None = None
    blocking_order_no: str | None = None
    blocking_status: str | None = None


class BookingResult(BaseModel):
    """预约/确认草稿的统一结果。"""

    ok: bool
    committed: bool = Field(..., description="true=已正式入账；false=仅生成草稿，等待确认")
    message: str
    schedule_version: int

    order_no: str
    requested_slot_no: str
    appointment: AppointmentView | None = None

    # auto_commit=false 时返回草稿号与改排名单（正式排期不变）。
    draft_no: str | None = None
    draft_status: Literal["proposed", "confirmed", "cancelled"] | None = None
    moved_orders: list[MovedOrderView] = []
    new_appointments: list[AppointmentView] = []
    conflict: SchedulingConflict | None = None


class LockResult(BaseModel):
    ok: bool
    message: str
    schedule_version: int
    order_no: str
    appointment: AppointmentView | None = None
    # 时段已变（乐观锁冲突）时，给出当前新时段供柜员核对。
    current_slot_no: str | None = None
    current_version: int | None = None
    expected_slot_no: str | None = None
    expected_version: int | None = None


class ScheduleView(BaseModel):
    schedule_version: int
    slot_count: int
    slots: list[SlotView]
    appointments: list[AppointmentView]
