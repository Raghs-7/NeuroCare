"""Exercise an isolated synthetic demo directly on IPv4 loopback.

    python3 scripts/load-smoke.py --port 8000 [--pause 1.5] [--rounds 3]

Run 2, 5, 10 and 20 simultaneous visits in separate cohorts. Each round
repeats a whole cohort. Pause in seconds between answers (default 0).
Each visit confirms a report, rates the visit, then withdraws consent.
Use a test API only. Audit and background events can outlive withdrawal.

Percentiles use nearest ranks in milliseconds for attempted HTTP requests,
excluding pauses. Errors and limited count affected visits. Busy counts
HTTP 429/503 replies. Any failed visit or withdrawal returns a nonzero exit.
"""

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException
from math import ceil, isfinite
from threading import Barrier
from time import perf_counter, sleep
from uuid import uuid4


@dataclass
class Visit:
    requests: list[float] = field(default_factory=list)
    turns: list[float] = field(default_factory=list)
    feedback: list[float] = field(default_factory=list)
    limited: bool = False
    busy: int = 0
    error: bool = False
    withdrawal_error: bool = False


def visit(port, pause, ready):
    result = Visit()
    token = None

    def call(endpoint, expected, body=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = json.dumps(body) if body else None
        start = perf_counter()
        try:
            # Fixed address, no environment proxies, no redirect following.
            with closing(HTTPConnection("127.0.0.1", port, timeout=60)) as client:
                client.request(
                    "POST" if data else "DELETE", "/api/v1/" + endpoint, data, headers
                )
                response = client.getresponse()
                result.busy += response.status in (429, 503)
                if response.status != expected:
                    raise ValueError
                return json.load(response) if expected != 204 else None
        finally:
            elapsed = (perf_counter() - start) * 1000
            result.requests.append(elapsed)
            if endpoint == "turns":
                result.turns.append(elapsed)
            elif endpoint == "feedback":
                result.feedback.append(elapsed)

    ready.wait()
    failures = (HTTPException, OSError, ValueError, KeyError, TypeError)
    try:
        session = call(
            "sessions", 201, {"consent": True, "interview": True, "language": "en"}
        )
        token = session["token"]
        prompt = session["prompt"]
        for expected, text in (
            ("name", "Skip"),
            ("age", "Skip"),
            ("gender", "Skip"),
            ("symptoms", "I have had a headache for three days."),
            (None, "finish"),
            ("review", "Confirm"),
        ):
            if prompt["urgent"] or prompt["complete"]:
                raise ValueError
            if expected and prompt["field"] != expected:
                raise ValueError
            sleep(pause)
            prompt = call("turns", 200, {"text": text, "turn_id": str(uuid4())})
            result.limited |= bool(prompt["limited"])
        if prompt["urgent"] or not prompt["complete"]:
            raise ValueError
        call("feedback", 204, {"rating": 4})
    except failures:
        result.error = True
    finally:
        if token:
            try:
                call("consent", 204)
            except failures:
                result.error = result.withdrawal_error = True
    return result


def percentiles(values):
    ordered = sorted(values)
    if not ordered:
        return "n/a"
    return "/".join(
        f"{ordered[ceil(p * len(ordered) / 100) - 1]:.1f}" for p in (50, 95, 99)
    )


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--pause", type=float, default=0)
    parser.add_argument("--rounds", type=int, default=1)
    args = parser.parse_args()
    if (
        not 1 <= args.port <= 65535
        or not isfinite(args.pause)
        or args.pause < 0
        or args.rounds < 1
    ):
        parser.error("Use a valid port, nonnegative pause and positive round count.")

    failed = False
    for size in (2, 5, 10, 20):
        visits = []
        with ThreadPoolExecutor(max_workers=size) as pool:
            for _ in range(args.rounds):
                ready = Barrier(size)
                wave = [
                    pool.submit(visit, args.port, args.pause, ready)
                    for _ in range(size)
                ]
                visits.extend(task.result() for task in wave)
        errors = sum(v.error for v in visits)
        failed |= bool(errors)
        print(
            f"concurrent={size} visits={len(visits)} errors={errors} "
            f"withdrawal_errors={sum(v.withdrawal_error for v in visits)} "
            f"busy={sum(v.busy for v in visits)} limited={sum(v.limited for v in visits)} "
            f"ms(p50/p95/p99) all={percentiles(t for v in visits for t in v.requests)} "
            f"turns={percentiles(t for v in visits for t in v.turns)} "
            f"feedback={percentiles(t for v in visits for t in v.feedback)}",
            flush=True,
        )
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
