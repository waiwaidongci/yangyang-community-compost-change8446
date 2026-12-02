"""Fan-on work orders and their receipts."""
from uuid import uuid4

from psycopg.types.json import Jsonb


SUMMARY = (
    "id, code, shed, shift_code, dataset_id, run_id, candidate_slot, "
    "trigger_source, reason, status, request_key, created_by, dispatched_at, "
    "receipted_at, receipt_by, start_slot, stop_slot, receipt_note, receipt, created_at"
)


def insert(conn, *, code, shed, shift_code, dataset_id, run_id, candidate_slot,
           trigger_source, reason, request_key, actor_id):
    return conn.execute(
        f"""INSERT INTO fan_orders
        (id, code, shed, shift_code, dataset_id, run_id, candidate_slot,
         trigger_source, reason, status, request_key, created_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'dispatched',%s,%s)
        RETURNING {SUMMARY}""",
        (
            uuid4(), code, shed, shift_code, dataset_id, run_id, candidate_slot,
            trigger_source, reason, request_key, actor_id,
        ),
    ).fetchone()


def retrieve(conn, order_id, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"SELECT {SUMMARY} FROM fan_orders WHERE id=%s{suffix}", (order_id,)
    ).fetchone()


def by_request_key(conn, actor_id, request_key):
    if not request_key:
        return None
    return conn.execute(
        f"SELECT {SUMMARY} FROM fan_orders WHERE created_by=%s AND request_key=%s",
        (actor_id, request_key),
    ).fetchone()


def open_for_shed(conn, shed, lock=False):
    """The single unreceipted order for a shed (the partial unique index backs this)."""
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"SELECT {SUMMARY} FROM fan_orders WHERE shed=%s AND status='dispatched' "
        f"ORDER BY dispatched_at, id LIMIT 1{suffix}",
        (shed,),
    ).fetchone()


def list_for_shift(conn, shed, shift_code, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"SELECT {SUMMARY} FROM fan_orders WHERE shed=%s AND shift_code=%s "
        f"ORDER BY created_at, id{suffix}",
        (shed, shift_code),
    ).fetchall()


def list_for_dataset(conn, dataset_id):
    return conn.execute(
        f"SELECT {SUMMARY} FROM fan_orders WHERE dataset_id=%s ORDER BY created_at, id",
        (dataset_id,),
    ).fetchall()


def latest(conn, shed=None, status=None, shift=None, limit=30, offset=0):
    clauses = []
    args: list = []
    if shed:
        clauses.append("shed=%s")
        args.append(shed)
    if status:
        clauses.append("status=%s")
        args.append(status)
    if shift:
        clauses.append("shift_code=%s")
        args.append(shift)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return conn.execute(
        f"SELECT {SUMMARY} FROM fan_orders{where} ORDER BY created_at DESC, id DESC "
        "LIMIT %s OFFSET %s",
        (*args, limit, offset),
    ).fetchall()


def mark_receipt(conn, order_id, receipt, *, outcome, start_slot, stop_slot, note, actor_id):
    return conn.execute(
        f"""UPDATE fan_orders SET
            status=%s, receipt=%s, receipted_at=now(), receipt_by=%s,
            start_slot=%s, stop_slot=%s, receipt_note=%s
            WHERE id=%s AND status='dispatched' RETURNING {SUMMARY}""",
        (outcome, Jsonb(receipt), actor_id, start_slot, stop_slot, note, order_id),
    ).fetchone()
