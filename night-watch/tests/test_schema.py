import copy
import unittest

from nightwatch.schema import ValidationError, validate, validate_accounts


STAMP = "2026-12-10T23:30:00+06:00"
CUSTOMER = {
    "id": "C-1", "segment": "EXPAT_FAMILY", "age_band": "60+", "home_geo": "Dhaka",
    "account_age_days": 400, "last_active_days": 5, "avg_monthly_out": 0,
}
RULES = {
    "version": "new", "default": {"decision": "APPROVE", "reason": "NONE"},
    "rules": [{"id": "R", "priority": -3, "enabled": True, "text": "Some English."}],
}
MONEY = {"customer": CUSTOMER, "account_id": "A-1", "amount": 1}
PAYEE = {"account_id": "X-2", "name": "নাম", "bank": "Another bank"}
CONFIG = {
    "night_start": STAMP, "night_end": "2026-12-11T02:00:00+06:00",
    "hold_capacity_per_hour": 0, "gap_timeout_ms": 1500,
    "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}],
    "rules": RULES,
}
BODIES = {
    "SESSION_START": {"config": CONFIG},
    "SESSION_END": {},
    "ANALYST_VERDICT": {"ref_seq": 100, "verdict": "LEGIT"},
    "RULES_UPDATE": {"rules": RULES},
    "TRANSFER": {
        **MONEY, "counterparty": {**PAYEE, "first_seen": None},
        "geo": "Dhaka", "device_id": "D-1", "rail": "RTGS",
    },
    "MFS_CASHOUT": {**MONEY, "geo": "Dhaka", "agent_id": "agent"},
    "CARD_TXN": {
        **MONEY, "card_id": "card", "entry_mode": "ONLINE",
        "merchant": {"id": "M", "category": "GROCERY", "country": "BD"},
    },
    "BILL_PAY": {**MONEY, "biller_category": ""},
    "SALARY_CREDIT": {**MONEY, "source": "employer"},
    "REMITTANCE_IN": {**MONEY, "source_country": "BD"},
    "LOGIN": {"customer": CUSTOMER, "success": False, "geo": "", "device_id": "D"},
    "PASSWORD_RESET": {"customer": CUSTOMER, "device_id": "D", "method": "unlisted_method"},
    "SIM_SWAP": {"customer": CUSTOMER},
    "DEVICE_CHANGE": {"customer": CUSTOMER, "old_device_id": "D", "new_device_id": "D2"},
    "BENEFICIARY_ADD": {"customer": CUSTOMER, "beneficiary": PAYEE},
}


def make_event(kind):
    return {
        "session_id": "night1", "seq": 1 if kind == "SESSION_START" else 2,
        "ts": STAMP, "received_at": STAMP, "type": kind, **copy.deepcopy(BODIES[kind]),
    }


class SchemaTests(unittest.TestCase):
    def assert_code(self, expected, fn, *args):
        with self.assertRaises(ValidationError) as raised:
            fn(*args)
        self.assertEqual(raised.exception.code, expected)
        self.assertTrue(str(raised.exception))

    def test_all_declared_types_and_every_required_top_level_field(self):
        for kind in BODIES:
            event = make_event(kind)
            with self.subTest(kind=kind):
                self.assertEqual(validate(event), event)
            for field in event:
                with self.subTest(kind=kind, field=field):
                    absent = event.copy()
                    del absent[field]
                    self.assert_code("MISSING_FIELD", validate, absent)
                    self.assert_code("MISSING_FIELD", validate, {**event, field: None})

    def test_block_fields_and_null_exception(self):
        for kind, block in (
            ("SIM_SWAP", "customer"), ("CARD_TXN", "merchant"),
            ("TRANSFER", "counterparty"), ("BENEFICIARY_ADD", "beneficiary"),
        ):
            for key in make_event(kind)[block]:
                event = make_event(kind)
                del event[block][key]
                with self.subTest(kind=kind, block=block, key=key):
                    self.assert_code("MISSING_FIELD", validate, event)
                    event[block][key] = None
                    if key == "first_seen":
                        validate(event)
                    else:
                        self.assert_code("MISSING_FIELD", validate, event)

    def test_dates_require_exact_format_and_calendar_validity(self):
        event = make_event("TRANSFER")
        for bad in ["2026-12-10T23:30:00Z", "2026-12-10T23:30:00.0+06:00",
                    "2026-02-29T02:00:00+06:00", "20261210T233000+0600", "now"]:
            with self.subTest(bad=bad):
                self.assert_code("INVALID_FIELD", validate, {**event, "ts": bad})
        self.assert_code("INVALID_FIELD", validate, {**event, "received_at": "2026-12-10T22:00:00+06:00"})
        for bad in ["yesterday", "2023-02-29", "20260101", False, []]:
            with self.subTest(bad=bad):
                event["counterparty"]["first_seen"] = bad
                self.assert_code("INVALID_FIELD", validate, event)
        event["counterparty"]["first_seen"] = "2024-02-29"
        validate(event)

    def test_wrong_types_unknown_types_and_numeric_ranges(self):
        for body in [[], 0, None, "hello"]:
            self.assert_code("MALFORMED_JSON", validate, body)
        event = make_event("TRANSFER")
        self.assert_code("UNKNOWN_TYPE", validate, {**event, "type": "transfer"})
        for field, bad in [
            ("type", []), ("seq", 0), ("seq", True), ("amount", True), ("amount", 1.0),
            ("amount", 0), ("amount", -5), ("amount", "1"), ("rail", "rtgs"), ("memo", {}),
        ]:
            with self.subTest(field=field, bad=bad):
                self.assert_code("INVALID_FIELD", validate, {**event, field: bad})
        validate({**event, "amount": 2**63, "memo": ""})
        validate({**event, "memo": None})

    def test_metadata_extras_and_free_text(self):
        event = make_event("SESSION_END")
        event.update(customer=None, amount=[], memo={}, any_other_key=False)
        original = copy.deepcopy(event)
        validate(event)
        self.assertEqual(event, original)
        update = make_event("RULES_UPDATE")
        # The compiler handles the contents of well-typed English, including failures.
        update["rules"]["rules"][0]["text"] = ""
        validate(update)
        for field, bad in [("priority", False), ("enabled", 0), ("text", []), ("id", 4)]:
            event = copy.deepcopy(update)
            event["rules"]["rules"][0][field] = bad
            with self.subTest(field=field):
                self.assert_code("INVALID_FIELD", validate, event)
        start = make_event("SESSION_START")
        del start["config"]["accounts"][0]["customer_id"]
        self.assert_code("MISSING_FIELD", validate, start)

    def test_session_specific_accounts_and_external_payees(self):
        transfer = make_event("TRANSFER")
        balances = {"A-1": 100, "A-2": 0}
        owners = {"A-1": "C-1", "A-2": "C-2"}
        validate_accounts(transfer, balances, owners)
        self.assert_code("UNKNOWN_ACCOUNT", validate_accounts, transfer, {})
        self.assert_code("INVALID_FIELD", validate_accounts, {**transfer, "account_id": "A-2"}, balances, owners)
        transfer["rail"] = "INTERNAL"
        self.assert_code("UNKNOWN_ACCOUNT", validate_accounts, transfer, balances, owners)
        transfer["counterparty"]["account_id"] = "A-2"
        validate_accounts(transfer, balances, owners)
        # A present zero balance does not make a source account unknown.
        validate_accounts({**make_event("SALARY_CREDIT"), "account_id": "A-2"}, balances)
        # Customer identifiers on non-money events never go through the money account check.
        validate_accounts(make_event("BENEFICIARY_ADD"), {})

    def test_invalid_enums_and_configuration(self):
        for kind, path, value in [
            ("LOGIN", ["success"], 1),
            ("SIM_SWAP", ["customer", "segment"], "VIP"),
            ("DEVICE_CHANGE", ["customer", "age_band"], 60),
            ("CARD_TXN", ["entry_mode"], "ATM"),
            ("ANALYST_VERDICT", ["verdict"], "PENDING"),
            ("SESSION_START", ["config", "accounts"], {}),
            ("SESSION_START", ["config", "accounts", 0, "balance"], False),
            ("SESSION_START", ["config", "hold_capacity_per_hour"], -1),
            ("RULES_UPDATE", ["rules", "default", "decision"], "ACK"),
            ("RULES_UPDATE", ["rules", "default", "reason"], "ACCOUNT_FROZEN"),
        ]:
            event = make_event(kind)
            node = event
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = value
            with self.subTest(kind=kind, path=path):
                self.assert_code("INVALID_FIELD", validate, event)


if __name__ == "__main__":
    unittest.main()
