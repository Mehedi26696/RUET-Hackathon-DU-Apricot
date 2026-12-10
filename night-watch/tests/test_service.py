import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from nightwatch.llm import RuleCompiler
from nightwatch.sequencing import Service


TRACE = json.loads((Path(__file__).resolve().parents[1] / "fixtures/Night_Watch_Night_0.json").read_text())
START, TRANSFER = (TRACE["deliveries"][i]["event"] for i in (0, 5))
HOLD = "If the amount is at least 10 Taka, hold it for the analysts as mule activity, and keep checking the rest."
FREEZE = "If the amount is at least 10 Taka, decline it as card testing and freeze the account, and don't check any further rules."
CONFIRMED = "If the payee is a confirmed fraudster, decline it as mule activity, and keep checking the rest."


def opening(rule=None, *, default="APPROVE", session="S", gap=1500):
    start = deepcopy(START)
    start["session_id"] = session
    config = start["config"]
    config.update(hold_capacity_per_hour=1, gap_timeout_ms=gap)
    config["accounts"] = [{"account_id": "A-113", "customer_id": "C-113", "balance": 100},
                          {"account_id": "A-2", "customer_id": "C-2", "balance": 0}]
    config["rules"]["default"]["decision"] = default
    config["rules"]["rules"] = [] if rule is None else [{"id": "R", "enabled": True, "priority": 1, "text": rule}]
    return start


def event(seq, kind="TRANSFER", session="S", hour=None, **fields):
    moment = datetime.fromisoformat(START["ts"]) + timedelta(seconds=seq)
    if hour is not None:
        moment = moment.replace(hour=hour)
    e = dict(seq=seq, type=kind, session_id=session, ts=moment.isoformat(), received_at=moment.isoformat())
    if kind == "TRANSFER":
        e.update({k: deepcopy(TRANSFER[k]) for k in ("account_id", "customer", "rail", "counterparty", "device_id", "geo")})
        e["amount"] = 10
    return {**e, **fields}


def internal(seq):
    return event(seq, rail="INTERNAL", counterparty={**TRANSFER["counterparty"], "account_id": "A-2"})


def credit(seq, recipient=False):
    return event(seq, "SALARY_CREDIT", amount=1, source="employer", account_id="A-2" if recipient else "A-113",
                 customer={**TRANSFER["customer"], "id": "C-2" if recipient else "C-113"})


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = Service(RuleCompiler())

    async def ok(self, e):
        status, body = await self.service.decide(e)
        self.assertEqual(status, 200, body)
        return body

    async def test_pending_duplicates_conflicts_and_isolation(self):
        await self.ok(opening())
        waiting = asyncio.create_task(self.service.decide(event(3, amount=80)))
        await asyncio.sleep(.01)
        duplicate = asyncio.create_task(self.service.decide(event(3, amount=80)))
        self.assertEqual(await self.service.decide(event(3)), (409, {"error": "PAYLOAD_MISMATCH"}))
        await self.ok(opening(session="s2"))
        self.assertEqual((await self.ok(event(2, session="s2")))["balance_after"], 90)
        self.assertFalse(waiting.done())
        await self.ok(event(2, amount=50))
        first, second = await asyncio.gather(waiting, duplicate)
        self.assertEqual(first, second)
        self.assertEqual(first[1]["reason_codes"], ["INSUFFICIENT_FUNDS"])
        self.assertEqual(first[1]["balance_after"], 50)
        self.assertEqual(await self.service.decide(event(3, amount=80)), first)
        self.assertEqual(await self.service.decide(event(3)), (409, {"error": "PAYLOAD_MISMATCH"}))

    async def test_gap_deadline_and_late_delivery(self):
        await self.ok(opening())
        loop = asyncio.get_running_loop()
        before = loop.time()
        await self.ok(event(4))
        self.assertGreaterEqual(loop.time() - before, 1.48)
        self.assertEqual(await self.service.decide(event(2)), (409, {"error": "STALE_SEQ"}))
        self.assertEqual(await self.service.decide(event(3)), (409, {"error": "STALE_SEQ"}))
        await self.ok(event(5, "ANALYST_VERDICT", ref_seq=2, verdict="FRAUD"))
        await self.ok(event(6, "ANALYST_VERDICT", ref_seq=8, verdict="FRAUD"))
        self.assertEqual((await self.ok(event(7)))["balance_after"], 80)

    async def test_invalid_event_leaves_slot_free(self):
        self.assertEqual(await self.service.decide(event(2)), (400, {"error": "UNKNOWN_SESSION"}))
        await self.ok(opening())
        self.assertEqual(await self.service.decide(event(2, amount=False)), (400, {"error": "INVALID_FIELD"}))
        self.assertEqual(await self.service.decide(event(2, account_id="other")), (400, {"error": "UNKNOWN_ACCOUNT"}))
        self.assertEqual((await self.ok(event(2)))["balance_after"], 90)

    async def test_hold_capture_capacity_and_internal_credits(self):
        await self.ok(opening(HOLD))
        hold = await self.ok(internal(2))
        self.assertEqual((hold["decision"], hold["balance_after"]), ("HOLD", 90))
        self.assertEqual((await self.ok(credit(3, recipient=True)))["balance_after"], 1)
        await self.ok(event(4, "ANALYST_VERDICT", ref_seq=2, verdict="LEGIT"))
        await self.ok(event(5, "ANALYST_VERDICT", ref_seq=2, verdict="LEGIT"))
        self.assertEqual((await self.ok(credit(6, recipient=True)))["balance_after"], 12)
        override = await self.ok(internal(7))
        self.assertEqual((override["decision"], override["reason_codes"], override["matched_rules"]),
                         ("APPROVE", ["HOLD_CAPACITY_EXCEEDED"], ["R"]))
        self.assertEqual((await self.ok(credit(8, recipient=True)))["balance_after"], 23)
        self.assertEqual((await self.ok(event(9, hour=23)))["decision"], "HOLD")
        for seq in (10, 11):
            await self.ok(event(seq, "ANALYST_VERDICT", hour=23, ref_seq=9, verdict="FRAUD"))
        self.assertEqual((await self.ok({**credit(12), **{k: v for k, v in event(12, hour=23).items() if k in ("ts", "received_at")}}))["balance_after"], 81)

    async def test_fraud_payee_applies_to_held_approved_and_declined_transfers(self):
        for original in ("APPROVE", "DECLINE", "HOLD"):
            with self.subTest(original=original):
                self.service = Service(RuleCompiler())
                await self.ok(opening(default=original))
                await self.ok(event(2))
                await self.ok(event(3, "ANALYST_VERDICT", ref_seq=2, verdict="FRAUD"))
                await self.ok(event(4, "RULES_UPDATE", rules=opening(CONFIRMED)["config"]["rules"]))
                later = await self.ok(event(5))
                self.assertEqual(later["facts"], {"counterparty.confirmed_fraud": True})
                self.assertEqual(later["decision"], "DECLINE")
                self.assertEqual(later["balance_after"], 90 if original == "APPROVE" else 100)

    async def test_frozen_and_funds_pipeline_and_declined_history(self):
        await self.ok(opening(FREEZE))
        poor = await self.ok(event(2, amount=101))
        self.assertEqual(poor["reason_codes"], ["INSUFFICIENT_FUNDS"])
        self.assertNotIn("facts", poor)
        freeze = await self.ok(event(3))
        self.assertEqual(freeze["actions"], [{"type": "FREEZE", "account_id": "A-113"}])
        self.assertEqual((await self.ok(credit(4)))["balance_after"], 101)
        frozen = await self.ok(event(5, amount=102))
        self.assertEqual(frozen["reason_codes"], ["ACCOUNT_FROZEN"])
        self.assertEqual(frozen["matched_rules"], [])
        self.assertNotIn("facts", frozen)
        # Another night, where the first insufficient-funds transfer still counts.
        await self.ok(opening(session="other"))
        await self.ok(event(2, session="other", amount=101))
        rule = ("If the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, "
                "card payments or bill payments) in the 10 minutes before this one, hold it as mule activity, "
                "and keep checking the rest.")
        await self.ok(event(3, "RULES_UPDATE", session="other", rules=opening(rule)["config"]["rules"]))
        later = await self.ok(event(4, session="other"))
        self.assertEqual((later["decision"], later["facts"]), ("HOLD", {"f.out_count_10m": 1}))

    async def test_failed_compilation_consumes_slot_and_preserves_default_or_previous_rules(self):
        bad = opening("unreadable", default="HOLD")
        error = (422, {"error": "COMPILATION_FAILED"})
        self.assertEqual(await self.service.decide(bad), error)
        self.assertEqual(await self.service.decide(bad), error)
        self.assertEqual((await self.ok(event(2)))["decision"], "HOLD")
        await self.ok(event(3, "RULES_UPDATE", rules=opening(FREEZE)["config"]["rules"]))
        update = event(4, "RULES_UPDATE", rules=bad["config"]["rules"])
        self.assertEqual(await self.service.decide(update), error)
        self.assertEqual((await self.ok(event(5)))["decision"], "DECLINE")
        self.assertEqual(await self.service.decide(update), error)

    async def test_llm_is_opt_in_and_only_receives_unparsed_rules(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": "unused"}, clear=True):
            self.assertIsNone(RuleCompiler.from_env().translator)
        fallback = AsyncMock(return_value={"X": {"when": {"fact": "event.amount", "op": "gte", "value": 75},
                                      "then": {"decision": "DECLINE", "reason": "CARD_TESTING"}, "stop": True}})
        self.service = Service(RuleCompiler(fallback))
        await self.ok(opening(HOLD))
        await self.ok(event(2))
        fallback.assert_not_awaited()
        rules = opening(HOLD)["config"]["rules"]
        rules["rules"].append({"id": "X", "priority": 0, "enabled": True, "text": "alternate wording"})
        await self.ok(event(3, "RULES_UPDATE", rules=rules))
        self.assertEqual((await self.ok(event(4, amount=75)))["matched_rules"], ["X"])
        fallback.assert_awaited_once_with({"X": "alternate wording"})
        fallback.return_value = {"wrong id": {}}
        self.assertEqual(await self.service.decide(event(5, "RULES_UPDATE", rules=rules)), (422, {"error": "COMPILATION_FAILED"}))
        self.assertEqual((await self.ok(event(6, amount=75)))["matched_rules"], ["X"])
