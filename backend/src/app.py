from contextlib import asynccontextmanager
import logging

from typing import Annotated

from fastapi import Depends, FastAPI, Query

from src.cache import client
from src.config import settings
from src.database import migrate, pool
from src.domain import contract, decision
from src.enums import Role
from src.errors import configure_errors
from src.middleware import limit_body, request_context
from src.models import audit
from src.routes import auth, datasets, fan, reviews, runs
from src.security import require


@asynccontextmanager
async def lifespan(_app):
    settings.validate()
    pool.open(wait=True)
    try:
        migrate()
        if settings.seed_demo:
            from scripts.seed_demo import seed
            try:
                seed()
            except Exception:
                logging.getLogger(__name__).exception("Demo seed failed")
        yield
    finally:
        client.close()
        pool.close()


app = FastAPI(title=contract.TITLE, description=contract.WORKFLOW, version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None)
configure_errors(app)
app.middleware("http")(limit_body)
app.middleware("http")(request_context)
for router in (auth.router, datasets.router, runs.router, reviews.router, fan.router):
    app.include_router(router, prefix="/api")


@app.get("/healthz", tags=["Operations"])
def health():
    with pool.connection() as conn:
        conn.execute("SELECT 1").fetchone()
    client.ping()
    return {"status": "healthy", "project": contract.SLUG, "postgres": "ready", "redis": "ready"}


@app.get("/api/workflow", tags=["Operations"])
def workflow():
    return {
        "project": contract.SLUG, "title": contract.TITLE, "method": contract.METHOD,
        "team": contract.TEAM, "workflow": contract.WORKFLOW, "downstream": contract.DOWNSTREAM,
        "resource": f"/api/{contract.RESOURCE}", "sample_file": contract.SAMPLE_FILE,
        "observation": contract.Observation.model_json_schema(),
        "parameters": contract.Parameters.model_json_schema(),
        "handoff_rule": decision.RULE, "handoff_route": "/api/runs/{run_id}/release/shift-log-windows",
        "fan_dispatch": {
            "dispatch_route": "/api/fan-orders",
            "receipt_route": "/api/fan-orders/{order_id}/receipt",
            "sheds_route": "/api/compost-sheds",
            "seal_route": "/api/compost-sheds/{shed}/shift/seal",
            "handover_route": "/api/compost-sheds/{shed}/handover",
            "finalize_route": "/api/compost-sheds/{shed}/handover/finalize",
            "masked_recompute_route": "/api/runs/{run_id}/fan-recompute",
            "rules": [
                "suspected_change_may_dispatch_fan_first",
                "one_open_order_per_shed_no_repeat_dispatch",
                "receipt_records_actual_start_stop_slots_or_not_executed",
                "fan_period_temperature_humidity_excluded_from_detection_and_holdout_weight_retained",
                "no_new_current_shift_orders_after_seal",
                "successor_follows_unreceipted_orders_handover_reports_progress_only",
                "recompute_and_finalize_after_late_records_complete_keep_original_reason_and_actuals",
            ],
        },
    }


@app.get("/api/audit", tags=["Operations"])
def recent_audit(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    _user=Depends(require(Role.REVIEWER)),
):
    with pool.connection() as conn:
        return audit.recent(conn, limit)
