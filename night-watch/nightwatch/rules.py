"""Compiled conditions and the risk desk's ordered evaluation semantics."""

from dataclasses import dataclass
import operator
import unicodedata


def normalized(text):
    return unicodedata.normalize("NFC", text).lower()


NUMERIC = {"lt": operator.lt, "lte": operator.le, "gt": operator.gt, "gte": operator.ge}


@dataclass(frozen=True)
class Leaf:
    fact: str
    op: str
    value: object = None

    def facts(self):
        return (self.fact,)

    def matches(self, values):
        actual = values.get(self.fact)
        if self.op == "is_missing":
            return actual is None
        if actual is None or isinstance(actual, (list, dict)):
            return False
        if self.op in NUMERIC:
            return (type(actual) is int and type(self.value) is int
                    and NUMERIC[self.op](actual, self.value))
        if self.op in ("eq", "neq"):
            return type(actual) is type(self.value) and ((actual == self.value) == (self.op == "eq"))
        if self.op == "contains_any":
            return isinstance(actual, str) and any(
                normalized(word) in normalized(actual) for word in self.value
            )
        found = any(type(item) is type(actual) and item == actual for item in self.value)
        return found if self.op == "in" else not found


@dataclass(frozen=True)
class Group:
    kind: str
    children: tuple

    def facts(self):
        return tuple(dict.fromkeys(fact for child in self.children for fact in child.facts()))

    def matches(self, values):
        if self.kind == "not":
            return not self.children[0].matches(values)
        results = (child.matches(values) for child in self.children)
        return all(results) if self.kind == "all" else any(results)


@dataclass(frozen=True)
class Rule:
    id: str
    when: Leaf | Group
    decision: str
    reason: str
    freeze: bool
    stop: bool


class Ruleset:
    def __init__(self, default, rules):
        self.default = default
        self.rules = tuple(rules)
        self.facts = tuple(dict.fromkeys(fact for rule in self.rules for fact in rule.when.facts()))

    def evaluate(self, values):
        ranks = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
        decision = "APPROVE"
        reasons = []
        matched = []
        freeze = False
        for rule in self.rules:
            if not rule.when.matches(values):
                continue
            matched.append(rule.id)
            if ranks[rule.decision] > ranks[decision]:
                decision = rule.decision
            if rule.reason != "NONE" and rule.reason not in reasons:
                reasons.append(rule.reason)
            freeze |= rule.freeze
            if rule.stop:
                break
        if not matched:
            return self.default["decision"], [self.default["reason"]], [], False
        return decision, reasons or ["NONE"], matched, freeze
