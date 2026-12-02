"""Orchestration for fan dispatch, receipts, shift sealing and final recompute."""
import logging
from datetime import datetime, timezone
from uuid import uuid4

from psycopg.errors import UniqueViolation

from src.database import pool
from src.domain import fan
from src.enums import RunState
from src.errors import Problem
from src.models import audit, datasets, fan_orders, runs, shift_handovers
from src.schemas.fan import FanOrderCreate, FanReceiptInput, ShiftFinalizeInput, ShiftSealInput

logger = logging.getLogger(__name__)


def _shift_code(shift: str | None) -> str:
    return (shift.strip() if isinstance(shift, str) and shift.strip() else fan.DEFAULT_SHIFT)


def _order_code(shed: str) -> str:
    slug = "".join(ch for ch in shed if ch.isalnum() or ch in "._-")[:16].strip("._-") or "SHED"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    return f"FAN-{slug}-{stamp}-{uuid4().hex[:6].upper()}"


def _json_safe(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if hasattr(value, "hex") and type(value).__name__ == "UUID":
        return str(value)
    return value


def _progress_snapshot(orders) -> dict:
    progress = fan.order_progress(orders)
    return _json_safe({
        "progress": progress,
        "disposal_progress_text": fan.build_handover_report(
            "?", fan.DEFAULT_SHIFT, None, orders
        )["disposal_progress_text"],
        "pending_codes": [order["code"] for order in orders if order["status"] == fan.DISPATCHED],
    })


def _load_final_inputs(conn, shed, shift_code, orders):
    """Resolve the batch/run context and run the masked recompute."""
    run_rows = []
    seen_runs = set()
    for order in orders:
        run_id = order.get("run_id")
        if run_id is None or str(run_id) in seen_runs:
            continue
        run = runs.retrieve(conn, run_id)
        if run is not None:
            seen_runs.add(str(run_id))
            run_rows.append(run)

    primary_order = next(
        (order for order in reversed(orders) if order.get("dataset_id") is not None),
        orders[-1] if orders else None,
    )
    dataset = None
    if primary_order is not None and primary_order.get("dataset_id") is not None:
        dataset = datasets.retrieve(conn, primary_order["dataset_id"])
    if dataset is None and run_rows:
        dataset = datasets.retrieve(conn, run_rows[0]["dataset_id"])

    primary_run = run_rows[0] if run_rows else None
    if dataset is None:
        # Manual orders without a linked batch: no sequence to recompute, but
        # the handover is still finalised on the preserved dispatch ledger.
        return fan.build_final_report(
            shed=shed,
            shift_code=shift_code,
            orders=orders,
            dataset=None,
            primary_run=primary_run,
            recompute=None,
            original_runs=run_rows,
        )

    parameters = primary_run["parameters"] if primary_run is not None else {"window_slots": 9}
    recompute = fan.recompute_with_receipts(dataset["rows"], parameters, orders)
    final_report = fan.build_final_report(
        shed=shed,
        shift_code=shift_code,
        orders=orders,
        dataset=dataset,
        primary_run=primary_run,
        recompute=recompute,
        original_runs=run_rows,
    )
    return final_report


def _finalize_locked(conn, shed, shift_code, actor_id):
    """Gate on complete receipts, recompute with fan masking and persist the result."""
    orders = fan_orders.list_for_shift(conn, shed, shift_code, lock=True)
    progress = fan.order_progress(orders)
    if not orders:
        raise Problem(409, "no_fan_orders", "该棚该班次没有开机单，无需重算定案。")
    if not progress["all_receipted"]:
        pending = [order["code"] for order in orders if order["status"] == fan.DISPATCHED]
        raise Problem(
            409, "records_incomplete",
            f"还有 {progress['pending_orders']} 张开机单未回执（{'、'.join(pending)}）；"
            "晚到的处置记录齐了再重算定案。",
        )
    handover = shift_handovers.retrieve(conn, shed, shift_code, lock=True)
    if handover is None:
        shift_handovers.seal(conn, shed, shift_code, actor_id, None, _progress_snapshot(orders))
    final_report = _load_final_inputs(conn, shed, shift_code, orders)
    shift_handovers.save_final(conn, shed, shift_code, actor_id, _json_safe(final_report))
    audit.record(
        conn, actor_id, "shift.finalized", f"{shed}:{shift_code}",
        {
            "orders": len(orders),
            "candidate_slots_before": final_report["original_candidate_slots"],
            "candidate_slots_after": final_report["recomputed_candidate_slots"],
            "original_change_points_survived": final_report["original_change_points_survived"],
        },
    )
    handover_row = shift_handovers.retrieve(conn, shed, shift_code)
    return fan.build_handover_report(shed, shift_code, handover_row, orders)


def dispatch(data: FanOrderCreate, actor_id, request_key: str | None):
    shed = data.shed.strip()
    shift_code = _shift_code(data.shift)
    with pool.connection() as conn:
        if request_key:
            replay = fan_orders.by_request_key(conn, actor_id, request_key)
            if replay is not None:
                return replay, False

        handover = shift_handovers.retrieve(conn, shed, shift_code)
        if handover is not None and handover["sealed_at"] is not None:
            raise Problem(409, "shift_sealed", "该班次已封班，停止派发当班开机单。")

        open_order = fan_orders.open_for_shed(conn, shed, lock=True)
        if open_order is not None:
            # 同棚有单未回执就不再派；重试/重复请求均回到原单，不重复出单。
            audit.record(
                conn, actor_id, "fan_order.dispatch_suppressed", open_order["id"],
                {"shed": shed, "code": open_order["code"], "reason": "open_order_unreceipted"},
            )
            return open_order, False

        run = None
        if data.run_id is not None:
            run = runs.retrieve(conn, data.run_id)
            if run is None:
                raise Problem(404, "run_missing", "触发派单的运行不存在。")
            if run["state"] != RunState.SUCCEEDED:
                raise Problem(409, "run_not_complete", "只有成功完成的变点计算才能作为派单缘由。")

        dataset_id = data.dataset_id
        if dataset_id is None and run is not None:
            dataset_id = run["dataset_id"]
        dataset = None
        if dataset_id is not None:
            dataset = datasets.retrieve(conn, dataset_id)
            if dataset is None:
                raise Problem(404, "dataset_missing", "派单关联的观测批次不存在。")

        candidate_slot = data.candidate_slot
        detail: dict = {}
        source = data.trigger_source
        if run is not None:
            slot, auto_source, trigger_detail = fan.select_trigger(run["report"], candidate_slot)
            detail = trigger_detail
            if candidate_slot is None:
                candidate_slot = slot
                source = auto_source if auto_source in ("candidate", "confirmed") else data.trigger_source
            elif auto_source in ("candidate", "confirmed"):
                source = auto_source
        elif candidate_slot is not None:
            source = data.trigger_source

        if dataset is not None and candidate_slot is not None:
            slots = [row["slot"] for row in dataset["rows"]]
            if not (min(slots) <= candidate_slot <= max(slots)):
                raise Problem(422, "slot_out_of_range", "疑似变点槽位超出该批次观测槽号范围。")

        reason = fan.build_reason(
            shed, candidate_slot, source, detail, data.reason,
            str(run["id"]) if run is not None else None,
        )
        code = _order_code(shed)
        try:
            # Savepoint turns the partial-unique-index race into a re-check so a
            # concurrent retry still returns the single existing open order.
            with conn.transaction():
                order = fan_orders.insert(
                    conn,
                    code=code, shed=shed, shift_code=shift_code,
                    dataset_id=dataset["id"] if dataset is not None else dataset_id,
                    run_id=run["id"] if run is not None else data.run_id,
                    candidate_slot=candidate_slot, trigger_source=source, reason=reason,
                    request_key=request_key, actor_id=actor_id,
                )
        except UniqueViolation:
            existing = fan_orders.open_for_shed(conn, shed)
            if existing is None and request_key:
                existing = fan_orders.by_request_key(conn, actor_id, request_key)
            if existing is not None:
                return existing, False
            raise

        audit.record(
            conn, actor_id, "fan_order.dispatched", order["id"],
            {
                "code": code, "shed": shed, "shift": shift_code,
                "candidate_slot": candidate_slot, "trigger_source": source,
                "run_id": str(run["id"]) if run is not None else None,
            },
        )
        return order, True


def record_receipt(order_id, data: FanReceiptInput, actor_id):
    try:
        receipt = data.canonical()
    except fan.FanRuleError as error:
        raise Problem(422, error.code, error.detail) from None

    with pool.connection() as conn:
        order = fan_orders.retrieve(conn, order_id, lock=True)
        if order is None:
            raise Problem(404, "fan_order_missing", "风机开机单不存在。")
        if order["status"] != fan.DISPATCHED:
            # Identical retry is idempotent; a different late record is a conflict.
            if order.get("receipt") == receipt:
                return order
            raise Problem(409, "receipt_finalized", "该开机单已有回执，不能写入相互矛盾的回执。")

        if order.get("dataset_id") is not None and receipt["outcome"] == fan.EXECUTED:
            dataset = datasets.retrieve(conn, order["dataset_id"])
            if dataset is not None:
                slots = [row["slot"] for row in dataset["rows"]]
                lo, hi = min(slots), max(slots)
                if not (lo <= receipt["start_slot"] <= hi and lo <= receipt["stop_slot"] <= hi):
                    raise Problem(422, "slot_out_of_range", "回执的实际开停槽位超出该批次观测槽号范围。")

        updated = fan_orders.mark_receipt(
            conn, order_id, receipt,
            outcome=receipt["outcome"],
            start_slot=receipt.get("start_slot"),
            stop_slot=receipt.get("stop_slot"),
            note=receipt.get("note"),
            actor_id=actor_id,
        )
        audit.record(
            conn, actor_id, "fan_order.receipted", order_id,
            {
                "code": order["code"], "outcome": receipt["outcome"],
                "start_slot": receipt.get("start_slot"),
                "stop_slot": receipt.get("stop_slot"),
            },
        )
        receipt_row = fan_orders.retrieve(conn, order_id) or updated
        shed, shift_code = order["shed"], order["shift_code"]

    # The receipt is committed and acknowledged.  If this completed the last
    # outstanding record of a sealed shift, recompute and finalise in a fresh
    # transaction so a finalization problem can never roll back the receipt.
    try:
        with pool.connection() as conn:
            orders = fan_orders.list_for_shift(conn, shed, shift_code)
            progress = fan.order_progress(orders)
            handover = shift_handovers.retrieve(conn, shed, shift_code)
        if progress["all_receipted"] and handover is not None and handover["status"] == "sealed":
            finalize_shift(shed, ShiftFinalizeInput(shed=shed, shift=shift_code), actor_id)
    except Problem as error:
        logger.warning("Auto-finalize after receipt for %s/%s failed: %s", shed, shift_code, error.code)
    except Exception:
        logger.exception("Auto-finalize after receipt for %s/%s failed", shed, shift_code)
    return receipt_row


def list_orders(shed, status, shift, limit, offset):
    with pool.connection() as conn:
        return fan_orders.latest(conn, shed=shed, status=status, shift=shift, limit=limit, offset=offset)


def get_order(order_id):
    with pool.connection() as conn:
        order = fan_orders.retrieve(conn, order_id)
    if order is None:
        raise Problem(404, "fan_order_missing", "风机开机单不存在。")
    return order


def sheds_overview():
    with pool.connection() as conn:
        return shift_handovers.overview(conn)


def seal_shift(shed: str, data: ShiftSealInput | None, actor_id):
    shift_code = _shift_code(data.shift if data is not None else None)
    note = data.note if data is not None else None
    with pool.connection() as conn:
        orders = fan_orders.list_for_shift(conn, shed, shift_code, lock=True)
        existing = shift_handovers.retrieve(conn, shed, shift_code, lock=True)
        if existing is not None and existing["status"] == "finalized":
            # A retried seal after finalization must not downgrade the final
            # report (the status CHECK would reject it); return the settled result.
            audit.record(
                conn, actor_id, "shift.seal_replayed", f"{shed}:{shift_code}",
                {"status": "finalized"},
            )
            return fan.build_handover_report(shed, shift_code, existing, orders)
        snapshot = _progress_snapshot(orders)
        shift_handovers.seal(conn, shed, shift_code, actor_id, note, snapshot)
        row = shift_handovers.retrieve(conn, shed, shift_code)
        progress = fan.order_progress(orders)
        audit.record(
            conn, actor_id, "shift.sealed", f"{shed}:{shift_code}",
            {"pending": progress["pending_orders"], "total": progress["total_orders"]},
        )
        # 封班时若回执已经齐了，直接重算定案；否则只出处置进度交班报告。
        if orders and progress["all_receipted"]:
            return _finalize_locked(conn, shed, shift_code, actor_id)
        return fan.build_handover_report(shed, shift_code, row, orders)


def handover_report(shed: str, shift: str | None):
    shift_code = _shift_code(shift)
    with pool.connection() as conn:
        orders = fan_orders.list_for_shift(conn, shed, shift_code)
        handover = shift_handovers.retrieve(conn, shed, shift_code)
    return fan.build_handover_report(shed, shift_code, handover, orders)


def finalize_shift(shed: str, data: ShiftFinalizeInput | None, actor_id):
    shift_code = _shift_code(data.shift if data is not None else None)
    with pool.connection() as conn:
        if shift_handovers.retrieve(conn, shed, shift_code) is None:
            orders = fan_orders.list_for_shift(conn, shed, shift_code, lock=True)
            shift_handovers.seal(conn, shed, shift_code, actor_id, None, _progress_snapshot(orders))
        return _finalize_locked(conn, shed, shift_code, actor_id)


def run_fan_recompute(run_id):
    """Read-only masked recomputation for an existing run's batch and receipts."""
    with pool.connection() as conn:
        run = runs.retrieve(conn, run_id)
        if run is None:
            raise Problem(404, "run_missing", "Run was not found.")
        if run["state"] != RunState.SUCCEEDED:
            raise Problem(409, "run_not_complete", "Recompute requires a successful run.")
        dataset = datasets.retrieve(conn, run["dataset_id"])
        if dataset is None:
            raise Problem(404, "dataset_missing", "Observation batch was not found.")
        orders = fan_orders.list_for_dataset(conn, dataset["id"])
        recompute = fan.recompute_with_receipts(dataset["rows"], run["parameters"], orders)
    result = recompute["result"]
    return {
        "run_id": str(run_id),
        "dataset_id": str(dataset["id"]),
        "dataset_sha256": dataset["checksum"],
        "parameters": recompute["parameters"],
        "excluded_intervals": recompute["excluded_intervals"],
        "masked_channels": recompute["masked_channels"],
        "metrics": result["metrics"],
        "diagnostics": result["diagnostics"],
        "records": result["records"],
    }
