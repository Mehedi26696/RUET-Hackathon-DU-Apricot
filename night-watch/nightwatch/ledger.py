"""State transitions for one night, called only by its sequence worker."""

from collections import Counter
import json

from .compiler import compile_rules
from .features import BUILTIN_NAMES, FEATURE_NAMES, History
from .schema import MONEY_IN, MONEY_TYPES


def response(decision="ACK", reasons=None, matched=None, actions=None):
    return {"decision": decision, "reason_codes": reasons or ["NONE"],
            "matched_rules": matched or [], "actions": actions or []}


class Ledger:
    def __init__(self, config, compiler):
        self.compiler = compiler
        self.balances = {a["account_id"]: a["balance"] for a in config["accounts"]}
        self.owners = {a["account_id"]: a["customer_id"] for a in config["accounts"]}
        self.capacity = config["hold_capacity_per_hour"]
        self.hourly_holds = Counter()
        self.holds = {}
        self.transfer_payees = {}
        self.fraud_payees = set()
        self.frozen = set()
        self.history = History()
        self.rules = compile_rules({**config["rules"], "rules": []})

    async def apply(self, event):
        kind = event["type"]
        if kind in ("SESSION_START", "RULES_UPDATE"):
            source = event["config"]["rules"] if kind == "SESSION_START" else event["rules"]
            try:
                self.rules = await self.compiler(source)
            except ValueError:
                return 422, {"error": "COMPILATION_FAILED"}
        if kind == "ANALYST_VERDICT":
            self.verdict(event["ref_seq"], event["verdict"])
        body = self.money(event) if kind in MONEY_TYPES else response()
        self.history.record(event)
        return 200, body

    def verdict(self, seq, verdict):
        if verdict == "FRAUD" and seq in self.transfer_payees:
            self.fraud_payees.add(self.transfer_payees[seq])
        hold = self.holds.pop(seq, None)
        if hold:
            account, amount, recipient = hold
            if verdict == "FRAUD":
                self.balances[account] += amount
            elif recipient is not None:
                self.balances[recipient] += amount

    def money(self, event):
        account, amount = event["account_id"], event["amount"]
        if event["type"] == "TRANSFER":
            self.transfer_payees[event["seq"]] = event["counterparty"]["account_id"]
        if event["type"] in MONEY_IN:
            self.balances[account] += amount
            body = response("APPROVE")
            body["explanation"] = f"Credited {amount} Taka to {account}."
        elif account in self.frozen:
            body = response("DECLINE", ["ACCOUNT_FROZEN"])
            body["explanation"] = f"Account {account} is frozen."
        elif self.balances[account] < amount:
            body = response("DECLINE", ["INSUFFICIENT_FUNDS"])
            body["explanation"] = f"The available {self.balances[account]} Taka cannot cover {amount} Taka."
        else:
            body = self.evaluate_outgoing(event)
        body["balance_after"] = self.balances[account]
        return body

    def evaluate_outgoing(self, event):
        account, amount = event["account_id"], event["amount"]
        values = self.history.resolve(self.rules.facts, event, self.balances[account], self.fraud_payees)
        decision, reasons, matched, freeze = self.rules.evaluate(values)
        facts = {key: value for key, value in values.items() if key in BUILTIN_NAMES or key in FEATURE_NAMES}
        recipient = None
        if event["type"] == "TRANSFER" and event["rail"] == "INTERNAL":
            recipient = event["counterparty"]["account_id"]
        if decision == "HOLD":
            hour = event["ts"][:13]  # Validated Dhaka local date and hour.
            if self.hourly_holds[hour] >= self.capacity:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.hourly_holds[hour] += 1
                self.holds[event["seq"]] = (account, amount, recipient)
        actions = []
        if decision == "DECLINE" and freeze:
            self.frozen.add(account)
            actions.append({"type": "FREEZE", "account_id": account})
        if decision in ("HOLD", "APPROVE"):
            self.balances[account] -= amount
            if decision == "APPROVE" and recipient is not None:
                self.balances[recipient] += amount
        body = response(decision, reasons, matched, actions)
        source = ", ".join(matched) if matched else "ruleset default"
        explanation = f"{decision} by {source} ({', '.join(reasons)})"
        if facts:
            pairs = (f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in facts.items())
            explanation += "; facts: " + ", ".join(pairs)
        body.update(facts=facts, explanation=explanation + ".")
        return body
