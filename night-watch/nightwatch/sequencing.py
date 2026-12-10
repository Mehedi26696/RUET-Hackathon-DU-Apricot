"""One independently scheduled worker per active session. Only it changes the ledger."""

import asyncio
from dataclasses import dataclass
import hashlib
import json

from .ledger import Ledger
from .schema import ValidationError, validate, validate_accounts


@dataclass
class Pending:
    event: dict
    digest: bytes
    arrived: float
    reply: asyncio.Future


def conflict(code):
    return 409, {"error": code}


class Session:
    def __init__(self, config, compiler):
        self.ledger = Ledger(config, compiler)
        self.timeout = config["gap_timeout_ms"] / 1000
        self.next_seq = 1
        self.pending = {}
        self.completed = {}
        self.changed = asyncio.Event()
        self.worker = None

    async def submit(self, event):
        seq = event["seq"]
        digest = hashlib.sha256(json.dumps(event, sort_keys=True, separators=(",", ":")).encode()).digest()
        if seq in self.completed:
            original, reply = self.completed[seq]
            return reply if original == digest else conflict("PAYLOAD_MISMATCH")
        if seq < self.next_seq:
            return conflict("STALE_SEQ")
        if seq in self.pending:
            pending = self.pending[seq]
            if pending.digest != digest:
                return conflict("PAYLOAD_MISMATCH")
        else:
            validate_accounts(event, self.ledger.balances, self.ledger.owners)
            loop = asyncio.get_running_loop()
            pending = self.pending[seq] = Pending(event, digest, loop.time(), loop.create_future())
            self.changed.set()
            if self.worker is None or self.worker.done():
                self.worker = asyncio.create_task(self.drain())
        # A disconnected client must not cancel another copy's reply.
        return await asyncio.shield(pending.reply)

    async def drain(self):
        while self.pending:
            if self.next_seq not in self.pending:
                self.changed.clear()
                oldest = min(p.arrived for p in self.pending.values())
                deadline = oldest + self.timeout
                try:
                    async with asyncio.timeout_at(deadline):
                        await self.changed.wait()
                    continue
                except TimeoutError:
                    if self.next_seq not in self.pending:
                        self.next_seq = min(self.pending)
            seq = self.next_seq
            pending = self.pending[seq]
            try:
                result = await self.ledger.apply(pending.event)
            except Exception as exc:
                # Unexpected programming errors must wake the HTTP caller as well.
                del self.pending[seq]
                pending.reply.set_exception(exc)
                continue
            self.completed[seq] = pending.digest, result
            del self.pending[seq]
            self.next_seq += 1
            pending.reply.set_result(result)


class Service:
    def __init__(self, compiler):
        self.compiler = compiler
        self.sessions = {}

    async def decide(self, event):
        try:
            validate(event)
            key = event["session_id"]
            if key not in self.sessions:
                if event["type"] != "SESSION_START":
                    return 400, {"error": "UNKNOWN_SESSION"}
                self.sessions[key] = Session(event["config"], self.compiler)
            return await self.sessions[key].submit(event)
        except ValidationError as error:
            return 400, {"error": error.code}
