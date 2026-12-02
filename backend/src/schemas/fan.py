"""Request/response contracts for fan dispatch, receipts and shed handover."""
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from src.enums import FanOrderStatus


class FanOrderCreate(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True, populate_by_name=True)

    shed: str = Field(
        min_length=1, max_length=64,
        validation_alias=AliasChoices("shed", "shed_id", "shed_code", "compost_shed", "棚"),
    )
    shift: str | None = Field(
        default=None, min_length=1, max_length=64,
        validation_alias=AliasChoices("shift", "shift_code", "shift_id", "班次"),
    )
    dataset_id: UUID | None = None
    run_id: UUID | None = None
    candidate_slot: int | None = Field(
        default=None, ge=1, le=99999,
        validation_alias=AliasChoices(
            "candidate_slot", "boundary_slot", "suspect_slot", "trigger_slot", "slot"
        ),
    )
    trigger_source: Literal["candidate", "confirmed", "manual"] = "candidate"
    reason: str | None = Field(
        default=None, min_length=1, max_length=800,
        validation_alias=AliasChoices("reason", "dispatch_reason", "cause", "缘由"),
    )


class FanReceiptInput(BaseModel):
    model_config = ConfigDict(extra="allow", str_strip_whitespace=True, populate_by_name=True)

    outcome: str | bool | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "outcome", "result", "status", "disposition", "state", "executed", "done"
        ),
    )
    start_slot: int | None = Field(
        default=None, ge=1, le=99999,
        validation_alias=AliasChoices(
            "start_slot", "fan_start_slot", "open_slot", "started_slot", "on_slot", "开机槽位"
        ),
    )
    stop_slot: int | None = Field(
        default=None, ge=1, le=99999,
        validation_alias=AliasChoices(
            "stop_slot", "fan_stop_slot", "close_slot", "stopped_slot", "off_slot", "停机槽位"
        ),
    )
    note: str | None = Field(
        default=None, max_length=600,
        validation_alias=AliasChoices("note", "receipt_note", "remark", "reason", "备注"),
    )

    def canonical(self) -> dict[str, Any]:
        from src.domain.fan import validate_receipt

        outcome = self.outcome
        if outcome is None:
            # Tolerate a bare boolean style such as {"executed": true} arriving
            # through extra fields (the alias already maps "executed", but keep
            # the raw extra as a fallback).
            extra = self.__pydantic_extra__ or {}
            for key in ("executed", "is_executed", "fan_on"):
                if key in extra:
                    outcome = extra[key]
                    break
        return validate_receipt(outcome, self.start_slot, self.stop_slot, self.note)


class ShiftSealInput(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True, populate_by_name=True)

    shed: str | None = Field(
        default=None, min_length=1, max_length=64,
        validation_alias=AliasChoices("shed", "shed_id", "shed_code", "compost_shed"),
    )
    shift: str | None = Field(
        default=None, min_length=1, max_length=64,
        validation_alias=AliasChoices("shift", "shift_code", "shift_id"),
    )
    note: str | None = Field(
        default=None, max_length=600,
        validation_alias=AliasChoices("note", "seal_note", "reason", "封班说明"),
    )


class ShiftFinalizeInput(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True, populate_by_name=True)

    shed: str = Field(
        min_length=1, max_length=64,
        validation_alias=AliasChoices("shed", "shed_id", "shed_code", "compost_shed"),
    )
    shift: str | None = Field(
        default=None, min_length=1, max_length=64,
        validation_alias=AliasChoices("shift", "shift_code", "shift_id"),
    )


class FanOrderItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    code: str
    shed: str
    shift_code: str
    dataset_id: UUID | None
    run_id: UUID | None
    candidate_slot: int | None
    trigger_source: str
    reason: str
    status: FanOrderStatus
    request_key: str | None
    created_by: UUID
    dispatched_at: datetime
    receipted_at: datetime | None
    receipt_by: UUID | None
    start_slot: int | None
    stop_slot: int | None
    receipt_note: str | None
    receipt: dict[str, Any] | None
    created_at: datetime


class ProgressSummary(BaseModel):
    total_orders: int
    dispatched_orders: int
    receipted_orders: int
    executed_orders: int
    not_executed_orders: int
    pending_orders: int
    all_receipted: bool


class HandoverReport(BaseModel):
    shed: str
    shift: str
    sealed: bool
    finalized: bool
    sealed_at: datetime | None
    sealed_by: str | None
    seal_note: str | None
    progress: ProgressSummary
    disposal_progress_text: str
    orders: list[FanOrderItem]
    pending_orders: list[FanOrderItem]
    executed_orders: list[FanOrderItem]
    not_executed_orders: list[FanOrderItem]
    final_report: dict[str, Any] | None
    finalized_at: datetime | None
    finalized_by: str | None


class ShedSummary(BaseModel):
    shed: str
    order_count: int
    open_order_count: int
    last_dispatched_at: datetime | None
    sealed_shifts: int
    finalized_shifts: int
