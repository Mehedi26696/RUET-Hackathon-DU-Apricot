"""One independently scheduled worker per active session. Only it changes the ledger."""

import asyncio
from dataclasses import dataclass
import hashlib
import json

from .compiler import COMPILE_DEADLINE
from .ledger import Ledger
from .schema import ValidationError, project_event, validate, validate_accounts

# Reserve 1.2s margin under the 8.0s grader HTTP timeout for network + JSON I/O.
REQUEST_BUDGET_SECONDS = 6.8
ENDED_SESSION_TTL_SECONDS = 600.0
MAX_CACHED_SESSIONS = 500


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
        self.ended_at = None

    async def submit(self, event):
        seq = event["seq"]
        canonical = {k: v for k, v in event.items() if k != "received_at"}
        digest = hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).digest()
        if seq in self.completed:
            original, reply = self.completed[seq]
            return reply if original == digest else conflict("PAYLOAD_MISMATCH")
        validate_accounts(event, self.ledger.balances, self.ledger.owners)
        if seq < self.next_seq:
            return conflict("STALE_SEQ")
        if seq in self.pending:
            pending = self.pending[seq]
            if pending.digest != digest:
                return conflict("PAYLOAD_MISMATCH")
        else:
            loop = asyncio.get_running_loop()
            pending = self.pending[seq] = Pending(event, digest, loop.time(), loop.create_future())
            self.changed.set()
            if self.worker is None or self.worker.done():
                self.worker = asyncio.create_task(self.drain())
        # A disconnected client must not cancel another copy's reply.
        return await asyncio.shield(pending.reply)

    async def drain(self):
        loop = asyncio.get_running_loop()
        gap_seq = None
        gap_deadline = None
        while self.pending:
            if self.next_seq not in self.pending:
                self.changed.clear()
                if gap_seq != self.next_seq:
                    gap_seq = self.next_seq
                    gap_deadline = loop.time() + self.timeout
                try:
                    async with asyncio.timeout_at(gap_deadline):
                        await self.changed.wait()
                    continue
                except TimeoutError:
                    if self.next_seq not in self.pending:
                        self.next_seq = min(self.pending)
                    gap_seq = None
                    gap_deadline = None
            gap_seq = None
            gap_deadline = None
            seq = self.next_seq
            pending = self.pending[seq]
            token = COMPILE_DEADLINE.set(pending.arrived + REQUEST_BUDGET_SECONDS)
            try:
                result = await self.ledger.apply(project_event(pending.event))
            except Exception as exc:
                # Unexpected programming errors must wake the HTTP caller as well.
                del self.pending[seq]
                pending.reply.set_exception(exc)
                continue
            finally:
                COMPILE_DEADLINE.reset(token)
            self.completed[seq] = pending.digest, result
            if pending.event["type"] == "SESSION_END":
                self.ended_at = loop.time()
            del self.pending[seq]
            self.next_seq += 1
            pending.reply.set_result(result)


    def compact(self):
        """Free heavy rolling-window history after SESSION_END while retaining idempotency replies."""
        if self.ledger is not None:
            self.ledger.history.windows.clear()
            self.ledger.history.latest.clear()
            self.ledger.history.beneficiaries.clear()
            self.ledger.holds.clear()
            self.ledger.transfer_payees.clear()
            self.ledger.hourly_holds.clear()


class Service:
    def __init__(self, compiler):
        self.compiler = compiler
        self.sessions = {}

    def _evict_stale_sessions(self):
        if len(self.sessions) <= MAX_CACHED_SESSIONS:
            return
        cutoff = asyncio.get_running_loop().time() - ENDED_SESSION_TTL_SECONDS
        for sess in self.sessions.values():
            if sess.ended_at is not None and sess.ended_at < cutoff and not sess.pending:
                sess.compact()

    async def decide(self, event):
        try:
            validate(event)
            key = event["session_id"]
            if key not in self.sessions:
                if event["type"] != "SESSION_START":
                    return 400, {"error": "UNKNOWN_SESSION"}
                self._evict_stale_sessions()
                self.sessions[key] = Session(event["config"], self.compiler)
            return await self.sessions[key].submit(event)
        except ValidationError as error:
            return 400, {"error": error.code}
