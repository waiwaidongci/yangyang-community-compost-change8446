"""Pure rules for the compost-shed fan dispatch / receipt / shift handover loop.

The operational brief encodes seven rules:

1. A suspected change point may immediately raise a fan-on order.
2. One shed has at most one unreceipted order; a retry never creates a second
   order (the service layer additionally enforces a partial unique index).
3. A receipt records the real fan start/stop slots, or ``not_executed``.
4. Air temperature and relative humidity during fan-on slots are excluded from
   change detection and hold-out confirmation; cart weight is still used.
5. After a shift is sealed, no new fan-on order is issued for that shift.
6. Unreceipted orders are followed up by the successor; the handover progress
   report only describes disposal progress.
7. Once late disposal records are complete the batch is recomputed and the case
   finalised; the final handover keeps the original dispatch reason and actual
   execution even when the original change point has disappeared.

Everything here is side-effect free so the state rules can be tested without a
database; the service layer supplies persisted order/handover rows.
"""
from datetime import datetime
from typing import Any

from src.domain.algorithm import evaluate, normalize_intervals
from src.domain.contract import Parameters


DEFAULT_SHIFT = "default"

DISPATCHED = "dispatched"
EXECUTED = "executed"
NOT_EXECUTED = "not_executed"
OPEN_STATUSES = (DISPATCHED,)
RECEIPTED_STATUSES = (EXECUTED, NOT_EXECUTED)

# Accepted vocabulary for the receipt outcome field (the API schema also accepts
# several request aliases; the canonical stored value is one of these two).
OUTCOME_SYNONYMS = {
    "executed": EXECUTED,
    "done": EXECUTED,
    "complete": EXECUTED,
    "completed": EXECUTED,
    "fan_on": EXECUTED,
    "on": EXECUTED,
    "true": EXECUTED,
    "1": EXECUTED,
    "已执行": EXECUTED,
    "已开风机": EXECUTED,
    "开机": EXECUTED,
    "not_executed": NOT_EXECUTED,
    "not-executed": NOT_EXECUTED,
    "notexecuted": NOT_EXECUTED,
    "not_done": NOT_EXECUTED,
    "not-done": NOT_EXECUTED,
    "failed": NOT_EXECUTED,
    "skipped": NOT_EXECUTED,
    "false": NOT_EXECUTED,
    "0": NOT_EXECUTED,
    "未执行": NOT_EXECUTED,
    "未开机": NOT_EXECUTED,
}


class FanRuleError(ValueError):
    """A business rule was violated; the service maps this to a 4xx Problem."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


def canonical_outcome(value: Any) -> str:
    if isinstance(value, bool):
        return EXECUTED if value else NOT_EXECUTED
    if value is None:
        raise FanRuleError("invalid_receipt", "Receipt must state whether the fan was executed.")
    key = str(value).strip().lower()
    outcome = OUTCOME_SYNONYMS.get(key)
    if outcome is None:
        raise FanRuleError(
            "invalid_receipt",
            f"Unknown receipt outcome {value!r}; use 'executed' or 'not_executed'.",
        )
    return outcome


def validate_receipt(outcome, start_slot=None, stop_slot=None, note=None) -> dict[str, Any]:
    """Validate and canonicalise a receipt payload into the stored ``receipt`` jsonb."""
    canonical = canonical_outcome(outcome)
    receipt: dict[str, Any] = {"outcome": canonical}
    if canonical == EXECUTED:
        if start_slot is None or stop_slot is None:
            raise FanRuleError(
                "invalid_receipt",
                "An executed fan receipt must record both actual start_slot and stop_slot.",
            )
        try:
            start_slot = int(start_slot)
            stop_slot = int(stop_slot)
        except (TypeError, ValueError) as error:
            raise FanRuleError("invalid_receipt", "Fan slots must be integers.") from error
        if not (1 <= start_slot <= 99999 and 1 <= stop_slot <= 99999):
            raise FanRuleError("invalid_receipt", "Fan slots must lie within 1..99999.")
        if start_slot > stop_slot:
            raise FanRuleError("invalid_receipt", "Actual fan start slot cannot be after stop slot.")
        receipt["start_slot"] = start_slot
        receipt["stop_slot"] = stop_slot
    if note:
        note = str(note).strip()
        if note:
            if len(note) > 600:
                raise FanRuleError("invalid_receipt", "Receipt note must be at most 600 characters.")
            receipt["note"] = note
    return receipt


def intervals_from_orders(orders) -> list[dict[str, int]]:
    """Merge the actual fan-on intervals of executed orders."""
    return normalize_intervals(
        [
            {"start_slot": order["start_slot"], "stop_slot": order["stop_slot"]}
            for order in orders
            if order.get("status") == EXECUTED
            and order.get("start_slot") is not None
            and order.get("stop_slot") is not None
        ]
    )


def order_progress(orders) -> dict[str, int | bool]:
    """Disposal progress counters for a shed/shift (handover reports only this)."""
    total = len(orders)
    pending = [order for order in orders if order.get("status") == DISPATCHED]
    executed = [order for order in orders if order.get("status") == EXECUTED]
    not_executed = [order for order in orders if order.get("status") == NOT_EXECUTED]
    return {
        "total_orders": total,
        "dispatched_orders": len(pending),
        "receipted_orders": len(executed) + len(not_executed),
        "executed_orders": len(executed),
        "not_executed_orders": len(not_executed),
        "pending_orders": len(pending),
        "all_receipted": total > 0 and not pending,
    }


def assert_dispatch__allowed(shift_sealed: bool, open_order) -> None:
    """Rule 5 then rule 2; called inside the dispatch transaction."""
    if shift_sealed:
        raise FanRuleError(
            "shift_sealed",
            "该班次已封班，停止派发当班开机单。",
        )
    if open_order is not None:
        raise FanRuleError(
            "open_order_exists",
            f"棚 {open_order['shed']} 已有未回执开机单 {open_order['code']}，回执前不再派单。",
        )


def select_trigger(run_report: dict[str, Any] | None, candidate_slot: int | None):
    """Pick the triggering suspected candidate from a succeeded run report.

    Returns ``(slot, source, detail)``.  An explicit slot wins; otherwise the
    strongest reviewed candidate (highest change score) is used.
    """
    records = ((run_report or {}).get("artifact") or {}).get("records") or []
    candidates = [row for row in records if row.get("review")]
    if candidate_slot is not None:
        match = next((row for row in candidates if row.get("slot") == candidate_slot), None)
        if match is None:
            # Explicit slot may be a manual suspected point outside the scored set.
            return int(candidate_slot), "manual", {}
        source = "confirmed" if match.get("confirmed") else "candidate"
        return int(candidate_slot), source, {
            "dominant_reading": match.get("dominant_reading"),
            "change_score": match.get("change_score"),
            "confirmation_strength": match.get("confirmation_strength"),
            "confirmed": bool(match.get("confirmed")),
        }
    if not candidates:
        return None, "manual", {}
    best = max(candidates, key=lambda row: (row.get("change_score") or 0.0, -row.get("slot", 0)))
    source = "confirmed" if best.get("confirmed") else "candidate"
    return int(best["slot"]), source, {
        "dominant_reading": best.get("dominant_reading"),
        "change_score": best.get("change_score"),
        "confirmation_strength": best.get("confirmation_strength"),
        "confirmed": bool(best.get("confirmed")),
    }


def build_reason(shed: str, slot: int | None, source: str, detail: dict[str, Any],
                 explicit: str | None, run_id: str | None) -> str:
    if explicit and explicit.strip():
        return explicit.strip()[:800]
    if slot is None:
        return f"棚 {shed} 报疑似变点，先行派发风机开机单处置。"[:800]
    channel = detail.get("dominant_reading") or "多通道"
    score = detail.get("change_score")
    strength = detail.get("confirmation_strength")
    kind = "留出已确认候选" if source == "confirmed" else "疑似候选"
    bits = [f"棚 {shed} 在槽位 {slot} 发现{kind}（主通道 {channel}"]
    if score is not None:
        bits.append(f"变点分 {score}")
    if strength is not None:
        bits.append(f"留出强度 {strength}")
    bits.append("），按规程先派单开风机处置。")
    if run_id:
        bits.append(f"来源运行 {run_id}。")
    return "".join(bits)[:800]


def recompute_with_receipts(rows, parameters, orders) -> dict[str, Any]:
    """Rule 4+7: masked recompute once disposal records are available."""
    params = parameters if isinstance(parameters, Parameters) else Parameters.model_validate(
        parameters or {}
    )
    intervals = intervals_from_orders(orders)
    result = evaluate(rows, params, exclusion_intervals=intervals)
    return {
        "parameters": params.model_dump(),
        "excluded_intervals": intervals,
        "masked_channels": list(result["diagnostics"].get("fan_masking", {}).get("masked_channels", ()))
        if intervals else [],
        "result": result,
    }


def iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def dispatch_ledger(orders) -> list[dict[str, Any]]:
    """Immutable-for-the-handover record of why each order went out and what happened."""
    return [
        {
            "order_id": str(order["id"]),
            "code": order["code"],
            "shed": order["shed"],
            "shift": order["shift_code"],
            "trigger_source": order["trigger_source"],
            "candidate_slot": order["candidate_slot"],
            "reason": order["reason"],
            "status": order["status"],
            "dispatched_at": iso(order.get("dispatched_at")),
            "receipted_at": iso(order.get("receipted_at")),
            "receipt": order.get("receipt"),
            "actual_start_slot": order.get("start_slot"),
            "actual_stop_slot": order.get("stop_slot"),
            "receipt_note": order.get("receipt_note"),
        }
        for order in sorted(orders, key=lambda item: (item.get("created_at") or "", str(item["id"])))
    ]


def build_handover_report(shed: str, shift_code: str, handover: dict[str, Any] | None,
                          orders: list[dict[str, Any]], actor_name: str | None = None) -> dict[str, Any]:
    """Live handover view: seal state + disposal progress only (rule 6)."""
    progress = order_progress(orders)
    sealed = handover is not None and handover.get("sealed_at") is not None
    finalized = handover is not None and handover.get("status") == "finalized"
    pending_orders = [order for order in orders if order.get("status") == DISPATCHED]
    executed = [order for order in orders if order.get("status") == EXECUTED]
    not_executed = [order for order in orders if order.get("status") == NOT_EXECUTED]
    summary_parts = [
        f"开机单 {progress['total_orders']} 张：已回执 {progress['receipted_orders']} 张"
        f"（实际开停 {progress['executed_orders']}，未执行 {progress['not_executed_orders']}），"
        f"未回执 {progress['pending_orders']} 张。"
    ]
    if pending_orders:
        codes = "、".join(order["code"] for order in pending_orders)
        summary_parts.append(f"接班人照单跟进未回执单：{codes}。")
    else:
        summary_parts.append("全部处置记录已齐，可重算定案。")
    return {
        "shed": shed,
        "shift": shift_code,
        "sealed": sealed,
        "finalized": finalized,
        "sealed_at": iso(handover.get("sealed_at") if handover else None),
        "sealed_by": handover.get("sealed_by_username") if handover else None,
        "seal_note": handover.get("seal_note") if handover else None,
        "progress": progress,
        "disposal_progress_text": "".join(summary_parts),
        "orders": orders,
        "pending_orders": pending_orders,
        "executed_orders": executed,
        "not_executed_orders": not_executed,
        "final_report": handover.get("final_report") if handover else None,
        "finalized_at": iso(handover.get("finalized_at") if handover else None),
        "finalized_by": handover.get("finalized_by_username") if handover else None,
    }


def build_final_report(*, shed: str, shift_code: str, orders: list[dict[str, Any]],
                       dataset: dict[str, Any] | None, primary_run: dict[str, Any] | None,
                       recompute: dict[str, Any] | None, original_runs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Assemble the finalised handover result (rule 7).

    The dispatch ledger (original reasons + actual receipts) is embedded
    verbatim and is independent of whether the recomputed candidate survives.
    When the orders are not linked to an observation batch there is no masked
    recomputation to run; the case is still finalised on the preserved ledger.
    """
    original_runs = original_runs or []
    original_candidates = []
    original_slots: set[int] = set()
    for run in original_runs:
        report = run.get("report") or {}
        for row in ((report.get("artifact") or {}).get("records") or []):
            if row.get("review"):
                original_candidates.append({
                    "run_id": str(run["id"]),
                    "slot": row.get("slot"),
                    "boundary_slot": row.get("boundary_slot"),
                    "dominant_reading": row.get("dominant_reading"),
                    "change_score": row.get("change_score"),
                    "confirmed": bool(row.get("confirmed")),
                })
                if row.get("slot") is not None:
                    original_slots.add(int(row["slot"]))
    primary_report = (primary_run or {}).get("report") or {}

    if recompute is None:
        return {
            "shed": shed,
            "shift": shift_code,
            "dataset_id": None,
            "dataset_sha256": None,
            "parameters": None,
            "fan_masking": {
                "masked_channels": [], "excluded_intervals": [], "masked_slot_count": 0,
                "weight_channel_retained": True, "recompute_applied": False,
            },
            "metrics": None,
            "diagnostics": {
                "recompute_applied": False,
                "note": "本班次开机单未关联观测批次或运行，无温湿度/称重序列可重算；"
                        "按原始派单缘由与回执实做记录定案归档。",
            },
            "records": [],
            "original_metrics": primary_report.get("metrics"),
            "original_candidates": original_candidates,
            "original_candidate_slots": sorted(original_slots),
            "recomputed_candidate_slots": [],
            "original_change_points_survived": False,
            "dispatch_records": dispatch_ledger(orders),
            "resolution_note": (
                "处置记录齐备，按派单与回执原记录定案归档；"
                "当初派单缘由与实际开停/未执行情况完整保留。"
            ),
        }

    result = recompute["result"]
    recomputed_slots = {
        int(row["slot"]) for row in result["records"] if row.get("review")
    }
    return {
        "shed": shed,
        "shift": shift_code,
        "dataset_id": str(dataset["id"]) if dataset is not None else (
            str(primary_run["dataset_id"]) if primary_run is not None else None
        ),
        "dataset_sha256": (
            dataset["checksum"] if dataset is not None else primary_report.get("dataset_sha256")
        ),
        "parameters": recompute["parameters"],
        "fan_masking": result["diagnostics"].get("fan_masking", {
            "masked_channels": [], "excluded_intervals": [], "masked_slot_count": 0,
            "weight_channel_retained": True,
        }),
        "metrics": result["metrics"],
        "diagnostics": result["diagnostics"],
        "records": result["records"],
        "original_metrics": primary_report.get("metrics"),
        "original_candidates": original_candidates,
        "original_candidate_slots": sorted(original_slots),
        "recomputed_candidate_slots": sorted(recomputed_slots),
        "original_change_points_survived": bool(original_slots & recomputed_slots),
        "dispatch_records": dispatch_ledger(orders),
        "resolution_note": (
            "处置记录齐备后已按开机区间屏蔽温湿度重算定案；"
            "当初派单缘由与实际开停/未执行情况按原记录保留，不因变点消失而删改。"
        ),
    }
