"""Pydantic 请求/响应模型（/docs 中可见、可试）。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

_CODE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,31}$"


class RegisterRequest(BaseModel):
    """登记一户：户编号、称呼、带来的一件玩具及其愿收玩具编号。"""

    household_no: str = Field(..., pattern=_CODE_PATTERN, description="户编号，如 H01")
    household_name: str = Field(..., min_length=1, max_length=32, description="户名称/称呼，如 小车家")
    toy_no: str = Field(..., pattern=_CODE_PATTERN, description="本户带来的玩具编号，如 T01")
    toy_name: str = Field(..., min_length=1, max_length=32, description="玩具名称，如 小车")
    wanted_toy_no: str = Field(..., pattern=_CODE_PATTERN, description="愿收的玩具编号，如 T02")

    @field_validator("household_name", "toy_name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("名称不能为空白")
        return v


class CreateInquiryRequest(BaseModel):
    """从某户发起人发起征询。"""

    initiator_household_no: str = Field(..., pattern=_CODE_PATTERN, description="发起户编号")
    reserve_locks: bool = Field(
        True,
        description="true=征询期间暂留(锁定)本组玩具，其他征询不能使用；false=允许本组玩具同时参加其他征询",
    )
    note: str | None = Field(None, max_length=200, description="可选备注")


class ConfirmRequest(BaseModel):
    """某户对征询给出确认或拒绝；同户重复提交确认是幂等的。"""

    household_no: str = Field(..., pattern=_CODE_PATTERN)
    decision: Literal["confirm", "reject"] = Field(..., description="confirm=确认参加并交接；reject=拒绝")
    note: str | None = Field(None, max_length=200)


class RegisterResult(BaseModel):
    ok: bool = True
    household_no: str
    household_name: str
    toy_no: str
    toy_name: str
    wanted_toy_no: str
    household_count: int
    max_households: int


class ParticipantView(BaseModel):
    position: int
    household_no: str
    household_name: str
    toy_no: str
    toy_name: str
    wanted_toy_no: str
    receives_toy_no: str
    confirm_status: Literal["pending", "confirmed", "rejected"]
    confirm_note: str | None = None
    confirmed_at: str | None = None
    # 实时玩具状态，方便在查询结果里看到暂留/换走情况
    toy_status: str | None = None
    toy_held_by: str | None = None
    toy_exchanged_by: str | None = None


class ExchangeStep(BaseModel):
    step: int
    giver_household_no: str
    giver_household_name: str
    toy_no: str
    toy_name: str
    receiver_household_no: str
    receiver_household_name: str
    received_toy_no: str


class HandoverItemView(BaseModel):
    step: int
    giver_household_no: str
    giver_household_name: str
    toy_no: str
    toy_name: str
    receiver_household_no: str
    receiver_household_name: str


class HandoverView(BaseModel):
    order_no: str
    inquiry_no: str
    cycle_size: int
    created_at: str
    items: list[HandoverItemView]


class InquiryResult(BaseModel):
    """征询创建结果与凭号查询结果共用的完整视图。"""

    found: bool
    message: str
    reason: str | None = None
    trace: list[str] = []

    inquiry_no: str | None = None
    seq: int | None = None
    status: Literal["confirming", "completed", "failed"] | None = None
    initiator_household_no: str | None = None
    initiator_household_name: str | None = None
    reserve_locks: bool | None = None
    hold_mode: Literal["locked", "shared"] | None = None
    cycle_size: int | None = None
    created_at: str | None = None
    finished_at: str | None = None
    note: str | None = None

    cycle: list[ParticipantView] = []
    exchange_steps: list[ExchangeStep] = []
    confirmation_summary: dict[str, int] | None = None
    handover: HandoverView | None = None
    # 本次确认调用的幂等/回放提示
    replay: bool = False
    event: str | None = None
