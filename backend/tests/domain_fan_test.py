"""Pure-rule tests for fan dispatch receipts, fan masking and handover reports.

These exercise the exact domain functions the service layer calls, without a
PostgreSQL/Redis dependency, and pin the seven operational rules from the
handover brief.
"""
from types import SimpleNamespace

import numpy as np
import pytest

from src.domain import fan
from src.domain.algorithm import evaluate, normalize_intervals
from src.domain.fixture import sample_rows
from src.domain.contract import Parameters


WINDOW = SimpleNamespace(window_slots=9)


def _fan_artifact_rows(n=72, fan_lo=18, fan_hi=34, weight_step_slot=50, seed=20261202):
    """Fan plateau disturbs T/R on slots fan_lo..fan_hi; a real weight step at 50."""
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(1, n + 1):
        fan_on = fan_lo <= i <= fan_hi
        temp = 16.0 + (3.2 if fan_on else 0.0) + rng.normal(0, 0.25)
        rh = 50.0 + (16.0 if fan_on else 0.0) + rng.normal(0, 0.75)
        weight = (30.0 if i < weight_step_slot else 48.0) + rng.normal(0, 0.85)
        rows.append({
            "id": f"d-{i:03d}", "slot": i,
            "shed_air_c": round(float(temp), 3),
            "shed_rh_pct": round(float(rh), 3),
            "cart_inbound_kg": round(float(weight), 3),
        })
    return rows


# ---- rule 4: fan-period T/R excluded; weight still used -------------------

def test_unmasked_detection_sees_fan_artifacts_and_weight_step():
    rows = _fan_artifact_rows()
    result = evaluate(rows, WINDOW)
    slots = [r["slot"] for r in result["records"] if r["review"]]
    assert slots == [16, 35, 50]
    assert result["metrics"]["candidate_boundary_count"] == 3


def test_masking_fan_intervals_removes_tr_artifacts_keeps_weight():
    rows = _fan_artifact_rows()
    plain = evaluate(rows, WINDOW)
    masked = evaluate(rows, WINDOW, exclusion_intervals=[{"start_slot": 18, "stop_slot": 34}])

    masked_slots = [r["slot"] for r in masked["records"] if r["review"]]
    assert masked_slots == [50]  # the two fan-edge T/R candidates vanish

    mask_diag = masked["diagnostics"]["fan_masking"]
    assert mask_diag["masked_channels"] == ["shed_air_c", "shed_rh_pct"]
    assert mask_diag["excluded_intervals"] == [{"start_slot": 18, "stop_slot": 34}]
    assert mask_diag["masked_slot_count"] == 17
    assert mask_diag["weight_channel_retained"] is True

    plain_weight = next(r for r in plain["records"] if r["slot"] == 50)
    masked_weight = next(r for r in masked["records"] if r["slot"] == 50)
    # The weight channel never sees the exclusion, so its score is unchanged.
    assert masked_weight["change_score"] == plain_weight["change_score"] == 8.318956


def test_seed_fixture_output_is_stable_without_intervals():
    result = evaluate(sample_rows(), Parameters(window_slots=9))
    assert result["metrics"] == {
        "holdout_confirmed_share": 1.0,
        "candidate_boundary_count": 3,
        "confirmed_boundary_count": 3,
    }
    assert [r["slot"] for r in result["records"] if r["review"]] == [46, 89, 136]
    assert "fan_masking" not in result["diagnostics"]


# ---- intervals -------------------------------------------------------------

def test_normalize_intervals_merges_overlapping_and_touching():
    merged = normalize_intervals([
        {"start_slot": 40, "stop_slot": 52},
        (50, 60),
        {"start": 61, "stop": 70},
        (1, 2),
    ])
    assert merged == [
        {"start_slot": 1, "stop_slot": 2},
        {"start_slot": 40, "stop_slot": 70},
    ]


def test_normalize_intervals_rejects_invalid_ranges():
    with pytest.raises(ValueError):
        normalize_intervals([{"start_slot": 60, "stop_slot": 40}])
    with pytest.raises(ValueError):
        normalize_intervals([(0, 5)])


# ---- rule 3: receipts ------------------------------------------------------

def test_validate_executed_receipt_requires_both_slots_and_order():
    with pytest.raises(fan.FanRuleError) as exc:
        fan.validate_receipt("executed", start_slot=10)
    assert exc.value.code == "invalid_receipt"
    with pytest.raises(fan.FanRuleError):
        fan.validate_receipt("executed", 30, 20)
    receipt = fan.validate_receipt("executed", "18", "34", note=" 已开风机 ")
    assert receipt == {"outcome": "executed", "start_slot": 18, "stop_slot": 34, "note": "已开风机"}


def test_validate_not_executed_accepts_synonyms_and_drops_slots():
    assert fan.validate_receipt("未执行") == {"outcome": "not_executed"}
    assert fan.validate_receipt(False) == {"outcome": "not_executed"}
    assert fan.validate_receipt("done", 1, 2)["outcome"] == "executed"
    with pytest.raises(fan.FanRuleError):
        fan.validate_receipt("maybe")


# ---- rule 2/6: progress and dedup state ------------------------------------

def test_order_progress_and_completeness():
    orders = [
        {"status": fan.DISPATCHED, "code": "O1"},
        {"status": fan.EXECUTED, "start_slot": 1, "stop_slot": 2, "code": "O2"},
        {"status": fan.NOT_EXECUTED, "code": "O3"},
    ]
    progress = fan.order_progress(orders)
    assert progress["total_orders"] == 3
    assert progress["pending_orders"] == 1
    assert progress["receipted_orders"] == 2
    assert progress["executed_orders"] == 1
    assert progress["not_executed_orders"] == 1
    assert progress["all_receipted"] is False
    assert fan.order_progress([])["all_receipted"] is False


def test_dispatch_allowed_rules():
    with pytest.raises(fan.FanRuleError) as exc:
        fan.assert_dispatch__allowed(shift_sealed=True, open_order=None)
    assert exc.value.code == "shift_sealed"
    open_order = {"shed": "X14", "code": "FAN-X-1"}
    with pytest.raises(fan.FanRuleError) as exc:
        fan.assert_dispatch__allowed(False, open_order)
    assert exc.value.code == "open_order_exists"
    assert fan.assert_dispatch__allowed(False, None) is None


def test_intervals_from_orders_only_uses_executed():
    orders = [
        {"status": fan.EXECUTED, "start_slot": 18, "stop_slot": 34},
        {"status": fan.NOT_EXECUTED},
        {"status": fan.DISPATCHED},
        {"status": fan.EXECUTED, "start_slot": 40, "stop_slot": 52},
    ]
    assert fan.intervals_from_orders(orders) == [
        {"start_slot": 18, "stop_slot": 34},
        {"start_slot": 40, "stop_slot": 52},
    ]


# ---- rule 1: trigger selection and reason ---------------------------------

def _run_report(slots):
    records = [{"id": f"r-{s}", "slot": s, "review": True, "change_score": score,
                "confirmed": True, "dominant_reading": "shed_rh_pct",
                "confirmation_strength": 5.0} for s, score in slots]
    return {"artifact": {"records": records}}


def test_select_trigger_explicit_slot_and_strongest_default():
    report = _run_report([(16, 13.6), (35, 14.2), (50, 8.3)])
    slot, source, detail = fan.select_trigger(report, 16)
    assert (slot, source) == (16, "confirmed") and detail["dominant_reading"] == "shed_rh_pct"
    slot, source, _ = fan.select_trigger(report, None)
    assert slot == 35 and source == "confirmed"  # highest change score
    slot, source, _ = fan.select_trigger(report, 999)
    assert (slot, source) == (999, "manual")
    assert fan.select_trigger(None, None) == (None, "manual", {})


def test_build_reason_includes_slot_and_keeps_explicit_text():
    reason = fan.build_reason("X14", 44, "candidate",
                             {"dominant_reading": "shed_air_c", "change_score": 4.2},
                             None, "run-uuid")
    assert "X14" in reason and "44" in reason and "shed_air_c" in reason and "run-uuid" in reason
    explicit = fan.build_reason("X14", 44, "candidate", {}, "人工缘由原样保留", None)
    assert explicit == "人工缘由原样保留"


# ---- rule 7: final report preserves rationale and actuals -----------------

def _orders_for_ledger():
    return [{
        "id": "11111111-1111-1111-1111-111111111111", "code": "FAN-X-1", "shed": "X14",
        "shift_code": "day", "trigger_source": "candidate", "candidate_slot": 16,
        "reason": "当初派单缘由：槽位16疑似温湿度突变，先开风机。",
        "status": fan.EXECUTED, "dispatched_at": "2026-12-02T08:30:00+00:00",
        "receipted_at": "2026-12-02T09:00:00+00:00",
        "receipt": {"outcome": "executed", "start_slot": 18, "stop_slot": 34},
        "start_slot": 18, "stop_slot": 34, "receipt_note": None,
        "created_at": "2026-12-02T08:30:00+00:00",
    }]


def test_final_report_keeps_dispatch_ledger_even_when_artifact_disappears():
    rows = _fan_artifact_rows()
    orders = _orders_for_ledger()
    recompute = fan.recompute_with_receipts(rows, Parameters(window_slots=9), orders)
    original_run = {"id": "22222222-2222-2222-2222-222222222222",
                    "dataset_id": "33333333-3333-3333-3333-333333333333",
                    "report": _run_report([(16, 13.6), (35, 14.2), (50, 8.3)])}
    dataset = {"id": "33333333-3333-3333-3333-333333333333", "checksum": "a" * 64}
    report = fan.build_final_report(
        shed="X14", shift_code="day", orders=orders, dataset=dataset,
        primary_run=original_run, recompute=recompute, original_runs=[original_run],
    )
    assert report["original_candidate_slots"] == [16, 35, 50]
    assert report["recomputed_candidate_slots"] == [50]
    assert report["original_change_points_survived"] is True  # the weight point survives
    ledger = report["dispatch_records"]
    assert len(ledger) == 1
    assert ledger[0]["reason"] == "当初派单缘由：槽位16疑似温湿度突变，先开风机。"
    assert ledger[0]["candidate_slot"] == 16
    assert ledger[0]["receipt"] == {"outcome": "executed", "start_slot": 18, "stop_slot": 34}
    assert report["fan_masking"]["masked_channels"] == ["shed_air_c", "shed_rh_pct"]


def test_final_report_ledger_only_for_unlinked_manual_order():
    orders = _orders_for_ledger()
    report = fan.build_final_report(
        shed="X14", shift_code="default", orders=orders, dataset=None,
        primary_run=None, recompute=None, original_runs=[],
    )
    assert report["metrics"] is None
    assert report["fan_masking"]["recompute_applied"] is False
    assert report["records"] == []
    assert report["dispatch_records"][0]["reason"]  # rationale still retained
    assert report["dispatch_records"][0]["receipt"]["outcome"] == "executed"


def test_handover_report_sections_and_pending_list():
    orders = _orders_for_ledger()
    report = fan.build_handover_report("X14", "day", None, orders)
    assert report["sealed"] is False and report["finalized"] is False
    assert report["progress"]["pending_orders"] == 0
    assert report["executed_orders"] == orders
    assert "已回执 1 张" in report["disposal_progress_text"]
