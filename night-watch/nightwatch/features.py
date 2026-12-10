"""The published fact catalog and one night of sequence-ordered history."""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

DHAKA = timezone(timedelta(hours=6))
OUTGOING = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
ACCOUNT = "account_id"
CUSTOMER = "customer.id"
PAYEE = "counterparty.account_id"


def field(event, path):
    """Resolve a dotted object path. Arrays have no addressable elements."""
    value = event
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


@dataclass(frozen=True)
class Window:
    name: str
    minutes: int
    types: tuple
    key: str
    operation: str = "count"
    value: str = "amount"
    include_current: bool = False
    predicate: str = ""


TRANSFER = ("TRANSFER",)
CASH = ("MFS_CASHOUT",)
CARD = ("CARD_TXN",)
LOGIN = ("LOGIN",)
WINDOWS = (
    Window("agents_90m", 90, CASH, ACCOUNT, "distinct", "agent_id", True),
    Window("bills_20m", 20, ("BILL_PAY",), ACCOUNT),
    Window("card_30m", 30, CARD, "card_id"),
    Window("card_cnt_5m", 5, CARD, "card_id"),
    Window("card_count_10m", 10, CARD, "card_id"),
    Window("card_max_120m", 120, CARD, "card_id", "max", include_current=True),
    Window("card_max_30m", 30, CARD, "card_id", "max"),
    Window("card_txn_15m", 15, CARD, "card_id"),
    Window("cash_count_60m", 60, CASH, CUSTOMER),
    Window("cash_max_45m", 45, CASH, ACCOUNT, "max"),
    Window("cashouts_10m", 10, CASH, ACCOUNT),
    Window("cp_senders_30m", 30, TRANSFER, PAYEE, "distinct", ACCOUNT, True),
    Window("cust_amt_60m", 60, ("TRANSFER", "LOGIN"), CUSTOMER, "sum"),
    Window("dev_big_60m", 60, ("TRANSFER", "MFS_CASHOUT"), "device_id", predicate="big"),
    Window("dev_fail_30m", 30, LOGIN, "device_id", predicate="failure"),
    Window("dev_people_60m", 60, ("LOGIN", "TRANSFER"), "device_id", "distinct", CUSTOMER),
    Window("devices_60m", 60, LOGIN, CUSTOMER, "distinct", "device_id"),
    Window("failed_25m", 25, LOGIN, CUSTOMER, predicate="failure"),
    *(Window(f"failed_logins_{n}m", n, LOGIN, CUSTOMER, predicate="failure")
      for n in (20, 30, 45, 60)),
    Window("out_cnt_60m", 60, OUTGOING, ACCOUNT),
    *(Window(f"out_count_{n}m", n, OUTGOING, ACCOUNT) for n in (10, 15, 20, 25, 30)),
    Window("out_new_sum_90m", 90, TRANSFER, ACCOUNT, "sum", predicate="new_payee"),
    Window("out_sum_30m_inc", 30, OUTGOING, ACCOUNT, "sum", include_current=True),
    *(Window(f"out_sum_{n}m", n, OUTGOING, ACCOUNT, "sum") for n in (15, 30, 60, 90)),
    Window("payers_60m", 60, TRANSFER, PAYEE, "distinct", ACCOUNT),
    Window("senders_15m", 15, TRANSFER, PAYEE, "distinct", ACCOUNT, True),
    Window("senders_to_cp_60m", 60, TRANSFER, PAYEE, "distinct", ACCOUNT, True),
    Window("small_card_10m", 10, CARD, "card_id", predicate="small"),
    Window("tr_max_60m", 60, TRANSFER, ACCOUNT, "max"),
)


@dataclass(frozen=True)
class Latest:
    name: str
    types: tuple
    key: str
    value: str = ""  # An empty value selects elapsed minutes.
    predicate: str = ""


LATEST = (
    Latest("last_memo", TRANSFER, ACCOUNT, "memo"),
    Latest("last_out_memo", ("TRANSFER", "MFS_CASHOUT"), ACCOUNT, "memo"),
    Latest("last_reset_method", ("PASSWORD_RESET",), CUSTOMER, "method"),
    Latest("mins_since_device_change", ("DEVICE_CHANGE",), CUSTOMER),
    Latest("mins_since_fail", LOGIN, CUSTOMER, predicate="failure"),
    Latest("mins_since_login", LOGIN, CUSTOMER, predicate="success"),
    Latest("mins_since_out", OUTGOING, ACCOUNT),
    Latest("mins_since_reset", ("PASSWORD_RESET",), CUSTOMER),
    Latest("mins_since_sim_swap", ("SIM_SWAP",), CUSTOMER),
    Latest("new_device", ("DEVICE_CHANGE",), CUSTOMER, "new_device_id"),
)

WINDOW_BY_NAME = {"f." + spec.name: spec for spec in WINDOWS}
LATEST_BY_NAME = {"f." + spec.name: spec for spec in LATEST}
FEATURE_NAMES = frozenset(WINDOW_BY_NAME) | frozenset(LATEST_BY_NAME)
BUILTIN_NAMES = frozenset((
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
))


def by_type(specs):
    result = defaultdict(list)
    for spec in specs:
        for kind in spec.types:
            result[kind].append(spec)
    return result


WINDOWS_BY_TYPE = by_type(WINDOWS)
LATEST_BY_TYPE = by_type(LATEST)


def qualifies(predicate, event):
    if predicate == "failure":
        return event.get("success") is False
    if predicate == "success":
        return event.get("success") is True
    if predicate == "new_payee":
        return field(event, "counterparty.first_seen") is None
    if predicate in ("big", "small"):
        amount = event.get("amount")
        return type(amount) is int and (amount >= 10000 if predicate == "big" else amount <= 100)
    return True


def scalar_key(value):
    # Optional fields can be present even on other event types. Keep JSON
    # boolean and integer identities distinct if such a scalar is encountered.
    if type(value) in (str, bool, int, float):
        return (type(value), value)
    return None


def contribution(spec, event):
    if not qualifies(spec.predicate, event):
        return None
    if spec.operation == "count":
        return 1
    value = field(event, spec.value)
    if spec.operation == "distinct":
        return scalar_key(value)
    return value if type(value) is int else None


class RollingWindow:
    """Per-entity aggregate. Increasing event time permits inclusive FIFO eviction."""

    __slots__ = ("entries", "counts", "total", "operation")

    def __init__(self, operation):
        self.operation = operation
        self.entries = deque()
        self.total = 0
        self.counts = Counter() if operation == "distinct" else None

    def expire(self, lower):
        while self.entries and self.entries[0][0] < lower:
            _, value = self.entries.popleft()
            if self.operation == "distinct":
                self.counts[value] -= 1
                if not self.counts[value]:
                    del self.counts[value]
            elif self.operation != "max":
                self.total -= value

    def add(self, timestamp, value):
        if self.operation == "max":
            # An older, smaller maximum can never win a later window.
            while self.entries and self.entries[-1][1] <= value:
                self.entries.pop()
        elif self.operation == "distinct":
            self.counts[value] += 1
        else:
            self.total += value
        self.entries.append((timestamp, value))

    def result(self, current):
        if self.operation == "max":
            if not self.entries:
                return current
            previous = self.entries[0][1]
            return previous if current is None else max(current, previous)
        if self.operation == "distinct":
            return len(self.counts) + int(current is not None and current not in self.counts)
        return self.total + (current or 0)


class History:
    """Call resolve before recording the current accepted event exactly once."""

    def __init__(self):
        self.windows = {}
        self.latest = {}
        self.beneficiaries = {}

    def record(self, event):
        kind = event["type"]
        if kind not in WINDOWS_BY_TYPE and kind not in LATEST_BY_TYPE and kind != "BENEFICIARY_ADD":
            return
        now = int(datetime.fromisoformat(event["ts"]).timestamp())
        if kind == "BENEFICIARY_ADD":
            self.beneficiaries[field(event, CUSTOMER), field(event, "beneficiary.account_id")] = now
        for spec in LATEST_BY_TYPE.get(kind, ()):
            key = scalar_key(field(event, spec.key))
            if key is not None and qualifies(spec.predicate, event):
                self.latest[spec.name, key] = field(event, spec.value) if spec.value else now
        for spec in WINDOWS_BY_TYPE.get(kind, ()):
            key = scalar_key(field(event, spec.key))
            value = contribution(spec, event)
            if key is None or value is None:
                continue
            index = (spec.name, key)
            window = self.windows.get(index)
            if window is None:
                window = self.windows[index] = RollingWindow(spec.operation)
            window.expire(now - spec.minutes * 60)
            window.add(now, value)

    def _window_fact(self, spec, event, now):
        key = scalar_key(field(event, spec.key))
        if key is None:
            return None
        current = None
        if spec.include_current and event["type"] in spec.types:
            current = contribution(spec, event)
        window = self.windows.get((spec.name, key))
        if window is None:
            if spec.operation == "max":
                return current
            if spec.operation == "distinct":
                return int(current is not None)
            return current or 0
        window.expire(now - spec.minutes * 60)
        return window.result(current)

    def _builtin(self, name, event, moment, now, balance, fraud_payees):
        if event["type"] not in OUTGOING:
            return None
        if name == "account.balance":
            return balance
        if name == "txn.hour":
            return moment.hour
        if name == "txn.geo_is_home":
            geo = event.get("geo")
            return geo == field(event, "customer.home_geo") if geo is not None else None
        if name == "txn.amount_pct_of_monthly_avg":
            return event["amount"] * 100 // max(1, field(event, "customer.avg_monthly_out"))
        if event["type"] != "TRANSFER":
            return None
        payee = field(event, PAYEE)
        first_seen = field(event, "counterparty.first_seen")
        if name == "counterparty.is_new":
            return first_seen is None
        if name == "counterparty.first_seen_days":
            return (moment.date() - date.fromisoformat(first_seen)).days if first_seen else None
        if name == "counterparty.confirmed_fraud":
            return payee in fraud_payees
        added = self.beneficiaries.get((field(event, CUSTOMER), payee))
        return (now - added) // 60 if added is not None else None

    def resolve(self, names, event, balance, fraud_payees):
        moment = datetime.fromisoformat(event["ts"]).astimezone(DHAKA)
        now = int(moment.timestamp())
        result = {}
        for name in names:
            if name in WINDOW_BY_NAME:
                value = self._window_fact(WINDOW_BY_NAME[name], event, now)
            elif name in LATEST_BY_NAME:
                spec = LATEST_BY_NAME[name]
                value = self.latest.get((spec.name, scalar_key(field(event, spec.key))))
                if value is not None and not spec.value:
                    value = (now - value) // 60
            elif name in BUILTIN_NAMES:
                value = self._builtin(name, event, moment, now, balance, fraud_payees)
            elif name.startswith("event."):
                value = field(event, name[6:])
            else:
                value = None
            result[name] = value
        return result
