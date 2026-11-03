"""A small load test for the routes students hit most (phase 21). It uses only httpx, so it runs
from any machine against any deployment:

    python -m uv run python scripts/load_test.py --base-url http://localhost:8020 \
        --concurrency 20 --seconds 20 [--email you@example.com --password ...]

Without credentials it exercises the public catalog. With them it signs in once and also
exercises the signed-in routes (profile, inbox count, streak, daily goal, attempts list, quota).
It prints, per route: requests, errors, requests per second and p50 / p95 / p99 latency, and
writes the same to evals/reports/load_<time>.json. Exit code 1 when a threshold is missed:
any 5xx, an error rate above 1 %, or a p95 above --p95-ms (default 800).

It does NOT start or reset anything and sends only GET requests. Run it against staging, not a
laptop, before quoting a number: a laptop sharing a CPU with its database says little about AWS.
Note the baseline rate limit (240 requests a minute per token by default) will answer 429 to a
single signed-in user at this rate, which is the limiter working: raise `BASELINE_LIMIT_PER_TOKEN`
on the target for a capacity run, or use several accounts.
"""

import argparse
import asyncio
import json
import statistics
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

PUBLIC = ["/api/v1/exam-categories", "/api/v1/exams"]
SLUG_ROUTES = ["/api/v1/exams/{slug}", "/api/v1/exams/{slug}/syllabus?stage={stage}", "/api/v1/exams/{slug}/pattern?stage={stage}", "/api/v1/exams/{slug}/pyq/papers", "/api/v1/exams/{slug}/products"]
SIGNED_IN = [
    "/api/v1/users/me",
    "/api/v1/notifications/inbox/unread-count",
    "/api/v1/users/me/streak",
    "/api/v1/users/me/daily-goal",
    "/api/v1/users/me/attempts",
    "/api/v1/ai/quota?exam_slug={slug}",
]


def percentile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * p))] if ordered else 0.0


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8020")
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--seconds", type=float, default=20)
    parser.add_argument("--email")
    parser.add_argument("--password")
    parser.add_argument("--p95-ms", type=float, default=800)
    args = parser.parse_args()

    limits = httpx.Limits(max_connections=args.concurrency * 2)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=15, limits=limits) as client:
        exams = (await client.get("/api/v1/exams")).json()
        slug = exams[0]["slug"]
        detail = (await client.get(f"/api/v1/exams/{slug}")).json()
        stage = (detail.get("stages") or [{"slug": "prelims"}])[0]["slug"]
        routes = PUBLIC + [r.format(slug=slug, stage=stage) for r in SLUG_ROUTES]
        headers: dict[str, str] = {}
        if args.email and args.password:
            login = await client.post("/api/v1/auth/login", json={"email": args.email, "password": args.password})
            if login.status_code != 200:
                print(f"login failed: {login.status_code} {login.text[:200]}")
                return 2
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
            routes += [r.format(slug=slug, stage=stage) for r in SIGNED_IN]
        print(f"{args.base_url}: {len(routes)} routes, {args.concurrency} workers, {args.seconds:.0f}s, signed in: {bool(headers)}")

        latencies: dict[str, list[float]] = {r: [] for r in routes}
        statuses: dict[str, dict[int, int]] = {r: {} for r in routes}
        deadline = time.monotonic() + args.seconds

        async def worker(offset: int) -> None:
            i = offset
            while time.monotonic() < deadline:
                route = routes[i % len(routes)]
                i += 1
                started = time.perf_counter()
                try:
                    status = (await client.get(route, headers=headers if route in SIGNED_IN_SET else {})).status_code
                except httpx.HTTPError:
                    status = 0
                latencies[route].append((time.perf_counter() - started) * 1000)
                statuses[route][status] = statuses[route].get(status, 0) + 1

        SIGNED_IN_SET = {r.format(slug=slug, stage=stage) for r in SIGNED_IN}
        began = time.monotonic()
        await asyncio.gather(*(worker(n) for n in range(args.concurrency)))
        elapsed = time.monotonic() - began

    report, failed = [], False
    print(f"\n{'route':58} {'reqs':>6} {'rps':>7} {'p50':>7} {'p95':>7} {'p99':>7}  statuses")
    for route in routes:
        ms, codes = latencies[route], statuses[route]
        total = len(ms)
        bad = sum(n for code, n in codes.items() if code == 0 or code >= 500)
        throttled = codes.get(429, 0)
        row = {
            "route": route,
            "requests": total,
            "rps": round(total / elapsed, 1),
            "p50_ms": round(statistics.median(ms), 1) if ms else 0,
            "p95_ms": round(percentile(ms, 0.95), 1),
            "p99_ms": round(percentile(ms, 0.99), 1),
            "statuses": codes,
            "server_errors": bad,
            "throttled": throttled,
        }
        report.append(row)
        flag = ""
        fine = codes.get(200, 0) + throttled + (codes.get(404, 0) if "/pattern" in route else 0)  # a stage may have no pattern yet
        if bad or (total and (total - fine) / total > 0.01) or row["p95_ms"] > args.p95_ms:
            failed, flag = True, "  <-- check"
        print(f"{route:58} {total:>6} {row['rps']:>7} {row['p50_ms']:>7} {row['p95_ms']:>7} {row['p99_ms']:>7}  {codes}{flag}")
    out = Path(__file__).resolve().parents[1] / "evals" / "reports" / f"load_{datetime.now(UTC):%Y%m%d_%H%M%S}.json"
    out.write_text(json.dumps({"base_url": args.base_url, "concurrency": args.concurrency, "seconds": args.seconds, "signed_in": bool(headers), "routes": report}, indent=2), encoding="utf-8")
    print(f"\nwritten to {out}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
