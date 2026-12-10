import unittest
from datetime import datetime, timedelta

from nightwatch.features import BUILTIN_NAMES, FEATURE_NAMES, History


END = datetime.fromisoformat("2026-12-11T00:02:00+06:00")


def event(kind, seconds_ago=0, **fields):
    """Produce only the fields used by this history calculation."""
    result = {
        "type": kind,
        "ts": (END - timedelta(seconds=seconds_ago)).isoformat(),
        "customer": {"id": "C", "home_geo": "Dhaka", "avg_monthly_out": 300},
    }
    result.update(fields)
    return result


def transfer(seconds_ago=0, account="A", amount=100, **fields):
    base = dict(account_id=account, amount=amount, device_id="D", geo="Dhaka",
                counterparty={"account_id": "P", "first_seen": None})
    base.update(fields)
    return event("TRANSFER", seconds_ago, **base)


class FactTests(unittest.TestCase):
    def setUp(self):
        self.history = History()

    def check(self, current, expected, balance=0, fraud_payees=()):
        actual = self.history.resolve(expected.keys(), current, balance, fraud_payees)
        self.assertEqual(actual, expected)
        for key, value in expected.items():
            with self.subTest(key=key):
                self.assertIs(type(actual[key]), type(value))

    def check_features(self, current, **expected):
        self.check(current, {"f." + key: value for key, value in expected.items()})

    def test_account_windows_and_filters(self):
        for past in (
            transfer(90 * 60 + 1, amount=99999),
            transfer(90 * 60, amount=20000),
            transfer(60 * 60, amount=10001, counterparty={"account_id": "P", "first_seen": "2026-12-10"}),
            transfer(45 * 60, account="B", amount=40),
            transfer(30 * 60, amount=20, memo="previous transfer"),
            event("BILL_PAY", 20 * 60, account_id="A", amount=30),
            event("MFS_CASHOUT", 10 * 60, account_id="A", agent_id="Z", amount=50),
            event("MFS_CASHOUT", 9 * 60, account_id="A", agent_id="Z", amount=5),
        ):
            self.history.record(past)
        self.check_features(
            transfer(amount=12),
            agents_90m=1, bills_20m=1, cash_count_60m=2, cash_max_45m=50,
            cashouts_10m=2, cp_senders_30m=1, cust_amt_60m=10061, dev_big_60m=1,
            dev_people_60m=1, out_cnt_60m=5, out_count_10m=2, out_count_15m=2,
            out_count_20m=3, out_count_25m=3, out_count_30m=4, out_sum_15m=55,
            out_sum_30m=105, out_sum_30m_inc=117, out_sum_60m=10106, out_sum_90m=30106,
            out_new_sum_90m=20020, payers_60m=2, senders_15m=1, senders_to_cp_60m=2,
            tr_max_60m=10001, last_memo="previous transfer", last_out_memo=None, mins_since_out=9,
        )
        self.check_features(transfer(account="new"), payers_60m=2, senders_15m=1,
                            cp_senders_30m=2, senders_to_cp_60m=3, out_sum_30m_inc=100)
        cash = event("MFS_CASHOUT", account_id="A", agent_id="Y", amount=70)
        self.check_features(cash, agents_90m=2, cash_max_45m=50, cashouts_10m=2)

    def test_card_windows_and_running_maxima(self):
        def card(seconds, amount, card_id="card"):
            return event("CARD_TXN", seconds, card_id=card_id, account_id="A", amount=amount)
        for past in (card(7201, 999), card(7200, 890), card(1800, 100), card(900, 80),
                     card(600, 100), card(350, 101), card(300, 1), card(299, 2000, "other")):
            self.history.record(past)
        self.check_features(card(0, 10), card_30m=5, card_cnt_5m=1, card_count_10m=3,
                            card_max_120m=890, card_max_30m=101, card_txn_15m=4, small_card_10m=2)
        self.check_features(card(-1, 230), card_max_120m=230, card_max_30m=101, card_count_10m=2)
        self.check_features(transfer(), card_max_30m=None, card_30m=None, small_card_10m=None)

    def test_devices_and_customer_history(self):
        for past in (
            event("LOGIN", 3601, device_id="old", success=False),
            event("LOGIN", 3600, device_id="D", success=False),
            event("LOGIN", 2700, device_id="F", success=False),
            event("LOGIN", 1800, device_id="D", success=False),
            event("LOGIN", 1500, device_id="D", success=False),
            event("LOGIN", 1200, device_id="D", success=False),
            event("LOGIN", 1199, device_id="D", success=True),
            event("DEVICE_CHANGE", 119, new_device_id="next"),
            event("SIM_SWAP", 118),
            event("PASSWORD_RESET", 61, method="sms"),
            event("LOGIN", 20, device_id="D", success=False, customer={"id": "other"}),
        ):
            self.history.record(past)
        self.check_features(transfer(), devices_60m=2, failed_25m=2, failed_logins_20m=1,
                            failed_logins_30m=3, failed_logins_45m=4, failed_logins_60m=5,
                            dev_fail_30m=4, dev_people_60m=2, mins_since_device_change=1,
                            mins_since_fail=20, mins_since_login=19, mins_since_reset=1,
                            mins_since_sim_swap=1, last_reset_method="sms", new_device="next")

    def test_eight_builtins_at_dhaka_midnight(self):
        for age, customer, payee in ((126, "C", "P"), (111, "other", "P"), (10, "C", "Q")):
            self.history.record(event("BENEFICIARY_ADD", age, customer={"id": customer},
                                      beneficiary={"account_id": payee}))
        current = transfer(amount=200, counterparty={"account_id": "P", "first_seen": "2026-12-10"})
        expected = {
            "account.balance": 456, "txn.hour": 0, "txn.geo_is_home": True,
            "txn.amount_pct_of_monthly_avg": 66, "counterparty.is_new": False,
            "counterparty.first_seen_days": 1, "counterparty.confirmed_fraud": True,
            "counterparty.mins_since_beneficiary_add": 2,
        }
        self.assertEqual(BUILTIN_NAMES, set(expected))
        self.check(current, expected, 456, {"P"})
        current["customer"]["avg_monthly_out"] = 0
        current["counterparty"] = {"account_id": "R", "first_seen": None}
        self.check(current, {"txn.amount_pct_of_monthly_avg": 20000, "counterparty.is_new": True,
                             "counterparty.mins_since_beneficiary_add": None,
                             "counterparty.first_seen_days": None, "counterparty.confirmed_fraud": False})
        self.check(event("CARD_TXN", amount=100), {"txn.geo_is_home": None, "counterparty.is_new": None})
        self.check(event("SALARY_CREDIT", amount=500), dict.fromkeys(BUILTIN_NAMES))

    def test_missing_empty_and_unsupported(self):
        self.assertEqual(len(FEATURE_NAMES), 49)
        self.check_features(transfer(), tr_max_60m=None, out_count_20m=0, card_txn_15m=None,
                            last_memo=None, out_count_22m=None, mins_since_login=None)
        self.history.record(transfer(5, memo=""))
        self.check_features(transfer(), last_memo="", last_out_memo="")
        self.history.record(transfer(3, memo=None))
        self.check_features(transfer(), last_memo=None, last_out_memo=None)
        current = transfer(memo="", labels=["abc"])
        self.check(current, {"event.customer.id": "C", "event.memo": "", "event.labels.0": None,
                             "event.merchant.country": None, "custom_score": None})


if __name__ == "__main__":
    unittest.main()
