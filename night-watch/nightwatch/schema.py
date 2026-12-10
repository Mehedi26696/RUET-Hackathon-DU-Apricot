"""Request validation for Night Watch (problem statement §§7, 8.4)."""

import re
from datetime import date, datetime


class ValidationError(ValueError):
    def __init__(self, code, detail):
        self.code = code
        super().__init__(detail)


MONEY_IN = frozenset({"SALARY_CREDIT", "REMITTANCE_IN"})
MONEY_OUT = frozenset({"TRANSFER", "BILL_PAY", "CARD_TXN", "MFS_CASHOUT"})
MONEY_TYPES = MONEY_IN | MONEY_OUT

_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+06:00")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _invalid(path, detail):
    raise ValidationError("INVALID_FIELD", f"{path} {detail}")


def _fields(obj, fields, parent=""):
    """Validate required, non-null fields with JSON-strict types; ignore extras."""
    for key, expected in fields.items():
        path = f"{parent}.{key}" if parent else key
        if key not in obj or obj[key] is None:
            raise ValidationError("MISSING_FIELD", f"{path} is required")
        if type(obj[key]) is not expected:
            _invalid(path, f"must have type {expected.__name__}")


def _choice(value, choices, path):
    if value not in choices:
        _invalid(path, "is outside the permitted values")


def _timestamp(value, path):
    if not _TIMESTAMP.fullmatch(value):
        _invalid(path, "must be a whole-second timestamp ending in +06:00")
    try:
        datetime.fromisoformat(value)
    except ValueError:
        _invalid(path, "contains an invalid date or time")


def _nonnegative(obj, keys, parent):
    for key in keys:
        if obj[key] < 0:
            _invalid(f"{parent}.{key}", "must be nonnegative")


_CUSTOMER = {
    "id": str,
    "segment": str,
    "age_band": str,
    "home_geo": str,
    "avg_monthly_out": int,
    "account_age_days": int,
    "last_active_days": int,
}
_MONEY = {"customer": dict, "account_id": str, "amount": int}
_PAYEE = {"account_id": str, "bank": str, "name": str}
_EVENT_FIELDS = {
    "SESSION_START": {"config": dict},
    "SESSION_END": {},
    "RULES_UPDATE": {"rules": dict},
    "ANALYST_VERDICT": {"ref_seq": int, "verdict": str},
    "BENEFICIARY_ADD": {"customer": dict, "beneficiary": dict},
    "SIM_SWAP": {"customer": dict},
    "DEVICE_CHANGE": {"customer": dict, "old_device_id": str, "new_device_id": str},
    "PASSWORD_RESET": {"customer": dict, "device_id": str, "method": str},
    "LOGIN": {"customer": dict, "device_id": str, "geo": str, "success": bool},
    "BILL_PAY": {**_MONEY, "biller_category": str},
    "CARD_TXN": {**_MONEY, "card_id": str, "merchant": dict, "entry_mode": str},
    "MFS_CASHOUT": {**_MONEY, "agent_id": str, "geo": str},
    "REMITTANCE_IN": {**_MONEY, "source_country": str},
    "SALARY_CREDIT": {**_MONEY, "source": str},
    "TRANSFER": {**_MONEY, "rail": str, "device_id": str, "geo": str, "counterparty": dict},
}

_REASONS = {
    "ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING", "DORMANT_REACTIVATION", "NONE",
}


def _ruleset(ruleset, path):
    _fields(ruleset, {"version": str, "default": dict, "rules": list}, path)
    default = ruleset["default"]
    _fields(default, {"decision": str, "reason": str}, f"{path}.default")
    _choice(default["decision"], {"APPROVE", "DECLINE", "HOLD"}, f"{path}.default.decision")
    _choice(default["reason"], _REASONS, f"{path}.default.reason")
    ids = set()
    for index, rule in enumerate(ruleset["rules"]):
        rule_path = f"{path}.rules[{index}]"
        if not isinstance(rule, dict):
            _invalid(rule_path, "must be an object")
        _fields(rule, {"id": str, "priority": int, "enabled": bool, "text": str}, rule_path)
        if rule["id"] in ids:
            _invalid(f"{rule_path}.id", "must be unique within the ruleset")
        ids.add(rule["id"])


def _config(config):
    _fields(config, {
        "night_start": str, "night_end": str, "hold_capacity_per_hour": int,
        "gap_timeout_ms": int, "accounts": list, "rules": dict,
    }, "config")
    for key in ("night_start", "night_end"):
        _timestamp(config[key], f"config.{key}")
    if config["night_end"] < config["night_start"]:
        _invalid("config.night_end", "precedes night_start")
    _nonnegative(config, ("gap_timeout_ms", "hold_capacity_per_hour"), "config")
    accounts, customers = set(), set()
    for index, account in enumerate(config["accounts"]):
        path = f"config.accounts[{index}]"
        if not isinstance(account, dict):
            _invalid(path, "must be an object")
        _fields(account, {"account_id": str, "customer_id": str, "balance": int}, path)
        _nonnegative(account, ("balance",), path)
        if account["account_id"] in accounts or account["customer_id"] in customers:
            _invalid(path, "duplicates an opening account or owner")
        accounts.add(account["account_id"])
        customers.add(account["customer_id"])
    _ruleset(config["rules"], "config.rules")


def _customer(customer):
    _fields(customer, _CUSTOMER, "customer")
    _choice(customer["age_band"], {"18-25", "26-35", "36-45", "46-59", "60+"}, "customer.age_band")
    _choice(customer["segment"], {
        "STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL",
    }, "customer.segment")
    _nonnegative(customer, ("account_age_days", "avg_monthly_out", "last_active_days"), "customer")


def _transfer(event):
    _choice(event["rail"], {"NPSB", "BEFTN", "RTGS", "INTERNAL"}, "rail")
    payee = event["counterparty"]
    _fields(payee, _PAYEE, "counterparty")
    if "first_seen" not in payee:
        raise ValidationError("MISSING_FIELD", "counterparty.first_seen must be supplied")
    seen = payee["first_seen"]
    if seen is not None:
        if not isinstance(seen, str) or not _DATE.fullmatch(seen):
            _invalid("counterparty.first_seen", "must be a date or null")
        try:
            date.fromisoformat(seen)
        except ValueError:
            _invalid("counterparty.first_seen", "contains an invalid date")


def validate(event):
    """Validate the parsed JSON body before it occupies a sequence slot."""
    if not isinstance(event, dict):
        raise ValidationError("MALFORMED_JSON", "the JSON body must be an object")
    _fields(event, {"session_id": str, "seq": int, "type": str, "ts": str, "received_at": str})
    kind = event["type"]
    if kind not in _EVENT_FIELDS:
        raise ValidationError("UNKNOWN_TYPE", f"unknown event type {kind!r}")
    if event["seq"] < 1:
        _invalid("seq", "must be positive")
    for key in ("ts", "received_at"):
        _timestamp(event[key], key)
    if event["received_at"] < event["ts"]:
        _invalid("received_at", "precedes ts")

    fields = _EVENT_FIELDS[kind]
    _fields(event, fields)
    if "customer" in fields:
        _customer(event["customer"])
    if kind in MONEY_TYPES and event["amount"] <= 0:
        _invalid("amount", "must be positive")
    if kind in ("TRANSFER", "MFS_CASHOUT") and event.get("memo") is not None:
        _fields(event, {"memo": str})

    if kind == "SESSION_START":
        if event["seq"] != 1:
            _invalid("seq", "must be 1 for SESSION_START")
        _config(event["config"])
    elif kind == "RULES_UPDATE":
        _ruleset(event["rules"], "rules")
    elif kind == "ANALYST_VERDICT":
        if event["ref_seq"] < 1:
            _invalid("ref_seq", "must be positive")
        _choice(event["verdict"], {"FRAUD", "LEGIT"}, "verdict")
    elif kind == "BENEFICIARY_ADD":
        _fields(event["beneficiary"], _PAYEE, "beneficiary")
    elif kind == "CARD_TXN":
        _choice(event["entry_mode"], {"ONLINE", "POS"}, "entry_mode")
        _fields(event["merchant"], {"id": str, "category": str, "country": str}, "merchant")
    elif kind == "TRANSFER":
        _transfer(event)
    return event


def validate_accounts(event, balances, owners=None):
    """Validate account references against the opening configuration of this night."""
    if event["type"] not in MONEY_TYPES:
        return
    source = event["account_id"]
    if source not in balances:
        raise ValidationError("UNKNOWN_ACCOUNT", "source account is absent from config.accounts")
    if owners is not None and owners[source] != event["customer"]["id"]:
        _invalid("account_id", "belongs to a different customer")
    if event["type"] == "TRANSFER" and event["rail"] == "INTERNAL":
        destination = event["counterparty"]["account_id"]
        if destination not in balances:
            raise ValidationError("UNKNOWN_ACCOUNT", "internal payee is absent from config.accounts")
        if destination == source:
            _invalid("counterparty.account_id", "must be another account for an internal transfer")


_ENVELOPE_KEYS = ("session_id", "seq", "type", "ts", "received_at")
_MERCHANT_KEYS = ("id", "category", "country")
_COUNTERPARTY_KEYS = ("account_id", "bank", "name", "first_seen")


def _project_ruleset(ruleset):
    default = ruleset["default"]
    return {
        "version": ruleset["version"],
        "default": {"decision": default["decision"], "reason": default["reason"]},
        "rules": [
            {"id": r["id"], "priority": r["priority"], "enabled": r["enabled"], "text": r["text"]}
            for r in ruleset["rules"]
        ],
    }


def _project_config(config):
    return {
        "night_start": config["night_start"],
        "night_end": config["night_end"],
        "hold_capacity_per_hour": config["hold_capacity_per_hour"],
        "gap_timeout_ms": config["gap_timeout_ms"],
        "accounts": [
            {"account_id": a["account_id"], "customer_id": a["customer_id"], "balance": a["balance"]}
            for a in config["accounts"]
        ],
        "rules": _project_ruleset(config["rules"]),
    }


def project_event(event):
    """Return a copy containing only documented fields for event['type'] (PS §7.2)."""
    kind = event["type"]
    clean = {k: event[k] for k in _ENVELOPE_KEYS}
    for k in _EVENT_FIELDS[kind]:
        val = event[k]
        if k == "customer":
            val = {ck: val[ck] for ck in _CUSTOMER}
        elif k == "counterparty":
            val = {ck: val[ck] for ck in _COUNTERPARTY_KEYS}
        elif k == "beneficiary":
            val = {ck: val[ck] for ck in _PAYEE}
        elif k == "merchant":
            val = {ck: val[ck] for ck in _MERCHANT_KEYS}
        elif k == "config":
            val = _project_config(val)
        elif k == "rules":
            val = _project_ruleset(val)
        clean[k] = val
    if kind in ("TRANSFER", "MFS_CASHOUT") and "memo" in event:
        clean["memo"] = event["memo"]
    return clean
