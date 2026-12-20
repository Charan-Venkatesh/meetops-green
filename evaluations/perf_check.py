"""Latency, concurrency and memory check for a running MeetOps API (standard library only).

    python -m evaluations.perf_check --base http://localhost:8000 --token demo-alice-token --writes
    python -m evaluations.perf_check --base https://<api-gateway-host>          # read-only: safe on a shared deployment

Without --writes only GET endpoints are called. With --writes it books meetings in March-April 2027 for the
token's user, so use it on a local or throw-away database. --pid reports the server's resident memory
before and after the run (local process only).
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import statistics as st
import subprocess
import time
import urllib.error
import urllib.request


def call(base: str, token: str, path: str, body: dict | None = None, key: str | None = None) -> tuple[int, float]:
    """One HTTP call; returns (status code, latency in ms)."""
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if key:
        headers["Idempotency-Key"] = key
    req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body else None,
                                 headers=headers, method="POST" if body else "GET")
    t0 = time.perf_counter()
    try:
        urllib.request.urlopen(req, timeout=30).read()
        code = 200
    except urllib.error.HTTPError as e:
        code = e.code
    return code, (time.perf_counter() - t0) * 1000


def pct(values: list[float], q: float) -> float:
    """q-th percentile (0-1) by nearest rank."""
    return sorted(values)[max(0, int(len(values) * q + 0.5) - 1)]


def rss_mb(pid: int | None) -> float | None:
    """Resident memory of a local process in MB, or None when no pid was given."""
    if not pid:
        return None
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return int(out) / 1024 if out else None


def line(name: str, values: list[float]) -> None:
    print(f"{name:<34} n={len(values):<4} p50={st.median(values):6.1f} ms  p95={pct(values, .95):6.1f} ms  max={max(values):6.1f} ms")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8000")
    ap.add_argument("--token", default="demo-alice-token")
    ap.add_argument("--reads", type=int, default=200)
    ap.add_argument("--books", type=int, default=60)
    ap.add_argument("--writes", action="store_true", help="also book meetings and run the same-slot race")
    ap.add_argument("--pid", type=int, help="server process id, to report memory before and after")
    a = ap.parse_args()

    mem0 = rss_mb(a.pid)
    line("GET /ready (no auth)", [call(a.base, a.token, "/ready")[1] for _ in range(a.reads)])
    line("GET /appointments (sequential)", [call(a.base, a.token, "/appointments")[1] for _ in range(a.reads)])
    with cf.ThreadPoolExecutor(20) as ex:
        t0 = time.perf_counter()
        lat = list(ex.map(lambda _: call(a.base, a.token, "/appointments")[1], range(a.reads * 2)))
        wall = time.perf_counter() - t0
    line("GET /appointments (20 parallel)", lat)
    print(f"{'  throughput':<34} {len(lat) / wall:6.0f} requests/s")

    if a.writes:
        # a fresh block of days per run, so repeated runs never collide with earlier bookings
        run = int(time.time())
        day0 = dt.datetime(2028, 1, 3, 8, 0) + dt.timedelta(days=(run // 60) % 1500)
        results = []
        for i in range(a.books):
            s = day0 + dt.timedelta(minutes=30 * i)
            results.append(call(a.base, a.token, "/appointments",
                                {"title": f"perf {i}", "start_at": s.isoformat(), "end_at": (s + dt.timedelta(minutes=30)).isoformat(),
                                 "member_emails": ["rahul@example.com"]}, key=f"perf-{run}-{i}"))
        ok = [ms for code, ms in results if code == 200]
        line("POST /appointments (book, 2 people)", ok)
        print(f"{'  booked / rejected':<34} {len(ok)} / {len(results) - len(ok)}")

        slot = day0 + dt.timedelta(days=3)
        body = {"title": "race", "start_at": slot.isoformat(), "end_at": (slot + dt.timedelta(minutes=30)).isoformat(),
                "member_emails": ["rahul@example.com"]}
        with cf.ThreadPoolExecutor(20) as ex:
            codes = list(ex.map(lambda i: call(a.base, a.token, "/appointments", body, key=f"race-{run}-{i}")[0], range(20)))
        print(f"same-slot race, 20 parallel bookings -> {dict((c, codes.count(c)) for c in sorted(set(codes)))}"
              "   (exactly one 200, the rest 409, means no double booking)")

    mem1 = rss_mb(a.pid)
    if mem0 and mem1:
        print(f"server memory before/after: {mem0:.0f} MB -> {mem1:.0f} MB")


if __name__ == "__main__":
    main()
