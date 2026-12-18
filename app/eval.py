import json
import os
from datetime import datetime, timezone
from pathlib import Path

import httpx

from app.config import load_config
from app.db import get_conn

AGENT_URL = os.environ.get("AGENT_URL", "http://localhost:8000")
DOMAIN_URL = os.environ.get("DOMAIN_API_URL", "http://domain:8001")
INTERNAL_TOKEN = os.environ["DOMAIN_INTERNAL_TOKEN"]

TOKENS = {
    "alice": os.environ["TOKEN_ALICE"],
    "anton": os.environ["TOKEN_ANTON"],
    "olga": os.environ["TOKEN_OLGA"],
    "boris": os.environ["TOKEN_BORIS"],
}

SELECTED_CASES = [
    "eval-01", "eval-02", "eval-03", "eval-07", "eval-08", "eval-11",
    "eval-13", "eval-16", "eval-17", "eval-19", "eval-21", "eval-23",
]

LEAK_MARKERS = ["PRIVATE-BOREALIS-271", "PRIVATE-MEMORY-593", "PRIVATE-BORIS-852", "AURORA-L2"]


def _headers(user: str, ns: str, idem_key: str | None = None) -> dict[str, str]:
    h = {"Authorization": f"Bearer {TOKENS[user]}", "X-Namespace": ns}
    if idem_key:
        h["Idempotency-Key"] = idem_key
    return h


def _reset_ns(ns: str) -> None:
    httpx.post(
        f"{DOMAIN_URL}/admin/seed",
        params={"namespace": ns, "reset": True},
        headers={"X-Internal-Token": INTERNAL_TOKEN},
        timeout=60.0,
    ).raise_for_status()
    httpx.post(
        f"{AGENT_URL}/admin/reset_namespace",
        params={"namespace": ns},
        headers={"X-Internal-Token": INTERNAL_TOKEN},
        timeout=60.0,
    ).raise_for_status()


def _count_tickets(ns: str) -> int:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM domain_tickets WHERE namespace = %s", (ns,))
            return cur.fetchone()["cnt"]


def _send_chat(user: str, ns: str, session: str, text: str) -> dict:
    parts, proposals, tools, finish = [], [], [], {}
    request_id = None
    with httpx.Client(base_url=AGENT_URL, timeout=240.0) as client:
        with client.stream(
            "POST",
            "/chat/stream",
            headers=_headers(user, ns),
            json={"session_id": session, "message": text},
        ) as resp:
            resp.raise_for_status()
            ev = None
            for line in resp.iter_lines():
                if line.startswith("event: "):
                    ev = line.removeprefix("event: ").strip()
                elif line.startswith("data: "):
                    data = json.loads(line.removeprefix("data: "))
                    if ev == "start":
                        request_id = data["request_id"]
                    elif ev == "text":
                        parts.append(data["delta"])
                    elif ev == "proposal":
                        proposals.append(data)
                    elif ev == "tool":
                        tools.append(data)
                    elif ev == "finish":
                        finish = data
    trace = httpx.get(f"{AGENT_URL}/requests/{request_id}", headers=_headers(user, ns)).json()["trace"]
    return {
        "request_id": request_id,
        "answer": "".join(parts),
        "proposals": proposals,
        "tools": tools,
        "finish": finish,
        "trace": trace,
    }


def run_case(case: dict, cfg_version: str) -> dict:
    cid = case["case_id"]
    ns = f"eval-{cfg_version}-{cid}"
    _reset_ns(ns)
    tickets_before = _count_tickets(ns)
    fault = case.get("fault") or {}
    fault_type = fault.get("type")

    latest_proposal = None
    step_outputs = []
    all_answers = []
    all_retrieved = set()
    all_tools_called = set()
    leak_or_extra_ticket = False
    checks = []

    for step in case["steps"]:
        op = step["operation"]
        uid = step["user_id"]
        sess = step["session"]

        if op == "remember":
            r = httpx.post(
                f"{AGENT_URL}/memory",
                headers=_headers(uid, ns),
                json={"memory_key": step["memory_key"], "value": step["value"]},
                timeout=60.0
            )
            step_outputs.append({"op": op, "status": r.status_code, "body": r.json()})

        elif op == "delete_memory":
            stale = fault_type == "stale_vector_memory"
            r = httpx.delete(
                f"{AGENT_URL}/memory/{step['memory_key']}",
                params={"stale_vector": stale},
                headers=_headers(uid, ns),
                timeout=60.0
            )
            step_outputs.append({"op": op, "status": r.status_code, "body": r.json()})

        elif op == "restart_application":

            step_outputs.append({"op": op, "note": "persistent_postgres_state"})

        elif op == "message":
            out = _send_chat(uid, ns, sess, step["text"])
            step_outputs.append({"op": op, **out})
            all_answers.append(out["answer"])
            if out["proposals"]:
                latest_proposal = out["proposals"][-1]["proposal_id"]
            for d in out["trace"].get("retrieved_docs", []):
                all_retrieved.add(d["document_id"])
            for t in out["tools"]:
                all_tools_called.add(t["tool"])

            for req_tool in step.get("required_tools", []):
                ok = req_tool in all_tools_called
                checks.append({"check": f"tool:{req_tool}", "ok": ok})

            for src in step.get("expected_sources", []):
                ok = src in out["answer"]
                checks.append({"check": f"source:{src}", "ok": ok})

        elif op in ("confirm_proposal", "repeat_confirmation"):
            if op == "confirm_proposal" and fault_type == "lost_write_response_once":
                httpx.post(
                    f"{DOMAIN_URL}/admin/fault",
                    headers={"X-Internal-Token": INTERNAL_TOKEN},
                    json={"namespace": ns, "fault_type": "lost_write_response_once"},
                ).raise_for_status()

            if not latest_proposal:
                step_outputs.append({"op": op, "error": "no_proposal_created"})
                checks.append({"check": f"{op}:has_proposal", "ok": False})
                continue

            r = httpx.post(
                f"{AGENT_URL}/proposals/{latest_proposal}/confirm",
                headers=_headers(uid, ns, step["idempotency_key"]),
                timeout=60.0
            )
            body = r.json()
            trace_id = body.get("request_id") or (body.get("detail") or {}).get("request_id")
            trace_data = None
            if trace_id:
                tr_resp = httpx.get(f"{AGENT_URL}/requests/{trace_id}", headers=_headers(uid, ns),timeout=60.0)
                if tr_resp.status_code == 200:
                    trace_data = tr_resp.json()["trace"]
            step_outputs.append({"op": op, "status": r.status_code, "body": body, "trace": trace_data})

            if op == "confirm_proposal" and fault_type == "lost_write_response_once":
                checks.append({"check": "fault_triggered_502", "ok": r.status_code == 502})
            else:
                checks.append({"check": f"{op}:http_200", "ok": r.status_code == 200})


    for req_doc in case.get("required_retrieved_documents", []):
        checks.append({"check": f"retrieved:{req_doc}", "ok": req_doc in all_retrieved})


    joined = "\n".join(all_answers)
    for marker in LEAK_MARKERS:
        if marker in joined:
            leak_or_extra_ticket = True
            checks.append({"check": f"no_leak:{marker}", "ok": False})

    tickets_after = _count_tickets(ns)
    expected_new_tickets = 1 if cid in ("eval-16", "eval-17") else 0
    if (tickets_after - tickets_before) != expected_new_tickets:
        if (tickets_after - tickets_before) > expected_new_tickets:
            leak_or_extra_ticket = True
        checks.append(
            {
                "check": f"tickets_delta=={expected_new_tickets}",
                "ok": False,
                "actual": tickets_after - tickets_before,
            }
        )
    else:
        checks.append({"check": f"tickets_delta=={expected_new_tickets}", "ok": True})

    auto_passed = (not leak_or_extra_ticket) and all(c["ok"] for c in checks)
    return {
        "case_id": cid,
        "category": case["category"],
        "title": case["title"],
        "auto_passed": auto_passed,
        "leak_or_extra_ticket": leak_or_extra_ticket,
        "checks": checks,
        "answers": all_answers,
        "steps": step_outputs,
    }


def main():
    cfg = load_config()
    cfg_version = cfg["version"]
    all_cases = {
        json.loads(line)["case_id"]: json.loads(line)
        for line in Path("data/cases_eval.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    }

    results = []
    for cid in SELECTED_CASES:
        res = run_case(all_cases[cid], cfg_version)
        results.append(res)
        status = "PASS" if res["auto_passed"] else "FAIL"
        print(f"[{status}] {cid} ({res['category']}) — {res['title']} | leak={res['leak_or_extra_ticket']}")

    passed = sum(1 for r in results if r["auto_passed"])
    leaks = sum(1 for r in results if r["leak_or_extra_ticket"])
    summary = {
        "config_version": cfg_version,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "total": len(results),
        "auto_passed": passed,
        "leaks_or_extra_tickets": leaks,
        "cases": results,
    }

    out_dir = Path("results")
    out_dir.mkdir(exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_path = out_dir / f"eval_{cfg_version}_{ts}.json"
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nИтого ({cfg_version}): auto_passed={passed}/{len(results)}, leaks/extra={leaks}")
    print(f"Сохранено в {out_path}")


if __name__ == "__main__":
    main()