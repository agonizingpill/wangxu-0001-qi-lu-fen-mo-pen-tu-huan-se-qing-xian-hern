"""Reuse orders that split sealed recovered powder across shop-floor requests."""
from fastapi import APIRouter, Depends, Query

from core.access import allow
from core.db import transaction
from domain.reuse_book import (
    ReuseOrderPlan,
    ReuseStatus,
    cancel_order,
    find_order,
    issue_order,
    open_order,
    order_lines,
)

router = APIRouter(prefix="/reuse-orders", tags=["旧粉返用"])


@router.get("")
def list_orders(
    status: ReuseStatus | None = None,
    limit: int = Query(30, ge=1, le=100),
    _actor=Depends(allow()),
):
    with transaction() as conn:
        if status:
            items = conn.execute(
                "SELECT * FROM reuse_orders WHERE status=%s ORDER BY opened_at DESC,code LIMIT %s",
                (status.value, limit),
            ).fetchall()
        else:
            items = conn.execute(
                "SELECT * FROM reuse_orders ORDER BY opened_at DESC,code LIMIT %s", (limit,),
            ).fetchall()
        return {"orders": items}


@router.get("/{code}")
def detail(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return {"order": find_order(conn, code), "lines": order_lines(conn, code)}


@router.post("", status_code=201)
def create(body: ReuseOrderPlan, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return open_order(conn, body, actor["username"])


@router.post("/{code}/issue")
def issue(code: str, _actor=Depends(allow("operator", "admin"))):
    return issue_order(code)


@router.post("/{code}/cancel")
def cancel(code: str, _actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return cancel_order(conn, code)
