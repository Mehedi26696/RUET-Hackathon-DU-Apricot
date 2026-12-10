"""Link the desk's spoken noun phrases to the published keyword table."""

import re


EVENTS = {
    "login": "LOGIN", "device change": "DEVICE_CHANGE", "sim swap": "SIM_SWAP",
    "password reset": "PASSWORD_RESET", "beneficiary add": "BENEFICIARY_ADD",
    "transfer": "TRANSFER", "mfs cash-out": "MFS_CASHOUT", "cash-out": "MFS_CASHOUT",
    "card payment": "CARD_TXN", "bill payment": "BILL_PAY", "salary credit": "SALARY_CREDIT",
    "incoming remittance": "REMITTANCE_IN", "analyst verdict": "ANALYST_VERDICT",
}
SEGMENTS = {
    "student": "STUDENT", "salaried": "SALARIED", "business": "BUSINESS",
    "elderly": "ELDERLY", "expat family": "EXPAT_FAMILY", "expat_family": "EXPAT_FAMILY",
    "general": "GENERAL",
}
ENUMS = {
    **EVENTS, **SEGMENTS,
    **{k: k.upper() for k in ("npsb", "beftn", "rtgs", "internal", "online", "pos", "fraud", "legit")},
    "point of sale": "POS", "point-of-sale": "POS", "legitimate": "LEGIT",
    "internal transfer": "INTERNAL",
    **{k: k for k in ("18-25", "26-35", "36-45", "46-59", "60+")},
    "60 or more": "60+", "60 or older": "60+",
}

WINDOW = re.compile(
    r"(?:(?:in|during|within|over|across|for)\s+(?:the\s+)?(?:last\s+|past\s+|previous\s+|preceding\s+)?"
    r"|(?:last|past|previous|preceding|rolling)\s+)(\d+)[ -]minutes?\b"
    r"|\b(\d+)[ -]minutes?\s+(?:before|preceding|leading up to|window)\b"
)
MAX = r"\blargest\b|\bmaximum\b|\bhighest\b|\bbiggest\b"
SUM = r"\bsum\b|\btotal(?:l?ed)?\b|\bcombined\b|\baltogether\b|\badding up\b"
SMALL_PAYMENT = (r"(?:amount (?:is |was )?|(?:payments?|charges?) (?:of |worth )?|each (?:of )?)"
                 r"(?:no more than 100\b|at most 100\b|100 (?:taka )?or less)")
INC = r"\binclud(?:es?|ing)\s+(?:this|the current)|\b(?:this (?:one|payment|event)|current (?:one|payment|event)) (?:also )?counts|\bcounting (?:this|the current)"
EXC = r"\b(?:excluding|not counting|without counting|does not count|doesn't count)\b"
FAILED = r"\bfail(?:ed|ure|ures|s)?\b|\bunsuccessful\b|\b(?:unsuccessfully|unsuccessful)\b|success (?:is |equals )?false|didn.t (?:work|succeed)"
CASH = r"cash[ -]?outs?|cashed out"
CARD = r"card (?:payments?|transactions?|charges?)"


def rolling(phrase, minutes):
    """Select a particular feature, including its window and current-event variant."""
    def has(pattern):
        return bool(re.search(pattern, phrase))
    current = (not has(EXC)) and has(INC)
    by_customer = has(r"(?:same|this|by this|by the|of the same) customer") and not has(r"(?:same|this) account")
    by_account = has(r"(?:same|this|from this|from the same) account") and not has(r"(?:same|this) customer")
    if has(r"outgoing payments?|\boutgoing (?:transactions?|money)"):
        if by_customer:
            return None
        if has(SUM) and not has(r"(?:total|combined) (?:number|count)"):
            if current:
                return "out_sum_30m_inc" if minutes == 30 else None
            if minutes in (15, 30, 60, 90):
                return f"out_sum_{minutes}m"
        elif not current:
            if minutes == 60:
                return "out_cnt_60m"
            if minutes in (10, 15, 20, 25, 30):
                return f"out_count_{minutes}m"
        return None
    if has(CARD):
        if by_account or by_customer:
            return None
        if has(MAX):
            if (minutes, current) in ((30, False), (120, True)):
                return f"card_max_{minutes}m"
        elif not current:
            if has(SMALL_PAYMENT):
                return "small_card_10m" if minutes == 10 else None
            return {5: "card_cnt_5m", 10: "card_count_10m", 15: "card_txn_15m", 30: "card_30m"}.get(minutes)
        return None
    if has(r"\bagents?\b") and has(CASH):
        return "agents_90m" if minutes == 90 and current and not by_customer else None
    if has(r"sender|payer|sending accounts?|source accounts?|different accounts?|distinct accounts?|unique accounts?|different values of.*account|same payee account"):
        if minutes == 60:
            return "senders_to_cp_60m" if current else "payers_60m"
        if not current:
            return None
        return {15: "senders_15m", 30: "cp_senders_30m"}.get(minutes)
    if current:
        return None
    if has(r"distinct|different|unique"):
        if has(r"customers?|people") and has(r"(?:same|this|shared) device|using (?:a|the) device"):
            return "dev_people_60m" if minutes == 60 else None
        if has(r"devices?"):
            return "devices_60m" if minutes == 60 and not by_account else None
    if has(CASH) and has(r"transfer") and has(r"device"):
        return "dev_big_60m" if minutes == 60 and has(r"\b10000\b") else None
    if has(FAILED):
        if has(r"device"):
            return "dev_fail_30m" if minutes == 30 else None
        if by_account:
            return None
        if minutes == 25:
            return "failed_25m"
        if minutes in (20, 30, 45, 60):
            return f"failed_logins_{minutes}m"
        return None
    if has(r"bill payments?|bills? paid"):
        return "bills_20m" if minutes == 20 and not by_customer else None
    if has(CASH):
        if has(MAX):
            return "cash_max_45m" if minutes == 45 and not by_customer else None
        if has(r"customer") and not by_account:
            return "cash_count_60m" if minutes == 60 else None
        return "cashouts_10m" if minutes == 10 and not by_customer else None
    if has(r"transfer") and has(SUM):
        if has(r"log[ -]?ins?"):
            return "cust_amt_60m" if minutes == 60 and not by_account else None
        if has(r"new payee|new recipient|never paid|first paid|first.seen|first payment date"):
            return "out_new_sum_90m" if minutes == 90 and not by_customer else None
    if has(r"transfer") and has(MAX) and minutes == 60 and not by_customer:
        return "tr_max_60m"
    return None


# Specific multi-field and historical facts must win before current-event fields.
NAMES = (
    ("f.last_out_memo", r"(?=.*(?:last|latest|previous|most recent))(?=.*memo)(?=.*cash[ -]?out)"),
    ("f.last_memo", r"(?=.*(?:last|latest|previous|most recent))(?=.*memo)"),
    ("f.last_reset_method", r"(?=.*(?:last|latest|previous|most recent))(?=.*(?:method|how))(?=.*reset)"),
    ("f.new_device", r"(?=.*(?:last|latest|previous|most recent))(?=.*new device)"),
    ("counterparty.mins_since_beneficiary_add", r"(?=.*(?:minutes?|ago|since))(?=.*(?:beneficiary|saved (?:this|the) payee))"),
    ("f.mins_since_sim_swap", r"(?=.*(?:minutes?|ago|since))(?=.*\bsim\b)"),
    ("f.mins_since_reset", r"(?=.*(?:minutes?|ago|since))(?=.*(?:password|reset))"),
    ("f.mins_since_device_change", r"(?=.*(?:minutes?|ago|since))(?=.*device)(?=.*(?:chang|switch|mov))"),
    ("f.mins_since_fail", rf"(?=.*(?:minutes?|ago|since))(?=.*(?:{FAILED}))"),
    ("f.mins_since_login", r"(?=.*(?:minutes?|ago|since))(?=.*(?:log[ -]?in|logged in))"),
    ("f.mins_since_out", r"(?=.*(?:minutes?|ago|since))(?=.*outgoing)"),
    ("counterparty.first_seen_days", r"(?=.*days?)(?=.*(?:first paid|first seen|first payment))"),
    ("counterparty.confirmed_fraud", r"(?=.*(?:payee|recipient))(?=.*(?:fraudster|confirmed.*fraud|fraud.*confirmed|known fraud))"),
    ("counterparty.is_new", r"(?=.*(?:payee|recipient))(?=.*(?:\bnew\b|never paid|first[ -]time))"),
    ("txn.amount_pct_of_monthly_avg", r"(?:percent|percentage|proportion|%)"),
    ("account.balance", r"\bbalance\b|(?:could|can|available to) still spend|available (?:funds|to spend)|spendable"),
    ("txn.hour", r"(?:dhaka.*hour|hour.*dhaka|local hour|hour of (?:the )?day|local time)"),
    ("txn.geo_is_home", r"(?=.*(?:home|usual))(?=.*(?:matches|match|same|made (?:from|in)|from (?:their|the customer's)|exactly|at home|city is.*usual city))"),
    ("event.customer.last_active_days", r"last activ|prior activ|inactive|dormant for"),
    ("event.customer.account_age_days", r"account age|account.*(?:opened|days old)|days since.*open"),
    ("event.customer.avg_monthly_out", r"(?:average|usual|typical).*month|monthly (?:average|spend|outgoing)"),
    ("event.customer.home_geo", r"(?:usual|home) (?:city|district|location|geography)"),
    ("event.beneficiary.account_id", r"(?:beneficiary|saved payee).*account|account saved as"),
    ("event.beneficiary.bank", r"(?:beneficiary|saved payee).*bank"),
    ("event.beneficiary.name", r"(?:beneficiary|saved payee).*name"),
    ("event.counterparty.first_seen", r"first (?:paid|seen)|first payment date"),
    ("event.counterparty.bank", r"(?:payee|recipient).*bank|bank of (?:the|this) payee"),
    ("event.counterparty.name", r"(?:payee|recipient).*name|name of (?:the|this) payee"),
    ("event.counterparty.account_id", r"(?:payee|recipient).*account|account of (?:the|this) payee"),
    ("event.merchant.country", r"merchant.*country|country of (?:the|this) merchant"),
    ("event.source_country", r"source country|remittance.*(?:country|came from)|country.*remittance"),
    ("event.merchant.category", r"merchant.*(?:category|sells)|categor(?:y|ies) of (?:the|this) merchant"),
    ("event.merchant.id", r"merchant"),
    ("event.biller_category", r"biller|kind of bill|bill category"),
    ("event.entry_mode", r"entry mode|online|point[ -]of[ -]sale|\bpos\b|how the card was used"),
    ("event.customer.age_band", r"age (?:band|group)|\baged\b|years old|60 or (?:more|older)"),
    ("event.customer.segment", r"\bsegment\b|\b(?:student|salaried|business|elderly|expat[ _]family|general)\b"),
    ("event.rail", r"\brail\b|\b(?:rtgs|beftn|npsb|internal)\b"),
    ("event.memo", r"\bmemo\b|payment note"),
    ("event.amount", r"\bamount\b|\btaka\b|payment size"),
    ("event.success", r"whether.*(?:login|log in).*(?:worked|succeeded)|login success"),
    ("event.old_device_id", r"old device|device before"),
    ("event.new_device_id", r"new device|device after"),
    ("event.device_id", r"device"),
    ("event.card_id", r"card (?:used|id|number|identifier)"),
    ("event.agent_id", r"\bagent\b"),
    ("event.method", r"(?:password|reset).*method|how.*password.*reset"),
    ("event.source", r"salary.*source|who paid the salary|salary payer|employer"),
    ("event.ref_seq", r"sequence.*(?:earlier|verdict)|(?:earlier|referenced).*sequence"),
    ("event.verdict", r"\bverdict\b"),
    ("event.geo", r"\bgeo\b|location|city|district|place where|where (?:this|the)"),
    ("event.customer.id", r"customer(?:'s)? (?:id|identifier)"),
    ("event.account_id", r"(?:own|source|customer's) account|account (?:id|identifier)"),
    ("event.session_id", r"session (?:id|identifier)"),
    ("event.seq", r"sequence (?:number|of)"),
    ("event.received_at", r"(?:arrival|receipt) time|time .*received"),
    ("event.ts", r"event time|time .*happened"),
    ("event.type", r"(?:event|payment|transaction) (?:type|kind)|\b(?:transfer|card payment|bill payment|cash[ -]?out|login|remittance|salary credit|beneficiary add|device change|password reset|sim swap)\b"),
)


def resolve_name(phrase):
    window = WINDOW.search(phrase)
    if window:
        minutes = int(window.group(1) or window.group(2))
        feature = rolling(phrase, minutes)
        return "f." + feature if feature else "undefined"
    for name, pattern in NAMES:
        matches = re.match if pattern.startswith("(?=") else re.search
        if matches(pattern, phrase):
            return name
    return "undefined"
