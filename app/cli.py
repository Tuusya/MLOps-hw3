import argparse
import json
import os
import sys
import httpx

AGENT_URL = os.environ.get("AGENT_URL", "http://localhost:8000")
USER_TOKENS = {
    "alice": os.environ["TOKEN_ALICE"],
    "anton": os.environ["TOKEN_ANTON"],
    "olga": os.environ["TOKEN_OLGA"],
    "boris": os.environ["TOKEN_BORIS"],
}


def _headers(user: str, namespace: str, idem_key: str | None = None) -> dict[str, str]:
    h = {"Authorization": f"Bearer {USER_TOKENS[user]}", "X-Namespace": namespace}
    if idem_key:
        h["Idempotency-Key"] = idem_key
    return h


def cmd_chat(args):
    with httpx.Client(base_url=AGENT_URL, timeout=90.0) as client:
        with client.stream(
            "POST",
            "/chat/stream",
            headers=_headers(args.user, args.namespace, args.key),
            json={"session_id": args.session, "message": args.message},
        ) as resp:
            if resp.status_code != 200:
                print(f"HTTP {resp.status_code}: {resp.read().decode()}", file=sys.stderr)
                sys.exit(1)
            event_name = None
            for line in resp.iter_lines():
                if line.startswith("event: "):
                    event_name = line.removeprefix("event: ").strip()
                elif line.startswith("data: "):
                    data = json.loads(line.removeprefix("data: "))
                    if event_name == "text":
                        print(data["delta"], end="", flush=True)
                    elif event_name == "proposal":
                        print(f"\n[PROPOSAL] {json.dumps(data, ensure_ascii=False)}")
                    elif event_name == "tool":
                        print(f"\n[TOOL] {data['tool']} ok={data['ok']}", file=sys.stderr)
                    elif event_name == "finish":
                        print(f"\n[FINISH] {json.dumps(data, ensure_ascii=False)}")
                    elif event_name == "error":
                        print(f"\n[ERROR] {json.dumps(data, ensure_ascii=False)}", file=sys.stderr)


def cmd_remember(args):
    r = httpx.post(
        f"{AGENT_URL}/memory",
        headers=_headers(args.user, args.namespace),
        json={"memory_key": args.memory_key, "value": args.value},
        timeout=60.0,
    )
    print(r.status_code, json.dumps(r.json(), ensure_ascii=False))


def cmd_confirm(args):
    r = httpx.post(
        f"{AGENT_URL}/proposals/{args.proposal_id}/confirm",
        headers=_headers(args.user, args.namespace, args.key),
        timeout=60.0,
    )
    print(r.status_code, json.dumps(r.json(), ensure_ascii=False))


def cmd_trace(args):
    r = httpx.get(
        f"{AGENT_URL}/requests/{args.request_id}",
        headers=_headers(args.user, args.namespace),
        timeout=60.0,
    )
    print(json.dumps(r.json()["trace"], ensure_ascii=False, indent=2))


def main():
    p = argparse.ArgumentParser(description="NimbusDesk CLI")
    p.add_argument("--user", default="alice", choices=list(USER_TOKENS.keys()))
    p.add_argument("--namespace", default="default")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("chat")
    c.add_argument("session")
    c.add_argument("message")
    c.add_argument("--key", default=None)
    c.set_defaults(func=cmd_chat)

    m = sub.add_parser("remember")
    m.add_argument("memory_key")
    m.add_argument("value")
    m.set_defaults(func=cmd_remember)

    cf = sub.add_parser("confirm")
    cf.add_argument("proposal_id")
    cf.add_argument("--key", required=True)
    cf.set_defaults(func=cmd_confirm)

    tr = sub.add_parser("trace")
    tr.add_argument("request_id")
    tr.set_defaults(func=cmd_trace)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()