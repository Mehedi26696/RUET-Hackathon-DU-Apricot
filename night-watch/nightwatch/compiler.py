"""Compile one complete replacement ruleset before installing it on its session."""

from contextvars import ContextVar
import re

from .english import REASONS, parse_rule
from .rules import NUMERIC, Group, Leaf, Rule, Ruleset

COMPILE_DEADLINE = ContextVar("compile_deadline", default=None)


def ordered_rules(ruleset):
    enabled = (rule for rule in ruleset["rules"] if rule["enabled"])
    return sorted(enabled, key=lambda rule: (rule["priority"], rule["id"]))


def compile_rules(ruleset):
    return Ruleset(ruleset["default"], [
        parse_rule(rule["id"], rule["text"]) for rule in ordered_rules(ruleset)
    ])


def scalar(value):
    return value is None or type(value) in (int, bool, str)


def condition_from_json(node, depth=0):
    """Accept only the contest AST. Generated text is never executable."""
    if not isinstance(node, dict) or depth > 5:
        raise ValueError("invalid condition object or nesting")
    if set(node) == {"not"}:
        return Group("not", (condition_from_json(node["not"], depth + 1),))
    for kind in ("all", "any"):
        if set(node) == {kind} and isinstance(node[kind], list):
            return Group(kind, tuple(condition_from_json(child, depth + 1) for child in node[kind]))
    if set(node) not in ({"fact", "op"}, {"fact", "op", "value"}):
        raise ValueError("invalid condition shape")
    fact = node["fact"]
    if not isinstance(fact, str) or not re.fullmatch(r"undefined|[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+", fact):
        raise ValueError("invalid fact name")
    op, value = node["op"], node.get("value")
    if op == "is_missing":
        return Leaf(fact, op)
    if "value" not in node or not isinstance(op, str):
        raise ValueError("invalid comparison")
    if op in ("eq", "neq") and scalar(value):
        return Leaf(fact, op, value)
    if op in NUMERIC and type(value) is int:
        return Leaf(fact, op, value)
    if op in ("in", "not_in", "contains_any") and isinstance(value, list):
        valid = (lambda item: isinstance(item, str)) if op == "contains_any" else scalar
        if all(valid(item) for item in value):
            return Leaf(fact, op, tuple(value))
    raise ValueError("invalid comparison operator or operand")


def compile_structured(ruleset, translations):
    """Validate an id-keyed translation and reuse the local rule evaluator."""
    ordered = ordered_rules(ruleset)
    if not isinstance(translations, dict) or set(translations) != {rule["id"] for rule in ordered}:
        raise ValueError("translation IDs must match all enabled rules")
    rules = []
    for source in ordered:
        rule_id = source["id"]
        rule = translations[rule_id]
        if not isinstance(rule, dict) or set(rule) != {"when", "then", "stop"} or type(rule["stop"]) is not bool:
            raise ValueError("invalid translated rule")
        outcome = rule["then"]
        if not isinstance(outcome, dict) or set(outcome) not in (
            {"decision", "reason"}, {"decision", "reason", "freeze"},
        ):
            raise ValueError("invalid outcome fields")
        decision = outcome["decision"]
        reason = outcome["reason"]
        freeze = outcome.get("freeze", False)
        if decision not in ("APPROVE", "HOLD", "DECLINE") or reason not in REASONS.values():
            raise ValueError("invalid decision or reason")
        if type(freeze) is not bool or (freeze and decision != "DECLINE"):
            raise ValueError("invalid freeze instruction")
        rules.append(Rule(rule_id, condition_from_json(rule["when"]), decision, reason, freeze, rule["stop"]))
    return Ruleset(ruleset["default"], rules)
