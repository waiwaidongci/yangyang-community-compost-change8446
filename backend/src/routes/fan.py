"""HTTP surface for fan dispatch, receipts and shed shift handover."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Header, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from src.cache import write_allowed
from src.enums import Role
from src.errors import Problem
from src.security import current_user, require_any
from src.schemas.fan import (
    FanOrderCreate,
    FanOrderItem,
    FanReceiptInput,
    HandoverReport,
    ShedSummary,
    ShiftFinalizeInput,
    ShiftSealInput,
)
from src.services import fan as fan_service


router = APIRouter(tags=["Fan dispatch and shift handover"])

# Operational writes are available to the two duty-side roles; readers may only
# inspect.  The prompt does not separate these duties by role, so both the
# analyst (duty operator) and reviewer (shift lead) can act.
OPERATOR = require_any(Role.ANALYST, Role.REVIEWER)


@router.post("/fan-orders", response_model=FanOrderItem, status_code=201)
def create_fan_order(
    data: FanOrderCreate,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(OPERATOR),
):
    if not write_allowed(f"fan-dispatch:{user['id']}", 60):
        raise Problem(429, "fan_order_limited", "Fan dispatch quota reached.")
    order, created = fan_service.dispatch(data, user["id"], key)
    # A suppressed duplicate / replayed retry returns the existing order with
    # 200; a genuinely new order is 201.  The body shape is identical.
    return JSONResponse(status_code=201 if created else 200, content=jsonable_encoder(order))


@router.get("/fan-orders", response_model=list[FanOrderItem])
def list_fan_orders(
    shed: str | None = None,
    status: str | None = None,
    shift: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    if status is not None and status not in {"dispatched", "executed", "not_executed"}:
        raise Problem(422, "invalid_status", "status must be one of dispatched, executed, not_executed.")
    return fan_service.list_orders(shed, status, shift, limit, offset)


@router.get("/fan-orders/{order_id}", response_model=FanOrderItem)
def get_fan_order(order_id: UUID, _user=Depends(current_user)):
    return fan_service.get_order(order_id)


@router.post("/fan-orders/{order_id}/receipt", response_model=FanOrderItem)
def submit_receipt(
    order_id: UUID,
    data: FanReceiptInput,
    user=Depends(OPERATOR),
):
    if not write_allowed(f"fan-receipt:{user['id']}", 120):
        raise Problem(429, "fan_receipt_limited", "Receipt quota reached.")
    return fan_service.record_receipt(order_id, data, user["id"])


router.add_api_route(
    "/fan-orders/{order_id}/receipts",
    submit_receipt,
    methods=["POST"],
    response_model=FanOrderItem,
)


@router.get("/compost-sheds", response_model=list[ShedSummary])
def list_sheds(_user=Depends(current_user)):
    return fan_service.sheds_overview()


@router.post("/compost-sheds/{shed}/shift/seal", response_model=HandoverReport)
def seal_shed_shift(
    shed: str,
    data: ShiftSealInput | None = Body(default=None),
    user=Depends(OPERATOR),
):
    if not write_allowed(f"shift-seal:{user['id']}", 60):
        raise Problem(429, "shift_seal_limited", "Shift sealing quota reached.")
    return fan_service.seal_shift(shed, data, user["id"])


# Common alternative spelling of the seal action.
router.add_api_route(
    "/compost-sheds/{shed}/seal-shift",
    seal_shed_shift,
    methods=["POST"],
    response_model=HandoverReport,
)


@router.get("/compost-sheds/{shed}/handover", response_model=HandoverReport)
def shed_handover(shed: str, shift: str | None = None, _user=Depends(current_user)):
    return fan_service.handover_report(shed, shift)


router.add_api_route(
    "/compost-sheds/{shed}/shift-handover",
    shed_handover,
    methods=["GET"],
    response_model=HandoverReport,
)


@router.post("/compost-sheds/{shed}/handover/finalize", response_model=HandoverReport)
def finalize_shed_handover(
    shed: str,
    data: ShiftSealInput | None = Body(default=None),
    user=Depends(OPERATOR),
):
    if not write_allowed(f"shift-finalize:{user['id']}", 60):
        raise Problem(429, "shift_finalize_limited", "Handover finalization quota reached.")
    final_input = ShiftFinalizeInput(shed=shed, shift=data.shift if data else None)
    return fan_service.finalize_shift(shed, final_input, user["id"])


router.add_api_route(
    "/compost-sheds/{shed}/finalize",
    finalize_shed_handover,
    methods=["POST"],
    response_model=HandoverReport,
)


@router.post("/shifts/seal", response_model=HandoverReport)
def seal_shift_by_body(data: ShiftSealInput, user=Depends(OPERATOR)):
    if not data.shed:
        raise Problem(422, "missing_shed", "Seal request must name the shed.")
    if not write_allowed(f"shift-seal:{user['id']}", 60):
        raise Problem(429, "shift_seal_limited", "Shift sealing quota reached.")
    return fan_service.seal_shift(data.shed, data, user["id"])


@router.get("/shift-handovers", response_model=HandoverReport)
def shift_handover_query(
    shed: Annotated[str, Query(min_length=1, max_length=64)],
    shift: str | None = None,
    _user=Depends(current_user),
):
    return fan_service.handover_report(shed, shift)


@router.post("/shift-handovers/finalize", response_model=HandoverReport)
def finalize_shift_by_body(data: ShiftFinalizeInput, user=Depends(OPERATOR)):
    if not write_allowed(f"shift-finalize:{user['id']}", 60):
        raise Problem(429, "shift_finalize_limited", "Handover finalization quota reached.")
    return fan_service.finalize_shift(data.shed, data, user["id"])


@router.post("/runs/{run_id}/fan-recompute")
def run_fan_recompute(run_id: UUID, _user=Depends(current_user)):
    """Re-run the CUSUM detection with the batch's fan-on intervals masked."""
    return fan_service.run_fan_recompute(run_id)


# ---- Resource-name aliases -------------------------------------------------
# The operational brief names the resource 开机单/派单; callers may use the
# singular or dispatch vocabulary.  These expose the same handlers under the
# alternative collection paths so retries and integrations do not depend on the
# plural spelling.
for alias_prefix in ("/fan-order", "/fan-dispatches", "/dispatch-orders"):
    router.add_api_route(
        alias_prefix, create_fan_order, methods=["POST"],
        response_model=FanOrderItem, status_code=201,
    )
    router.add_api_route(
        alias_prefix, list_fan_orders, methods=["GET"],
        response_model=list[FanOrderItem],
    )
    router.add_api_route(
        f"{alias_prefix}/{{order_id}}", get_fan_order, methods=["GET"],
        response_model=FanOrderItem,
    )
    router.add_api_route(
        f"{alias_prefix}/{{order_id}}/receipt", submit_receipt, methods=["POST"],
        response_model=FanOrderItem,
    )
    router.add_api_route(
        f"{alias_prefix}/{{order_id}}/receipts", submit_receipt, methods=["POST"],
        response_model=FanOrderItem,
    )
    router.add_api_route(
        f"{alias_prefix}/{{order_id}}/ack", submit_receipt, methods=["POST"],
        response_model=FanOrderItem,
    )
