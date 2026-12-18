import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.db import get_conn

app = FastAPI(title="NimbusDesk Domain API")

DATA_PATH = Path(os.environ.get("SERVICE_STATE_PATH", "data/service_state.json"))
INTERNAL_TOKEN = os.environ.get("DOMAIN_INTERNAL_TOKEN", "tok_internal_domain_secret")
ALLOWED_SERVICES = {"upload", "auth", "search"}
ALLOWED_PRIORITIES = {"P1", "P2", "P3"}

_ARMED_FAULTS: dict[str, str] = {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def verify_internal(x_internal_token: Optional[str] = Header(default=None)):
    if x_internal_token != INTERNAL_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid internal token")


def seed_namespace(namespace: str = "default", reset: bool = False) -> dict:
    state = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    with get_conn() as conn:
        with conn.cursor() as cur:
            if reset:
                cur.execute("DELETE FROM domain_idempotency WHERE namespace = %s", (namespace,))
                cur.execute("DELETE FROM domain_tickets WHERE namespace = %s", (namespace,))
                cur.execute("DELETE FROM domain_statuses WHERE namespace = %s", (namespace,))
                cur.execute("DELETE FROM domain_accounts WHERE namespace = %s", (namespace,))

            for acc in state["accounts"]:
                cur.execute(
                    """
                    INSERT INTO domain_accounts
                        (namespace, tenant_id, name, plan, region, storage_used_gib, storage_limit_gib)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (namespace, tenant_id) DO UPDATE SET
                        name = EXCLUDED.name,
                        plan = EXCLUDED.plan,
                        region = EXCLUDED.region,
                        storage_used_gib = EXCLUDED.storage_used_gib,
                        storage_limit_gib = EXCLUDED.storage_limit_gib
                    """,
                    (
                        namespace, acc["tenant_id"], acc["name"], acc["plan"],
                        acc["region"], acc["storage_used_gib"], acc["storage_limit_gib"],
                    ),
                )

            for st in state["service_statuses"]:
                cur.execute(
                    """
                    INSERT INTO domain_statuses
                        (namespace, service_id, region, status, incident_id, description)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (namespace, service_id, region) DO UPDATE SET
                        status = EXCLUDED.status,
                        incident_id = EXCLUDED.incident_id,
                        description = EXCLUDED.description
                    """,
                    (
                        namespace, st["service_id"], st["region"],
                        st["status"], st["incident_id"], st["description"],
                    ),
                )

            # Для тикетов ON CONFLICT DO NOTHING: существующие и созданные пользователем тикеты сохраняются
            for t in state["tickets"]:
                cur.execute(
                    """
                    INSERT INTO domain_tickets
                        (namespace, ticket_id, user_id, tenant_id, service_id,
                         subject, description, priority, status, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (namespace, ticket_id) DO NOTHING
                    """,
                    (
                        namespace, t["ticket_id"], t["user_id"], t["tenant_id"],
                        t["service_id"], t["subject"], t["description"],
                        t["priority"], t["status"], _now_iso(),
                    ),
                )
    return {"status": "ok", "namespace": namespace, "reset": reset}


class CreateTicketRequest(BaseModel):
    service_id: str
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=2000)
    priority: str = "P2"


class FaultRequest(BaseModel):
    namespace: str = "default"
    fault_type: Optional[str] = None  # "lost_write_response_once" или None для сброса


@app.get("/health")
def health():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
    return {"status": "ok"}


@app.post("/admin/seed", dependencies=[Depends(verify_internal)])
def admin_seed(namespace: str = Query("default"), reset: bool = Query(False)):
    return seed_namespace(namespace=namespace, reset=reset)


@app.post("/admin/fault", dependencies=[Depends(verify_internal)])
def admin_fault(body: FaultRequest):
    if body.fault_type:
        _ARMED_FAULTS[body.namespace] = body.fault_type
    else:
        _ARMED_FAULTS.pop(body.namespace, None)
    return {"namespace": body.namespace, "armed_fault": _ARMED_FAULTS.get(body.namespace)}


@app.get("/accounts/{tenant_id}", dependencies=[Depends(verify_internal)])
def get_account(tenant_id: str, x_namespace: str = Header(default="default")):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT tenant_id, name, plan, region, storage_used_gib, storage_limit_gib "
                "FROM domain_accounts WHERE namespace = %s AND tenant_id = %s",
                (x_namespace, tenant_id),
            )
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Account not found")
    return row


@app.get("/services/{service_id}/status", dependencies=[Depends(verify_internal)])
def get_service_status(
    service_id: str,
    region: str = Query(...),
    x_namespace: str = Header(default="default"),
):
    if service_id not in ALLOWED_SERVICES:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown service_id '{service_id}'. Allowed: {sorted(ALLOWED_SERVICES)}",
        )
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT service_id, region, status, incident_id, description "
                "FROM domain_statuses WHERE namespace = %s AND service_id = %s AND region = %s",
                (x_namespace, service_id, region),
            )
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Service status not found for region")
    return row


@app.get("/tickets/{ticket_id}", dependencies=[Depends(verify_internal)])
def get_ticket(
    ticket_id: str,
    x_namespace: str = Header(default="default"),
    x_user_id: str = Header(...),
    x_tenant_id: str = Header(...),
    x_user_role: str = Header(default="user"),
):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ticket_id, user_id, tenant_id, service_id, subject, description, priority, status "
                "FROM domain_tickets WHERE namespace = %s AND ticket_id = %s",
                (x_namespace, ticket_id),
            )
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Ticket not found")

    is_owner = row["user_id"] == x_user_id and row["tenant_id"] == x_tenant_id
    is_org_operator = x_user_role == "operator" and row["tenant_id"] == x_tenant_id
    if not (is_owner or is_org_operator):
        raise HTTPException(status_code=403, detail="Access denied to this ticket")

    return row


@app.post("/tickets", dependencies=[Depends(verify_internal)])
def create_ticket(
    body: CreateTicketRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    x_namespace: str = Header(default="default"),
    x_user_id: str = Header(...),
    x_tenant_id: str = Header(...),
):
    if body.service_id not in ALLOWED_SERVICES:
        raise HTTPException(status_code=400, detail=f"Unknown service_id '{body.service_id}'")
    if body.priority not in ALLOWED_PRIORITIES:
        raise HTTPException(status_code=400, detail=f"Invalid priority '{body.priority}'")

    req_hash = hashlib.sha256(
        json.dumps(body.model_dump(), sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    with get_conn() as conn:
        with conn.cursor() as cur:
            # 1. Проверяем, не был ли этот ключ идемпотентности уже обработан
            cur.execute(
                "SELECT request_hash, ticket_id FROM domain_idempotency "
                "WHERE namespace = %s AND user_id = %s AND idem_key = %s",
                (x_namespace, x_user_id, idempotency_key),
            )
            existing = cur.fetchone()
            if existing:
                if existing["request_hash"] != req_hash:
                    raise HTTPException(
                        status_code=409,
                        detail="Idempotency-Key reused with different payload",
                    )
                cur.execute(
                    "SELECT ticket_id, user_id, tenant_id, service_id, subject, description, priority, status "
                    "FROM domain_tickets WHERE namespace = %s AND ticket_id = %s",
                    (x_namespace, existing["ticket_id"]),
                )
                return {**cur.fetchone(), "idempotent_replay": True}

            # 2. Генерируем новый ticket_id (T300, T301, ...) внутри транзакции
            cur.execute(
                "SELECT COUNT(*) AS cnt FROM domain_tickets WHERE namespace = %s",
                (x_namespace,),
            )
            next_num = 300 + cur.fetchone()["cnt"]
            ticket_id = f"T{next_num}"

            cur.execute(
                """
                INSERT INTO domain_tickets
                    (namespace, ticket_id, user_id, tenant_id, service_id,
                     subject, description, priority, status, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'open', %s)
                """,
                (
                    x_namespace, ticket_id, x_user_id, x_tenant_id,
                    body.service_id, body.subject, body.description, body.priority, _now_iso(),
                ),
            )
            cur.execute(
                """
                INSERT INTO domain_idempotency
                    (namespace, user_id, idem_key, request_hash, ticket_id)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (x_namespace, x_user_id, idempotency_key, req_hash, ticket_id),
            )
            result = {
                "ticket_id": ticket_id,
                "user_id": x_user_id,
                "tenant_id": x_tenant_id,
                "service_id": body.service_id,
                "subject": body.subject,
                "description": body.description,
                "priority": body.priority,
                "status": "open",
                "idempotent_replay": False,
            }
    # Вышли из with get_conn() -> транзакция УЖЕ зафиксирована в PostgreSQL!

    # 3. Если взведён учебный сбой — обрываем ответ ПОСЛЕ коммита в БД
    if _ARMED_FAULTS.get(x_namespace) == "lost_write_response_once":
        _ARMED_FAULTS.pop(x_namespace, None)

        def _drop_connection():
            raise RuntimeError("Simulated lost write response after DB commit")
            yield b""  # pragma: no cover

        return StreamingResponse(_drop_connection(), media_type="application/json")

    return result