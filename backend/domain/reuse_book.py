"""Reserve sealed recovered powder for reuse orders at the lowest contamination risk."""
from enum import StrEnum

from pydantic import BaseModel, Field

from core.db import transaction
from core.errors import DomainError
from domain.grade_policy import Color, ShopCode


class ReuseStatus(StrEnum):
    RESERVED = "reserved"
    UNFILLED = "unfilled"
    ISSUED = "issued"
    CANCELLED = "cancelled"


class ReuseOrderPlan(BaseModel):
    code: ShopCode
    old_color: Color
    requested_grams: int = Field(ge=1, le=30000)
    risk_limit_grams: float = Field(ge=0)


def find_order(conn, code, *, lock=False):
    clause = " FOR UPDATE" if lock else ""
    record = conn.execute(
        "SELECT * FROM reuse_orders WHERE code=%s" + clause, (code,),
    ).fetchone()
    if record is None:
        raise DomainError(404, "Reuse order not found")
    return record


def order_lines(conn, code):
    return conn.execute(
        """
        SELECT r.changeover_code, r.round, i.quarantine_bin, r.probability,
            r.reserved_grams, r.issued_grams
        FROM reuse_reservations r
        JOIN powder_isolations i ON (i.changeover_code, i.round) = (r.changeover_code, r.round)
        WHERE r.order_code=%s ORDER BY i.quarantine_bin
        """,
        (code,),
    ).fetchall()


def lock_scored_bins(conn, old_color):
    # Lock every usable bin in a deterministic order so simultaneous orders
    # serialize here before anyone reads the reservation sums.
    return conn.execute(
        """
        SELECT i.changeover_code, i.round, i.quarantine_bin, i.recovered_grams, s.probability
        FROM powder_isolations i
        JOIN color_changeovers v ON v.code = i.changeover_code
        JOIN check_coupons c ON (c.changeover_code, c.round) = (i.changeover_code, i.round)
        JOIN contamination_screens s ON s.coupon_serial = c.serial
        WHERE v.previous_color = %s
        ORDER BY i.changeover_code, i.round
        FOR UPDATE OF i
        """,
        (old_color,),
    ).fetchall()


def held_grams(conn, old_color):
    # Read only after the bin locks are held: this statement's fresh snapshot
    # sees every reservation committed by the order that just released them.
    rows = conn.execute(
        """
        SELECT r.changeover_code, r.round, SUM(r.reserved_grams + r.issued_grams) AS held_grams
        FROM reuse_reservations r
        JOIN powder_isolations i ON (i.changeover_code, i.round) = (r.changeover_code, r.round)
        JOIN color_changeovers v ON v.code = i.changeover_code
        WHERE v.previous_color = %s
        GROUP BY r.changeover_code, r.round
        """,
        (old_color,),
    ).fetchall()
    return {(row["changeover_code"], row["round"]): row["held_grams"] for row in rows}


def allocate(bins, requested_grams):
    # Each gram costs its bin's coupon probability, so the lowest-risk mix
    # draws from the cheapest bins first.
    ranked = sorted(bins, key=lambda row: (row["probability"], row["quarantine_bin"]))
    picks, remaining = [], requested_grams
    for row in ranked:
        if remaining == 0:
            break
        take = min(row["recovered_grams"] - row["held_grams"], remaining)
        if take > 0:
            picks.append((row, take))
            remaining -= take
    return picks, remaining


def record_unfilled(conn, body, actor, reason, risk_grams):
    order = conn.execute(
        """
        INSERT INTO reuse_orders(code,old_color,requested_grams,risk_limit_grams,
            status,unfilled_reason,risk_grams,opened_by)
        VALUES (%s,%s,%s,%s,'unfilled',%s,%s,%s) RETURNING *
        """,
        (body.code, body.old_color.value, body.requested_grams, body.risk_limit_grams,
         reason, risk_grams, actor),
    ).fetchone()
    return {"order": order, "allocations": []}


def open_order(conn, body, actor):
    bins = lock_scored_bins(conn, body.old_color.value)
    held = held_grams(conn, body.old_color.value)
    for row in bins:
        row["held_grams"] = held.get((row["changeover_code"], row["round"]), 0)
    picks, remaining = allocate(bins, body.requested_grams)
    if remaining > 0:
        return record_unfilled(conn, body, actor, "short", 0.0)
    risk_grams = sum(take * row["probability"] for row, take in picks)
    if risk_grams > body.risk_limit_grams:
        return record_unfilled(conn, body, actor, "over_limit", risk_grams)
    order = conn.execute(
        """
        INSERT INTO reuse_orders(code,old_color,requested_grams,risk_limit_grams,status,risk_grams,opened_by)
        VALUES (%s,%s,%s,%s,'reserved',%s,%s) RETURNING *
        """,
        (body.code, body.old_color.value, body.requested_grams, body.risk_limit_grams,
         risk_grams, actor),
    ).fetchone()
    allocations = []
    for row, take in picks:
        conn.execute(
            """
            INSERT INTO reuse_reservations(order_code,changeover_code,round,probability,reserved_grams)
            VALUES (%s,%s,%s,%s,%s)
            """,
            (body.code, row["changeover_code"], row["round"], row["probability"], take),
        )
        allocations.append({
            "quarantine_bin": row["quarantine_bin"],
            "changeover_code": row["changeover_code"],
            "round": row["round"],
            "probability": row["probability"],
            "reserved_grams": take,
            "risk_grams": take * row["probability"],
        })
    return {"order": order, "allocations": allocations}


def issued_view(conn, code):
    return conn.execute(
        """
        SELECT i.quarantine_bin, r.changeover_code, r.round, r.issued_grams
        FROM reuse_reservations r
        JOIN powder_isolations i ON (i.changeover_code, i.round) = (r.changeover_code, r.round)
        WHERE r.order_code=%s ORDER BY i.quarantine_bin
        """,
        (code,),
    ).fetchall()


def issue_order(code):
    # Each bin is deducted in its own transaction so an interrupted issue
    # resumes from the original order without deducting issued grams again.
    with transaction() as conn:
        order = find_order(conn, code, lock=True)
        if order["status"] == ReuseStatus.ISSUED:
            return {"order": order, "issued": issued_view(conn, code)}
        if order["status"] != ReuseStatus.RESERVED:
            raise DomainError(409, "Only a reserved reuse order can be issued")
        pending = conn.execute(
            """
            SELECT changeover_code, round FROM reuse_reservations
            WHERE order_code=%s AND reserved_grams > 0 ORDER BY changeover_code, round
            """,
            (code,),
        ).fetchall()
    for line in pending:
        with transaction() as conn:
            conn.execute(
                """
                UPDATE reuse_reservations
                SET issued_grams = issued_grams + reserved_grams, reserved_grams = 0
                WHERE order_code=%s AND changeover_code=%s AND round=%s AND reserved_grams > 0
                """,
                (code, line["changeover_code"], line["round"]),
            )
    with transaction() as conn:
        order = conn.execute(
            """
            UPDATE reuse_orders SET status='issued', closed_at=now()
            WHERE code=%s AND status='reserved'
                AND NOT EXISTS (
                    SELECT 1 FROM reuse_reservations WHERE order_code=%s AND reserved_grams > 0
                )
            RETURNING *
            """,
            (code, code),
        ).fetchone()
        if order is None:
            # A concurrent issue or cancel won the row; report the outcome.
            order = find_order(conn, code)
            if order["status"] == ReuseStatus.CANCELLED:
                raise DomainError(409, "Reuse order was cancelled while issuing")
            if order["status"] != ReuseStatus.ISSUED:
                raise DomainError(409, "Reuse order changed while issuing; retry to resume it")
        return {"order": order, "issued": issued_view(conn, code)}


def cancel_order(conn, code):
    order = find_order(conn, code, lock=True)
    if order["status"] not in (ReuseStatus.RESERVED, ReuseStatus.UNFILLED):
        raise DomainError(409, "Only a reserved or unfilled reuse order can be cancelled")
    lines = conn.execute(
        """
        SELECT r.changeover_code, r.round, i.quarantine_bin, r.reserved_grams, r.issued_grams
        FROM reuse_reservations r
        JOIN powder_isolations i ON (i.changeover_code, i.round) = (r.changeover_code, r.round)
        WHERE r.order_code=%s ORDER BY i.quarantine_bin FOR UPDATE OF r
        """,
        (code,),
    ).fetchall()
    # Only un-issued grams come back; dispensed powder stays deducted.
    refunded = [
        {
            "quarantine_bin": line["quarantine_bin"],
            "changeover_code": line["changeover_code"],
            "round": line["round"],
            "refunded_grams": line["reserved_grams"],
            "kept_issued_grams": line["issued_grams"],
        }
        for line in lines
    ]
    conn.execute(
        "UPDATE reuse_reservations SET reserved_grams=0 WHERE order_code=%s AND reserved_grams > 0",
        (code,),
    )
    order = conn.execute(
        "UPDATE reuse_orders SET status='cancelled', closed_at=now() WHERE code=%s RETURNING *",
        (code,),
    ).fetchone()
    return {
        "order": order,
        "refunded_grams": sum(line["refunded_grams"] for line in refunded),
        "refunds": refunded,
    }
