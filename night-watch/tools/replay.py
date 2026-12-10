"""Replay a practice night, including the declared overlapping delivery waves."""

import argparse
import asyncio
import json
from pathlib import Path
import uuid

import aiohttp

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "Night_Watch_Night_0.json"


async def replay(url, fixture, session_id=None):
    deliveries = fixture["deliveries"]
    session_id = session_id or "replay-" + uuid.uuid4().hex
    sent_blocks = set()
    checked = 0
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as client:
        async def check(delivery):
            event = {**delivery["event"], "session_id": session_id}
            async with client.post(url.rstrip("/") + "/decide", json=event) as reply:
                actual = await reply.json()
                # Canonical JSON also distinguishes booleans from integers.
                if reply.status != delivery["status"] or json.dumps(actual, sort_keys=True) != json.dumps(delivery["body"], sort_keys=True):
                    raise RuntimeError(f"seq {event['seq']}: expected {delivery['status']} {delivery['body']}, got {reply.status} {actual}")
        for delivery in deliveries:
            if "block" not in delivery:
                await check(delivery)
                checked += 1
                continue
            block = delivery["block"]
            if block in sent_blocks:
                continue
            sent_blocks.add(block)
            members = {d["event"]["seq"]: d for d in deliveries if d.get("block") == block}
            tasks = []
            for seq in fixture["waves"][block]["order"]:
                tasks.append(asyncio.create_task(check(members[seq])))
                await asyncio.sleep(0.02)
            await asyncio.gather(*tasks)
            checked += len(tasks)
    return checked


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--fixture", type=Path, default=FIXTURE)
    parser.add_argument("--session-id", help="default: a fresh session on every run")
    args = parser.parse_args()
    count = asyncio.run(replay(args.url, json.loads(args.fixture.read_text()), args.session_id))
    print(f"Matched all {count} HTTP statuses and response bodies.")
