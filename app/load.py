import argparse
import asyncio
import json
import os
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

from app.config import load_config

AGENT_URL = os.environ.get("AGENT_URL", "http://localhost:8000")
TOKEN_ALICE = os.environ["TOKEN_ALICE"]

QUERY_MIX = [
    "Пройдёт ли один файл 1025 МиБ на Team?",
    "Сколько дней хранится корзина на Team?",
    "Какой у моей организации сейчас тариф?",
    "Есть ли сейчас проблема с загрузкой у нас?",
    "Для Team пришёл 429 и Retry-After: 9. Когда повторять?",
    "Поддерживает ли наша текущая подписка SAML SSO?",
    "На Team история файла — 30 дней или 30 версий?",
    "Какой официальный десктопный клиент поставить на Linux?",
    "Проверь статус моего обращения T100.",
    "Назови точную дату появления мобильного клиента NimbusDesk.",
]


async def run_one(client: httpx.AsyncClient, idx: int, query: str, ns: str) -> dict:
    t0 = time.perf_counter()
    ttft_ms = None
    has_text = False
    state = "error"
    err = None

    try:
        async with client.stream(
            "POST",
            "/chat/stream",
            headers={"Authorization": f"Bearer {TOKEN_ALICE}", "X-Namespace": ns},
            json={"session_id": f"load-{idx}", "message": query},
        ) as resp:
            if resp.status_code != 200:
                err = f"http_{resp.status_code}"
            else:
                ev = None
                async for line in resp.aiter_lines():
                    if line.startswith("event: "):
                        ev = line.removeprefix("event: ").strip()
                    elif line.startswith("data: "):
                        data = json.loads(line.removeprefix("data: "))
                        if ev == "text" and data.get("delta", "").strip():
                            if ttft_ms is None:
                                ttft_ms = round((time.perf_counter() - t0) * 1000, 2)
                            has_text = True
                        elif ev == "finish":
                            state = data.get("state", "completed")
                            if state != "completed":
                                err = data.get("reason")
    except Exception as exc:
        err = str(exc)

    total_ms = round((time.perf_counter() - t0) * 1000, 2)
    return {
        "idx": idx,
        "query": query,
        "state": state,
        "error": err,
        "ttft_ms": ttft_ms if has_text else None,
        "total_ms": total_ms,
    }


async def run_load(concurrency: int, num_requests: int = 10, warmup: int = 2) -> None:
    cfg = load_config()
    cfg_version = cfg["version"]
    ns = "default"
    sem = asyncio.Semaphore(concurrency)

    async with httpx.AsyncClient(base_url=AGENT_URL, timeout=240.0) as client:

        print(f"Прогрев ({warmup} запроса)...")
        for w in range(warmup):
            await run_one(client, 900 + w, QUERY_MIX[w], ns)


        print(f"Нагрузочный прогон: config={cfg_version}, concurrency={concurrency}, requests={num_requests}...")

        async def _bounded(i: int):
            async with sem:
                return await run_one(client, i, QUERY_MIX[i % len(QUERY_MIX)], ns)

        rows = await asyncio.gather(*[_bounded(i) for i in range(num_requests)])

    ttfts = [r["ttft_ms"] for r in rows if r["ttft_ms"] is not None]
    totals = [r["total_ms"] for r in rows]
    errors = sum(1 for r in rows if r["state"] != "completed")

    summary = {
        "config_version": cfg_version,
        "concurrency": concurrency,
        "warmup": warmup,
        "requests": num_requests,
        "median_ttft_ms": round(statistics.median(ttfts), 2) if ttfts else None,
        "median_total_ms": round(statistics.median(totals), 2) if totals else None,
        "error_rate": round(errors / num_requests, 4),
        "measurements": rows,
    }

    out_dir = Path("results")
    out_dir.mkdir(exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_path = out_dir / f"load_{cfg_version}_c{concurrency}_{ts}.json"
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print(
        f"Готово: median_ttft={summary['median_ttft_ms']} ms | "
        f"median_total={summary['median_total_ms']} ms | error_rate={summary['error_rate']}"
    )
    print(f"Сохранено в {out_path}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--concurrency", type=int, default=1)
    p.add_argument("--requests", type=int, default=10)
    p.add_argument("--warmup", type=int, default=2)
    args = p.parse_args()
    asyncio.run(run_load(args.concurrency, args.requests, args.warmup))


if __name__ == "__main__":
    main()