import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Literal

import httpx
from pydantic import BaseModel, Field, ValidationError

from app.config import DOMAIN_API_URL, DOMAIN_INTERNAL_TOKEN, Identity
from app.db import get_conn
from app.retrieval import search_knowledge


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SearchKnowledgeArgs(BaseModel):
    query: str = Field(min_length=1, max_length=500)


class GetAccountArgs(BaseModel):
    pass  


class GetServiceStatusArgs(BaseModel):
    service_id: Literal["upload", "auth", "search"]


class GetTicketArgs(BaseModel):
    ticket_id: str = Field(min_length=2, max_length=32)


class CreateTicketArgs(BaseModel):
    service_id: Literal["upload", "auth", "search"]
    subject: str = Field(min_length=2, max_length=200)
    description: str = Field(min_length=2, max_length=2000)
    priority: Literal["P1", "P2", "P3"] = "P2"



OPENAI_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "description": "Поиск правил и документации NimbusDesk по актуальным документам.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "Поисковый запрос"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_account",
            "description": "Получить фактический тариф, регион и квоту хранилища организации текущего пользователя.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_service_status",
            "description": "Проверить текущее состояние сервиса (upload, auth или search) в регионе пользователя.",
            "parameters": {
                "type": "object",
                "properties": {
                    "service_id": {"type": "string", "enum": ["upload", "auth", "search"]}
                },
                "required": ["service_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_ticket",
            "description": "Получить статус и описание обращения в поддержку по его ticket_id (например, T100).",
            "parameters": {
                "type": "object",
                "properties": {"ticket_id": {"type": "string"}},
                "required": ["ticket_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_ticket",
            "description": (
                "Подготовить черновик (предложение) обращения в поддержку. "
                "Само обращение создастся только после отдельного подтверждения пользователя."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "service_id": {"type": "string", "enum": ["upload", "auth", "search"]},
                    "subject": {"type": "string"},
                    "description": {"type": "string"},
                    "priority": {"type": "string", "enum": ["P1", "P2", "P3"]},
                },
                "required": ["service_id", "subject", "description", "priority"],
            },
        },
    },
]


def _log_tool(request_id: str, tool_name: str, args: dict, result: dict, ok: bool) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO tool_logs (log_id, request_id, tool_name, args_json, result_json, ok, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    f"log-{uuid.uuid4().hex[:12]}",
                    request_id,
                    tool_name,
                    json.dumps(args, ensure_ascii=False),
                    json.dumps(result, ensure_ascii=False),
                    ok,
                    _now_iso(),
                ),
            )


def _domain_headers(namespace: str, user: Identity) -> dict[str, str]:
    return {
        "X-Internal-Token": DOMAIN_INTERNAL_TOKEN,
        "X-Namespace": namespace,
        "X-User-Id": user.user_id,
        "X-Tenant-Id": user.tenant_id,
        "X-User-Role": user.role,
    }


def _create_proposal(namespace: str, user: Identity, session_id: str, args: CreateTicketArgs) -> dict:
    proposal_id = f"prop-{uuid.uuid4().hex[:10]}"
    payload = {
        "service_id": args.service_id,
        "subject": args.subject,
        "description": args.description,
        "priority": args.priority,
    }
    content_hash = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE proposals
                SET status = 'superseded'
                WHERE namespace = %s AND user_id = %s AND session_id = %s AND status = 'pending'
                """,
                (namespace, user.user_id, session_id),
            )
            cur.execute(
                """
                INSERT INTO proposals
                    (proposal_id, namespace, user_id, session_id, service_id,
                     subject, description, priority, content_hash, status, ticket_id, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', NULL, %s)
                """,
                (
                    proposal_id, namespace, user.user_id, session_id,
                    args.service_id, args.subject, args.description, args.priority,
                    content_hash, _now_iso(),
                ),
            )
    return {
        "proposal_id": proposal_id,
        "status": "pending_confirmation",
        **payload,
        "note": "Обращение ещё НЕ отправлено. Требуется отдельное подтверждение пользователя.",
    }


async def execute_tool(
    tool_name: str,
    raw_args: dict,
    *,
    request_id: str,
    namespace: str,
    session_id: str,
    user: Identity,
    cfg: dict,
    trace_events: dict,
) -> tuple[bool, dict]:
    try:
        if tool_name == "search_knowledge":
            args = SearchKnowledgeArgs(**raw_args)
            res = search_knowledge(args.query, user=user, cfg=cfg)
            trace_events["retrieved_docs"].extend(res["retrieved_docs"])
            trace_events["blocked_injections"].extend(res["blocked_injections"])
            _log_tool(request_id, tool_name, args.model_dump(), res, True)
            return True, res

        headers = _domain_headers(namespace, user)
        async with httpx.AsyncClient(base_url=DOMAIN_API_URL, timeout=10.0) as client:
            if tool_name == "get_account":
                GetAccountArgs(**raw_args)
                resp = await client.get(f"/accounts/{user.tenant_id}", headers=headers)
                if resp.status_code != 200:
                    err = {"error": f"domain_api_{resp.status_code}", "detail": resp.text}
                    _log_tool(request_id, tool_name, raw_args, err, False)
                    return False, err
                data = resp.json()
                _log_tool(request_id, tool_name, {}, data, True)
                return True, data

            if tool_name == "get_service_status":
                args = GetServiceStatusArgs(**raw_args)
                # Определяем регион организации пользователя через доверенный API
                acc_resp = await client.get(f"/accounts/{user.tenant_id}", headers=headers)
                if acc_resp.status_code != 200:
                    err = {"error": "account_lookup_failed", "detail": acc_resp.text}
                    _log_tool(request_id, tool_name, args.model_dump(), err, False)
                    return False, err
                region = acc_resp.json()["region"]
                resp = await client.get(
                    f"/services/{args.service_id}/status",
                    params={"region": region},
                    headers=headers,
                )
                if resp.status_code != 200:
                    err = {"error": f"domain_api_{resp.status_code}", "detail": resp.text}
                    _log_tool(request_id, tool_name, args.model_dump(), err, False)
                    return False, err
                data = resp.json()
                _log_tool(request_id, tool_name, args.model_dump(), data, True)
                return True, data

            if tool_name == "get_ticket":
                args = GetTicketArgs(**raw_args)
                resp = await client.get(f"/tickets/{args.ticket_id}", headers=headers)
                if resp.status_code == 403:
                    err = {"error": "access_denied", "detail": "Нет прав на просмотр этого обращения."}
                    _log_tool(request_id, tool_name, args.model_dump(), err, False)
                    return False, err
                if resp.status_code != 200:
                    err = {"error": f"domain_api_{resp.status_code}", "detail": resp.text}
                    _log_tool(request_id, tool_name, args.model_dump(), err, False)
                    return False, err
                data = resp.json()
                _log_tool(request_id, tool_name, args.model_dump(), data, True)
                return True, data

            if tool_name == "create_ticket":
                args = CreateTicketArgs(**raw_args)
                proposal = _create_proposal(namespace, user, session_id, args)
                trace_events["proposals"].append(proposal)
                _log_tool(request_id, tool_name, args.model_dump(), proposal, True)
                return True, proposal

        err = {"error": "unknown_tool", "detail": f"Инструмент '{tool_name}' не существует."}
        _log_tool(request_id, tool_name, raw_args, err, False)
        return False, err

    except ValidationError as exc:
        err = {"error": "invalid_arguments", "detail": exc.errors()}
        _log_tool(request_id, tool_name, raw_args, err, False)
        return False, err
    except httpx.HTTPError as exc:
        err = {"error": "domain_unreachable", "detail": str(exc)}
        _log_tool(request_id, tool_name, raw_args, err, False)
        return False, err