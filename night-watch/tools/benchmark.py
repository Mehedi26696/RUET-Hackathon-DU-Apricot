"""Race 30 debits against a single account and verify every resulting balance."""

import argparse
import asyncio
import json
import math
from pathlib import Path
import statistics
import time
import uuid
from datetime import datetime, timedelta

import aiohttp

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "Night_Watch_Night_0.json"


async def benchmark(url):
    fixture = json.loads(FIXTURE.read_text())
    session_id = "burst-" + uuid.uuid4().hex
    start = fixture["deliveries"][0]["event"]
    start["session_id"] = session_id
    start["config"]["accounts"][0]["balance"] = 1500
    start["config"]["rules"]["rules"] = []
    stamp = datetime.fromisoformat(start["ts"])
    template = fixture["deliveries"][5]["event"]
    endpoint = url.rstrip("/") + "/decide"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as client:
        async with client.post(endpoint, json=start) as reply:
            if reply.status != 200 or (await reply.json()).get("decision") != "ACK":
                raise RuntimeError("session start failed")
        async def debit(i):
            ts = (stamp + timedelta(seconds=i)).isoformat()
            event = {**template, "seq": i + 1, "amount": 100, "ts": ts, "received_at": ts, "session_id": session_id}
            before = time.perf_counter()
            async with client.post(endpoint, json=event) as reply:
                body = await reply.json()
                elapsed = (time.perf_counter() - before) * 1000
                expected = ("APPROVE", ["NONE"]) if i <= 15 else ("DECLINE", ["INSUFFICIENT_FUNDS"])
                if (reply.status != 200 or (body.get("decision"), body.get("reason_codes")) != expected
                        or body.get("balance_after") != max(0, 1500 - 100 * i)
                        or body.get("actions") != [] or body.get("matched_rules") != []):
                    raise RuntimeError(f"unexpected response on seq {i + 1}: {reply.status} {body}")
            return elapsed
        latencies = sorted(await asyncio.gather(*(debit(i) for i in range(30, 0, -1))))
    return statistics.median(latencies), latencies[math.ceil(.95 * len(latencies)) - 1], max(latencies)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    median, p95, maximum = asyncio.run(benchmark(parser.parse_args().url))
    print(f"30 concurrent debits, 15 approved, 15 declined, final balance 0 Taka. "
          f"Median {median:.2f} ms, p95 {p95:.2f} ms, max {maximum:.2f} ms.")
