"""Shift sealing records and finalised handover reports."""
from uuid import uuid4

from psycopg.types.json import Jsonb


COLUMNS = (
    "id, shed, shift_code, status, seal_note, sealed_by, sealed_at, "
    "progress_snapshot, final_report, finalized_by, finalized_at, created_at, updated_at"
)

JOINED_SUMMARY = (
    "h.id, h.shed, h.shift_code, h.status, h.seal_note, h.sealed_by, h.sealed_at, "
    "h.progress_snapshot, h.final_report, h.finalized_by, h.finalized_at, "
    "h.created_at, h.updated_at, "
    "su.username AS sealed_by_username, fu.username AS finalized_by_username"
)


def retrieve(conn, shed, shift_code, lock=False):
    # Lock only the handover row: FOR UPDATE over a query with a LEFT JOIN to
    # users would otherwise target the nullable join side and Postgres rejects it.
    suffix = " FOR UPDATE OF h" if lock else ""
    return conn.execute(
        f"""SELECT {JOINED_SUMMARY}
        FROM shift_handovers h
        LEFT JOIN users su ON su.id=h.sealed_by
        LEFT JOIN users fu ON fu.id=h.finalized_by
        WHERE h.shed=%s AND h.shift_code=%s{suffix}""",
        (shed, shift_code),
    ).fetchone()


def seal(conn, shed, shift_code, actor_id, note, snapshot):
    """Insert the sealed handover or refresh the progress snapshot on re-seal."""
    return conn.execute(
        f"""INSERT INTO shift_handovers
            (id, shed, shift_code, status, seal_note, sealed_by, sealed_at, progress_snapshot)
        VALUES (%s,%s,%s,'sealed',%s,%s,now(),%s)
        ON CONFLICT (shed, shift_code) DO UPDATE SET
            status='sealed',
            seal_note=EXCLUDED.seal_note,
            sealed_by=EXCLUDED.sealed_by,
            sealed_at=now(),
            progress_snapshot=EXCLUDED.progress_snapshot,
            updated_at=now()
        RETURNING {COLUMNS}""",
        (uuid4(), shed, shift_code, note, actor_id, Jsonb(snapshot)),
    ).fetchone()


def save_final(conn, shed, shift_code, actor_id, final_report):
    return conn.execute(
        f"""UPDATE shift_handovers SET
            status='finalized', final_report=%s, finalized_by=%s, finalized_at=now(),
            updated_at=now()
        WHERE shed=%s AND shift_code=%s
        RETURNING {COLUMNS}""",
        (Jsonb(final_report), actor_id, shed, shift_code),
    ).fetchone()


def overview(conn):
    return conn.execute(
        """WITH sheds AS (
                SELECT shed FROM fan_orders
                UNION
                SELECT shed FROM shift_handovers
            )
            SELECT s.shed AS shed,
                   (SELECT count(*) FROM fan_orders f WHERE f.shed=s.shed) AS order_count,
                   (SELECT count(*) FROM fan_orders f WHERE f.shed=s.shed AND f.status='dispatched') AS open_order_count,
                   (SELECT max(f.dispatched_at) FROM fan_orders f WHERE f.shed=s.shed) AS last_dispatched_at,
                   (SELECT count(*) FROM shift_handovers h WHERE h.shed=s.shed) AS sealed_shifts,
                   (SELECT count(*) FROM shift_handovers h WHERE h.shed=s.shed AND h.status='finalized') AS finalized_shifts
            FROM sheds s ORDER BY s.shed"""
    ).fetchall()
