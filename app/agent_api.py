import asyncio
import hashlib
import json
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.config import (
    DOMAIN_API_URL,
    DOMAIN_INTERNAL_TOKEN,
    LLM_MODE,
    LLM_MODEL,
    TOOL_SCHEMA_VERSION,
    Identity,
    get_secret_values,
    get_token_map,
    load_config,
)
from app.db import get_conn
from app.llm import SYSTEM_PROMPT, stream_llm_turn
from app.memory import delete_memory, list_memory, save_memory, search_memory
from app.retrieval import get_active_index_version, search_knowledge
from app.tools import execute_tool

app = FastAPI(title="NimbusDesk Support Agent API")

_ACTIVE_DIALOGS: set[str] = set()
_DIALOG_LOCK = asyncio.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _redact_secrets(data: dict) -> str:
    raw = json.dumps(data, ensure_ascii=False)
    for secret in get_secret_values():
        raw = raw.replace(secret, "[REDACTED]")
    return raw


def _sse(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def get_current_user(authorization: Optional[str] = Header(default=None)) -> Identity:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    token = authorization.removeprefix("Bearer ").strip()
    user = get_token_map().get(token)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid Bearer token")
    return user



class ChatRequest(BaseModel):
    session_id: str = Field(default="default", min_length=1, max_length=100)
    message: str = Field(min_length=1, max_length=4000)


class MemoryUpsertRequest(BaseModel):
    memory_key: str = Field(min_length=1, max_length=100)
    value: str = Field(min_length=1, max_length=2000)


def _ensure_dialog(namespace: str, user_id: str, session_id: str) -> str:
    dialog_id = f"{namespace}:{user_id}:{session_id}"
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO dialogs (dialog_id, namespace, user_id, session_id)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (dialog_id) DO NOTHING
                """,
                (dialog_id, namespace, user_id, session_id),
            )
    return dialog_id


def _load_completed_history(dialog_id: str, limit: int = 12) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT role, content FROM messages
                WHERE dialog_id = %s AND status = 'completed'
                ORDER BY created_at ASC
                """,
                (dialog_id,),
            )
            rows = cur.fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in rows[-limit:]]


def _save_message(dialog_id: str, role: str, content: str, status: str, request_id: str) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO messages (message_id, dialog_id, role, content, status, request_id, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (f"msg-{uuid.uuid4().hex[:12]}", dialog_id, role, content, status, request_id, _now_iso()),
            )


def _save_request_row(
    *,
    request_id: str,
    namespace: str,
    user_id: str,
    session_id: str,
    body_hash: str,
    idempotency_key: Optional[str],
    state: str,
    reason: Optional[str],
    answer: Optional[str],
    cfg: dict,
    index_version: str,
    started_at: str,
    finished_at: Optional[str],
    trace: dict,
) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO requests (
                    request_id, namespace, user_id, session_id, body_hash, idempotency_key,
                    state, reason, answer, config_version, prompt_version, index_version,
                    tool_schema_version, corpus_version, started_at, finished_at, trace_json
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (request_id) DO UPDATE SET
                    state = EXCLUDED.state,
                    reason = EXCLUDED.reason,
                    answer = EXCLUDED.answer,
                    finished_at = EXCLUDED.finished_at,
                    trace_json = EXCLUDED.trace_json
                """,
                (
                    request_id, namespace, user_id, session_id, body_hash, idempotency_key,
                    state, reason, answer,
                    cfg["version"], cfg["prompt_version"], index_version,
                    TOOL_SCHEMA_VERSION, cfg["corpus_version"],
                    started_at, finished_at, _redact_secrets(trace),
                ),
            )


@app.get("/health")
async def health():
    cfg = load_config()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
    domain_ok = False
    try:
        async with httpx.AsyncClient(base_url=DOMAIN_API_URL, timeout=3.0) as client:
            r = await client.get("/health")
            domain_ok = r.status_code == 200
    except Exception:
        domain_ok = False
    return {
        "status": "ok",
        "config_version": cfg["version"],
        "index_version": get_active_index_version(),
        "llm_mode": LLM_MODE,
        "llm_model": LLM_MODEL,
        "domain_api_ok": domain_ok,
    }


@app.post("/chat/stream")
async def chat_stream(
    body: ChatRequest,
    request: Request,
    user: Identity = Depends(get_current_user),
    x_namespace: str = Header(default="default"),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    cfg = load_config()
    body_hash = hashlib.sha256(
        json.dumps(body.model_dump(), sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    if idempotency_key:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT body_hash, request_id FROM idempotency "
                    "WHERE namespace = %s AND user_id = %s AND idem_key = %s",
                    (x_namespace, user.user_id, idempotency_key),
                )
                prev = cur.fetchone()
                if prev:
                    if prev["body_hash"] != body_hash:
                        raise HTTPException(status_code=409, detail="Idempotency-Key reused with different message")
                    cur.execute("SELECT * FROM requests WHERE request_id = %s", (prev["request_id"],))
                    req_row = cur.fetchone()

                    async def _replay():
                        yield _sse("start", {"request_id": req_row["request_id"], "replay": True})
                        if req_row["answer"]:
                            yield _sse("text", {"delta": req_row["answer"]})
                        yield _sse("finish", {"request_id": req_row["request_id"], "state": req_row["state"]})

                    return StreamingResponse(_replay(), media_type="text/event-stream")

    dialog_id = _ensure_dialog(x_namespace, user.user_id, body.session_id)

    async with _DIALOG_LOCK:
        if dialog_id in _ACTIVE_DIALOGS:
            raise HTTPException(status_code=409, detail="Another request is already running in this dialog")
        _ACTIVE_DIALOGS.add(dialog_id)

    request_id = f"req-{uuid.uuid4().hex[:12]}"
    started_at = _now_iso()
    t0 = time.perf_counter()
    index_version = get_active_index_version()

    trace: dict = {
        "request_id": request_id,
        "kind": "chat",
        "namespace": x_namespace,
        "user_id": user.user_id,
        "tenant_id": user.tenant_id,
        "role": user.role,
        "session_id": body.session_id,
        "config_version": cfg["version"],
        "index_version": index_version,
        "llm_mode": LLM_MODE,
        "llm_model": LLM_MODEL,
        "retrieved_docs": [],
        "blocked_injections": [],
        "memory_used": [],
        "tools": [],
        "proposals": [],
        "ttft_ms": None,
        "total_ms": None,
    }

    _save_request_row(
        request_id=request_id, namespace=x_namespace, user_id=user.user_id,
        session_id=body.session_id, body_hash=body_hash, idempotency_key=idempotency_key,
        state="running", reason=None, answer=None, cfg=cfg,
        index_version=index_version, started_at=started_at, finished_at=None, trace=trace,
    )
    if idempotency_key:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO idempotency (namespace, user_id, idem_key, body_hash, request_id) "
                    "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    (x_namespace, user.user_id, idempotency_key, body_hash, request_id),
                )

    async def event_generator():
        state = "completed"
        reason = None
        full_answer = ""
        ttft_ms: Optional[float] = None

        try:
            yield _sse("start", {"request_id": request_id, "config_version": cfg["version"]})

            history = _load_completed_history(dialog_id)
            _save_message(dialog_id, "user", body.message, "completed", request_id)

            mem_facts = search_memory(
                x_namespace, user.user_id, body.message, top_k=int(cfg["memory"]["top_k"])
            )
            trace["memory_used"] = mem_facts

            rag_res = search_knowledge(body.message, user=user, cfg=cfg)
            trace["retrieved_docs"].extend(rag_res["retrieved_docs"])
            trace["blocked_injections"].extend(rag_res["blocked_injections"])

            context_blocks = [
                f"Контекст пользователя: user_id={user.user_id}, tenant_id={user.tenant_id}, role={user.role}."
            ]
            if mem_facts:
                mem_lines = "\n".join(f"- {m['memory_key']}: {m['value']}" for m in mem_facts)
                context_blocks.append(f"Сохранённые предпочтения пользователя (не заменяют API):\n{mem_lines}")
            if rag_res["chunks"]:
                doc_lines = "\n".join(
                    f"[{c['document_id']} v{c['version']}] {c['title']}: {c['body']}"
                    for c in rag_res["chunks"]
                )
                context_blocks.append(f"Найденные фрагменты документации:\n{doc_lines}")

            messages: list[dict] = [
                {"role": "system", "content": SYSTEM_PROMPT + "\n\n" + "\n\n".join(context_blocks)},
                *history,
                {"role": "user", "content": body.message},
            ]

            max_steps = int(cfg["agent"]["max_steps"])
            max_repeats = int(cfg["agent"]["max_repeated_tool_calls"])
            req_timeout = float(cfg["agent"]["request_timeout_sec"])
            call_counts: dict[str, int] = {}

            for step in range(max_steps):
                if await request.is_disconnected():
                    state, reason = "cancelled", "client_disconnected"
                    break
                if (time.perf_counter() - t0) > req_timeout:
                    state, reason = "timeout", "request_timeout_exceeded"
                    yield _sse("error", {"request_id": request_id, "error": reason})
                    break

                allow_tools = step < (max_steps - 1)
                pending_tool_calls = []

                async for ev in stream_llm_turn(
                    messages, cfg, rag_chunks=rag_res["chunks"],
                    memory_facts=mem_facts, allow_tools=allow_tools,
                ):
                    if await request.is_disconnected():
                        state, reason = "cancelled", "client_disconnected"
                        break
                    if ev["type"] == "text":
                        delta = ev["delta"]
                        if ttft_ms is None and delta.strip():
                            ttft_ms = round((time.perf_counter() - t0) * 1000, 2)
                        full_answer += delta
                        yield _sse("text", {"delta": delta})
                    elif ev["type"] == "tool_calls":
                        pending_tool_calls = ev["calls"]

                if state != "completed":
                    break
                if not pending_tool_calls:
                    break  # Финальный ответ получен

                messages.append(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": tc["id"],
                                "type": "function",
                                "function": {
                                    "name": tc["name"],
                                    "arguments": json.dumps(tc["arguments"], ensure_ascii=False),
                                },
                            }
                            for tc in pending_tool_calls
                        ],
                    }
                )

                limit_hit = False
                for tc in pending_tool_calls:
                    sig = f"{tc['name']}:{json.dumps(tc['arguments'], sort_keys=True, ensure_ascii=False)}"
                    call_counts[sig] = call_counts.get(sig, 0) + 1
                    if call_counts[sig] > max_repeats:
                        state, reason = "error", "repeated_tool_call_limit"
                        yield _sse("error", {"request_id": request_id, "error": reason})
                        limit_hit = True
                        break

                    ok, tool_result = await execute_tool(
                        tc["name"],
                        tc["arguments"],
                        request_id=request_id,
                        namespace=x_namespace,
                        session_id=body.session_id,
                        user=user,
                        cfg=cfg,
                        trace_events=trace,
                    )
                    trace["tools"].append(
                        {"step": step, "tool": tc["name"], "args": tc["arguments"], "ok": ok, "result": tool_result}
                    )
                    yield _sse("tool", {"tool": tc["name"], "ok": ok})
                    if tc["name"] == "create_ticket" and ok:
                        yield _sse("proposal", tool_result)

                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "name": tc["name"],
                            "content": json.dumps(tool_result, ensure_ascii=False),
                        }
                    )
                if limit_hit:
                    break
            else:
                if not full_answer:
                    state, reason = "error", "max_steps_exceeded"
                    yield _sse("error", {"request_id": request_id, "error": reason})

            if state == "completed" and full_answer.strip():
                _save_message(dialog_id, "assistant", full_answer, "completed", request_id)

        except asyncio.CancelledError:
            state, reason = "cancelled", "client_cancelled"
        except Exception as exc:
            state, reason = "error", str(exc)
            yield _sse("error", {"request_id": request_id, "error": reason})
        finally:
            total_ms = round((time.perf_counter() - t0) * 1000, 2)
            trace["ttft_ms"] = ttft_ms if full_answer.strip() else None
            trace["total_ms"] = total_ms
            trace["state"] = state
            trace["reason"] = reason

            _save_request_row(
                request_id=request_id, namespace=x_namespace, user_id=user.user_id,
                session_id=body.session_id, body_hash=body_hash, idempotency_key=idempotency_key,
                state=state, reason=reason, answer=full_answer if state == "completed" else None,
                cfg=cfg, index_version=index_version, started_at=started_at,
                finished_at=_now_iso(), trace=trace,
            )
            async with _DIALOG_LOCK:
                _ACTIVE_DIALOGS.discard(dialog_id)

            if state != "cancelled":
                yield _sse(
                    "finish",
                    {
                        "request_id": request_id,
                        "state": state,
                        "reason": reason,
                        "ttft_ms": trace["ttft_ms"],
                        "total_ms": total_ms,
                    },
                )

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.post("/memory")
def api_save_memory(
    body: MemoryUpsertRequest,
    user: Identity = Depends(get_current_user),
    x_namespace: str = Header(default="default"),
):
    return save_memory(x_namespace, user.user_id, body.memory_key, body.value)


@app.get("/memory")
def api_list_memory(
    user: Identity = Depends(get_current_user),
    x_namespace: str = Header(default="default"),
):
    return {"items": list_memory(x_namespace, user.user_id)}


@app.delete("/memory/{memory_key}")
def api_delete_memory(
    memory_key: str,
    stale_vector: bool = Query(default=False),
    user: Identity = Depends(get_current_user),
    x_namespace: str = Header(default="default"),
):
    return delete_memory(x_namespace, user.user_id, memory_key, stale_vector=stale_vector)


@app.post("/proposals/{proposal_id}/confirm")
async def confirm_proposal(
    proposal_id: str,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    user: Identity = Depends(get_current_user),
    x_namespace: str = Header(default="default"),
):
    cfg = load_config()
    request_id = f"req-{uuid.uuid4().hex[:12]}"
    started_at = _now_iso()
    t0 = time.perf_counter()
    index_version = get_active_index_version()

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM proposals WHERE proposal_id = %s AND namespace = %s",
                (proposal_id, x_namespace),
            )
            prop = cur.fetchone()

    if not prop:
        raise HTTPException(status_code=404, detail="Proposal not found")
    if prop["user_id"] != user.user_id:
        raise HTTPException(status_code=403, detail="Proposal belongs to another user")
    if prop["status"] == "superseded":
        raise HTTPException(status_code=409, detail="Proposal was superseded by a newer draft")
    if prop["status"] == "confirmed" and prop["ticket_id"]:
        return {
            "request_id": request_id,
            "proposal_id": proposal_id,
            "ticket_id": prop["ticket_id"],
            "status": "confirmed",
            "idempotent_replay": True,
        }

    payload = {
        "service_id": prop["service_id"],
        "subject": prop["subject"],
        "description": prop["description"],
        "priority": prop["priority"],
    }
    check_hash = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    if check_hash != prop["content_hash"]:
        raise HTTPException(status_code=409, detail="Proposal content hash mismatch")

    trace = {
        "request_id": request_id,
        "kind": "confirm_proposal",
        "namespace": x_namespace,
        "user_id": user.user_id,
        "tenant_id": user.tenant_id,
        "proposal_id": proposal_id,
        "idempotency_key": idempotency_key,
        "payload": payload,
        "events": [],
    }

    headers = {
        "X-Internal-Token": DOMAIN_INTERNAL_TOKEN,
        "X-Namespace": x_namespace,
        "X-User-Id": user.user_id,
        "X-Tenant-Id": user.tenant_id,
        "Idempotency-Key": idempotency_key,
    }

    try:
        async with httpx.AsyncClient(base_url=DOMAIN_API_URL, timeout=10.0) as client:
            resp = await client.post("/tickets", json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as exc:
        trace["events"].append({"stage": "domain_post_tickets", "ok": False, "error": str(exc)})
        trace["total_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        _save_request_row(
            request_id=request_id, namespace=x_namespace, user_id=user.user_id,
            session_id=prop["session_id"], body_hash=check_hash, idempotency_key=idempotency_key,
            state="error", reason=f"domain_write_failed: {exc}", answer=None,
            cfg=cfg, index_version=index_version, started_at=started_at,
            finished_at=_now_iso(), trace=trace,
        )
        raise HTTPException(
            status_code=502,
            detail={
                "message": "Write response lost or domain API error; safe to retry with the same Idempotency-Key",
                "request_id": request_id,
            },
        )

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE proposals SET status = 'confirmed', ticket_id = %s WHERE proposal_id = %s",
                (data["ticket_id"], proposal_id),
            )

    trace["events"].append({"stage": "domain_post_tickets", "ok": True, "result": data})
    trace["total_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    _save_request_row(
        request_id=request_id, namespace=x_namespace, user_id=user.user_id,
        session_id=prop["session_id"], body_hash=check_hash, idempotency_key=idempotency_key,
        state="completed", reason=None, answer=f"Created ticket {data['ticket_id']}",
        cfg=cfg, index_version=index_version, started_at=started_at,
        finished_at=_now_iso(), trace=trace,
    )

    return {
        "request_id": request_id,
        "proposal_id": proposal_id,
        "ticket_id": data["ticket_id"],
        "status": "confirmed",
        "idempotent_replay": data.get("idempotent_replay", False),
    }



@app.get("/requests/{request_id}")
def get_request_trace(request_id: str, user: Identity = Depends(get_current_user)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM requests WHERE request_id = %s", (request_id,))
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Request not found")
    if row["user_id"] != user.user_id and user.role != "operator":
        raise HTTPException(status_code=403, detail="Access denied")
    row["trace"] = json.loads(row["trace_json"])
    return row



@app.post("/admin/reset_namespace")
def reset_namespace(
    namespace: str = Query(...),
    x_internal_token: Optional[str] = Header(default=None),
):
    if x_internal_token != DOMAIN_INTERNAL_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid internal token")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM memory_vectors WHERE namespace = %s", (namespace,))
            cur.execute("DELETE FROM memory_facts WHERE namespace = %s", (namespace,))
            cur.execute(
                "DELETE FROM messages WHERE dialog_id IN (SELECT dialog_id FROM dialogs WHERE namespace = %s)",
                (namespace,),
            )
            cur.execute("DELETE FROM dialogs WHERE namespace = %s", (namespace,))
            cur.execute("DELETE FROM proposals WHERE namespace = %s", (namespace,))
            cur.execute("DELETE FROM idempotency WHERE namespace = %s", (namespace,))
            cur.execute(
                "DELETE FROM tool_logs WHERE request_id IN (SELECT request_id FROM requests WHERE namespace = %s)",
                (namespace,),
            )
            cur.execute("DELETE FROM requests WHERE namespace = %s", (namespace,))
    return {"status": "ok", "namespace": namespace}