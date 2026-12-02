"""OpenAPI wiring and request-alias smoke tests; no database connection needed."""
from src.app import app
from src.schemas.fan import FanOrderCreate, FanReceiptInput


EXPECTED_PATHS = {
    "/api/fan-orders",
    "/api/fan-orders/{order_id}",
    "/api/fan-orders/{order_id}/receipt",
    "/api/compost-sheds",
    "/api/compost-sheds/{shed}/shift/seal",
    "/api/compost-sheds/{shed}/handover",
    "/api/compost-sheds/{shed}/handover/finalize",
    "/api/shift-handovers",
    "/api/shift-handovers/finalize",
    "/api/shifts/seal",
    "/api/runs/{run_id}/fan-recompute",
    # alternative resource spellings
    "/api/fan-order",
    "/api/fan-dispatches",
    "/api/dispatch-orders",
}


def test_fan_routes_are_registered():
    paths = set(app.openapi()["paths"])
    assert EXPECTED_PATHS <= paths


def test_legacy_routes_remain_registered():
    paths = set(app.openapi()["paths"])
    assert {
        "/api/workflow",
        "/api/runs",
        "/api/runs/{run_id}",
        "/api/compost-station-shift-log",
        "/api/compost-station-shift-log/{dataset_id}",
        "/api/runs/{run_id}/review",
        "/api/runs/{run_id}/release",
        "/api/runs/{run_id}/release/shift-log-windows",
    } <= paths


def test_dispatch_schema_accepts_domain_aliases():
    data = FanOrderCreate.model_validate({
        "shed_id": "X14",
        "shift_code": "day",
        "boundary_slot": 44,
        "dispatch_reason": "疑似变点，先开风机",
    })
    assert data.shed == "X14"
    assert data.shift == "day"
    assert data.candidate_slot == 44
    assert data.reason == "疑似变点，先开风机"


def test_receipt_schema_accepts_status_and_slot_aliases():
    receipt = FanReceiptInput.model_validate({
        "status": "executed",
        "fan_start_slot": 18,
        "fan_stop_slot": 34,
    }).canonical()
    assert receipt == {"outcome": "executed", "start_slot": 18, "stop_slot": 34}

    not_done = FanReceiptInput.model_validate({"result": "not_executed"}).canonical()
    assert not_done == {"outcome": "not_executed"}


def test_workflow_metadata_advertises_fan_rules():
    # The route handler itself needs no DB; the static payload is built by the
    # function, so import and call it directly.
    from src.app import workflow

    payload = workflow()
    fan = payload["fan_dispatch"]
    assert fan["dispatch_route"] == "/api/fan-orders"
    assert fan["receipt_route"] == "/api/fan-orders/{order_id}/receipt"
    assert len(fan["rules"]) == 7
