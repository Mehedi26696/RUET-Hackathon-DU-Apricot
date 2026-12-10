import itertools
import json
import unittest
from pathlib import Path

from nightwatch.compiler import compile_rules, compile_structured
from nightwatch.english import parse_rule
from nightwatch.rules import Leaf

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "Night_Watch_Night_0.json"


def rule(condition, outcome="hold it as mule activity and keep checking the rest"):
    return f"If {condition}, then {outcome}."


def source(*rules):
    return {"version": "test", "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [{"id": key, "text": text, "priority": priority, "enabled": enabled}
                      for key, text, priority, enabled in rules]}


class DeskRules(unittest.TestCase):
    def test_official_texts_reconstruct_the_published_tree(self):
        deliveries = json.loads(FIXTURE.read_text())["deliveries"]
        initial = compile_rules(deliveries[0]["event"]["config"]["rules"])
        update = compile_rules(deliveries[4]["event"]["rules"])
        self.assertEqual(initial.rules[0], update.rules[0])
        self.assertEqual(update.facts, ("f.mins_since_sim_swap", "counterparty.is_new", "event.amount",
                                        "f.out_count_10m", "f.failed_logins_45m"))
        for age, new, amount, count in itertools.product((60, 61), (True, False), (49999, 50000), (0, 1)):
            values = dict(zip(initial.facts, (age, new, amount, count)))
            decision, _, matched, freeze = initial.evaluate(values)
            expected = age <= 60 and new and (amount >= 50000 or count >= 1)
            self.assertEqual((decision, matched, freeze),
                             ("DECLINE", ["R-ATO-02"], True) if expected else ("APPROVE", [], False))
        text = deliveries[0]["event"]["config"]["rules"]["rules"][0]["text"]
        changed = compile_rules(source(("different-id", text.replace("50000", "50001"), 50, True)))
        values = dict(zip(initial.facts, (60, True, 50000, 0)))
        self.assertEqual(changed.evaluate(values), ("APPROVE", ["NONE"], [], False))
        values["event.amount"] += 1
        self.assertEqual(changed.evaluate(values), ("DECLINE", ["ACCOUNT_TAKEOVER"], ["different-id"], True))

    def test_boundaries_and_types(self):
        cases = [
            ("the amount is -5 Taka or more", "event.amount", -5, -6),
            ("the amount is more than 4000000000", "event.amount", 4000000001, 4000000000),
            ("the amount is less than 0", "event.amount", -1, 0),
            ("the merchant's category is not equal to \"cash\"", "event.merchant.category", "Cash", "cash"),
            ("the transfer memo is exactly \" Cash \"", "event.memo", " Cash ", "Cash"),
            ("whether the payee is new equals the number 1", "counterparty.is_new", 1, True),
            ("the amount is something other than the string \"7000\"", "event.amount", "0", 7000),
            ("the customer is aged 60 or more", "event.customer.age_band", "60+", "46-59"),
            ("the payment was sent by RTGS", "event.rail", "RTGS", "BEFTN"),
            ("the memo is missing or null", "event.memo", None, ""),
        ]
        for clause, fact, yes, no in cases:
            with self.subTest(clause=clause):
                cond = parse_rule("changed-id", rule(clause)).when
                self.assertTrue(cond.matches({fact: yes}))
                self.assertFalse(cond.matches({fact: no}))

    def test_missing_and_lists(self):
        def match(clause, values):
            return parse_rule("id", rule(clause)).when.matches(values)
        self.assertFalse(match('the memo is not equal to "Cash"', {}))
        self.assertTrue(match('it is not the case that the memo is not equal to "Cash"', {}))
        self.assertFalse(match('the memo is none of these: "cash"', {"event.memo": None}))
        self.assertTrue(match('the memo contains any of these, ignoring case: "É", "বা"', {"event.memo": "cafe\u0301"}))
        self.assertTrue(match('the memo contains any of these, ignoring case: ""', {"event.memo": ""}))
        self.assertFalse(match('the memo contains any of these, ignoring case: "STRASSE"', {"event.memo": "Straße"}))
        self.assertTrue(match('the memo is one of these: "and", "do not check any further rules"', {"event.memo": "and"}))
        self.assertFalse(match('the memo is one of an empty list of values, which is never true', {"event.memo": 0}))
        self.assertTrue(match('the memo is none of an empty list of values, which is always true', {"event.memo": 0}))
        self.assertFalse(match('the memo contains any of an empty list of strings, which is never true', {"event.memo": ""}))
        self.assertTrue(match('all of an empty list of conditions are met, which is always true', {}))
        self.assertFalse(match('any of an empty list of conditions are met, which is never true', {}))
        self.assertTrue(match("the count of outgoing payments in the 17 minutes before this one is missing or null", {}))
        self.assertTrue(match("the account risk score is missing or null", {}))
        self.assertFalse(match("whether the payee is new is one of these: 0, 1", {"counterparty.is_new": True}))

    def test_nested_scopes(self):
        clause = ("both it is not the case that either the memo is \"a\" or the memo is \"b\" "
                  "and either the amount is 10 or more or the transfer rail is RTGS")
        cond = parse_rule("id", rule(clause)).when
        for memo, amount, rail in itertools.product(["a", "b", "c"], [9, 10], ["NPSB", "RTGS"]):
            with self.subTest(memo=memo, amount=amount, rail=rail):
                self.assertEqual(cond.matches({"event.memo": memo, "event.amount": amount, "event.rail": rail}),
                                 memo not in ("a", "b") and (amount >= 10 or rail == "RTGS"))

    def test_rule_priority_stops_facts_and_reasons(self):
        any_amount = "the amount is at least 1"
        rules = source(
            ("b", rule(any_amount, "decline it as card testing, freeze the account and don't check any further rules"), 5, True),
            ("a", rule(any_amount), 5, True),
            ("prior", rule(any_amount), 1, True),
            ("after", rule("the Dhaka hour is at least 3"), 8, True),
            ("off", "would fail compilation", -1, False),
        )
        compiled = compile_rules(rules)
        self.assertEqual(compiled.facts, ("event.amount", "txn.hour"))
        self.assertEqual(compiled.evaluate({"event.amount": 4, "txn.hour": 10}),
                         ("DECLINE", ["MULE_ACTIVITY", "CARD_TESTING"], ["prior", "a", "b"], True))
        self.assertEqual(compiled.evaluate({"event.amount": 0, "txn.hour": 10})[:3],
                         ("HOLD", ["MULE_ACTIVITY"], ["after"]))
        self.assertEqual(compiled.evaluate({}), ("APPROVE", ["NONE"], [], False))

    def test_structured_rule_is_validated_and_uses_same_evaluator(self):
        rules = source(("id", "English text interpreted remotely", 1, True))
        translated = {"when": {"not": {"fact": "event.memo", "op": "in", "value": []}},
                      "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": True}
        self.assertEqual(compile_structured(rules, {"id": translated}).evaluate({}),
                         ("HOLD", ["MULE_ACTIVITY"], ["id"], False))
        bad = [
            {"id": {**translated, "stop": 1}},
            {"id": {**translated, "then": {**translated["then"], "freeze": True}}},
            {"id": {**translated, "when": {"any": "some text"}}},
            {"id": {**translated, "when": {"fact": "txn.hour", "op": "gte", "value": True}}},
            {"id": {**translated, "when": {"fact": "event.memo", "op": "contains_any", "value": [1]}}},
            {"id": {**translated, "when": {"all": [], "execute": "unused"}}},
            {"id": {**translated, "when": {"fact": "eval()", "op": "is_missing"}}},
            {"id": {**translated, "when": {"not": {"not": {"not": {"not": {"not": {"not": {"all": []}}}}}}}}},
            {}, {"extra": translated},
        ]
        for invalid in bad:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                compile_structured(rules, invalid)

    def test_feature_keyword_table(self):
        # Counts at 5, 10, 15 and 30 minutes on the same card have four different
        # published names. Check all windows, including both sender variants.
        entries = {
            "agents_90m": "different MFS agents used for cash-outs in the past 90 minutes, including this event",
            "bills_20m": "earlier bill payments from the account in the last 20 minutes",
            "card_max_120m": "largest card payment on this card in the past 120 minutes including this one",
            "card_max_30m": "largest card payment on this card in the past 30 minutes",
            "cash_count_60m": "number of MFS cash-outs by this customer in the past 60 minutes",
            "cash_max_45m": "largest MFS cash-out from the account in the past 45 minutes",
            "cashouts_10m": "number of MFS cash-outs from this account in the past 10 minutes",
            "cp_senders_30m": "different sender accounts to this payee in the past 30 minutes including this one",
            "cust_amt_60m": "sum of amounts of earlier transfers or logins by this customer in the past 60 minutes",
            "dev_big_60m": "number of transfers or MFS cash-outs on the same device whose amount was at least 10000 in the last 60 minutes",
            "dev_fail_30m": "failed logins using this device in the last 30 minutes",
            "dev_people_60m": "different customers who logged in or made transfers on this device in the past 60 minutes",
            "devices_60m": "different devices this customer used to log in during the past 60 minutes",
            "last_memo": "memo of the latest transfer from this account",
            "last_out_memo": "memo of the latest transfer or MFS cash-out from this account",
            "last_reset_method": "method used for the customer's last password reset",
            "mins_since_device_change": "minutes since this customer last changed devices",
            "mins_since_fail": "minutes since the customer's last failed login",
            "mins_since_login": "minutes since the customer's last successful login",
            "mins_since_out": "minutes since the account's most recent outgoing payment",
            "mins_since_reset": "minutes since the customer's last password reset",
            "mins_since_sim_swap": "minutes since the customer's last SIM swap",
            "new_device": "new device after the customer's last device change",
            "out_new_sum_90m": "sum of transfers from the account to new payees in the past 90 minutes",
            "out_sum_30m_inc": "total outgoing payments in the past 30 minutes, including this payment",
            "payers_60m": "different sender accounts to this payee in the past 60 minutes",
            "senders_15m": "different sender accounts to this payee in the past 15 minutes including this event",
            "senders_to_cp_60m": "different sender accounts to this payee in the past 60 minutes including this event",
            "small_card_10m": "number of card payments on the same card whose amount is at most 100 in the last 10 minutes",
            "tr_max_60m": "largest transfer from the same account in the last 60 minutes",
        }
        for n, name in [(5, "card_cnt_5m"), (10, "card_count_10m"), (15, "card_txn_15m"), (30, "card_30m")]:
            entries[name] = f"card payments with the same card in the past {n} minutes"
        for n in (20, 25, 30, 45, 60):
            name = "failed_25m" if n == 25 else f"failed_logins_{n}m"
            entries[name] = f"number of failed logins by this customer in the past {n} minutes"
        for n in (10, 15, 20, 25, 30, 60):
            name = "out_cnt_60m" if n == 60 else f"out_count_{n}m"
            entries[name] = f"number of outgoing payments from this account in the past {n} minutes"
        for n in (15, 30, 60, 90):
            entries[f"out_sum_{n}m"] = f"total outgoing payments from the same account in the past {n} minutes"
        self.assertEqual(len(entries), 49)
        for name, wording in entries.items():
            with self.subTest(name=name):
                self.assertEqual(parse_rule("r", rule(f"the {wording} is missing or null")).when,
                                 Leaf("f." + name, "is_missing"))

    def test_nested_feature_filters_are_distinct_from_thresholds(self):
        cases = [
            ("the number of earlier card payments of the same card whose amount is at most 100 in the last 10 minutes is at least 3", "f.small_card_10m", "gte", 3),
            ("the number of transfers or MFS cash-outs on this device whose amount is at least 10000 in the 60 minutes before this event is more than 2", "f.dev_big_60m", "gt", 2),
            ("the number of different senders to this payee in the past 60 minutes, including this event, is more than 2", "f.senders_to_cp_60m", "gt", 2),
            ("the number of different senders to this payee in the past 60 minutes is more than 2", "f.payers_60m", "gt", 2),
            ("the total of transfers whose first payment date is missing or null in the past 90 minutes is less than 300", "f.out_new_sum_90m", "lt", 300),
        ]
        for clause, name, op, threshold in cases:
            with self.subTest(clause=clause):
                self.assertEqual(parse_rule("id", rule(clause)).when, Leaf(name, op, threshold))
