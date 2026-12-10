"""A local parser for the risk desk's comparison, grouping and outcome conventions."""

import json
import re

from .rules import Group, Leaf, Rule
from .vocabulary import ENUMS, WINDOW, resolve_name

# Protect open text before interpreting any punctuation, words or case.
QUOTED = re.compile(r'"(?:\\.|[^"\\])*"')
ENUM_PATTERN = "|".join(re.escape(k) for k in sorted(ENUMS, key=len, reverse=True))
VALUE = rf"(?:\bqv\d+\b|(?:{ENUM_PATTERN})(?![\w-])|\b(?:true|false|null)\b|(?<!\w)-?\d+(?!\w))"
TYPED = rf"(?:(?:the )?(?:number|string|boolean|integer|value) |(?:a|an) )?({VALUE})"
LIST_OP = r"(contains any(?: of)?|is (?:not one|none|one) of)"
LIST = re.compile(rf"\b{LIST_OP}(?: (?:these|those|values|words|strings|the following))*"
                  rf"(?:,?\s*ignoring case)?\s*[:;,]?\s*(?:an? empty list(?: of (?:values|words|strings))?"
                  rf"(?:,? which is (?:always|never) (?:true|false))?|"
                  rf"{TYPED}(?:(?:\s*,\s*(?:(?:or|and)\s+)?|\s+(?:or|and)\s+){TYPED})*)")
EMPTY_GROUP = re.compile(r"\b(all|any)(?: one)? of an empty (?:list|group) of conditions"
                         r"(?: (?:are|is) met)?(?:,? which is (?:always|never) (?:true|false))?")
REASONS = {"account takeover": "ACCOUNT_TAKEOVER", "mule activity": "MULE_ACTIVITY",
           "social engineering scam": "SOCIAL_ENGINEERING_SCAM", "card testing": "CARD_TESTING",
           "dormant reactivation": "DORMANT_REACTIVATION", "no fraud reason": "NONE"}
ACTION = re.compile(r"\b(approve|hold|decline) (?:it|the (?:payment|transaction|transfer))\b")
STOP = re.compile(r"\b(?:(?P<stop>don't|do not) check any further rules|keep checking the rest)\b")
TRAILING_STOP = re.compile(
    r"(?:[.;,]\s*)?(?:once (?:that|it|this) matches,\s*|"
    r"(?:if|when) (?:it|this|that) matches,\s*|and\s+)?" + STOP.pattern + r"\s*[.!]?\s*$"
)
CONNECTOR = re.compile(r"\s*(,\s*(?:and\b|or\b)?|;|\band\b|\bor\b)\s*")
GROUP_PREFIX = re.compile(r"^(both|either|all of these|any one of these|any of these|all the following|any of the following|"
                          r"(?:two|three|four|five|\d+) (?:things|conditions)(?: come together| hold| are met)?)\b\s*:?\s*")


def literal(token, quotes):
    if token.startswith("qv"):
        return quotes[int(token[2:])]
    if token in ENUMS:
        return ENUMS[token]
    if token in ("true", "false", "null"):
        return {"true": True, "false": False, "null": None}[token]
    return int(token)


def prepare(phrase, quotes):
    """Replace lexical uses of 'and', 'or' and commas before parsing groups."""
    lists = []

    def save_list(match):
        op = match.group(1)
        tail = match.group()[len(op):]
        items = [literal(m.group(), quotes) for m in re.finditer(VALUE, tail)]
        if "empty list" in tail:
            items = []
        key = "contains_any" if op.startswith("contains") else ("in" if op == "is one of" else "not_in")
        if key == "contains_any" and not all(isinstance(v, str) for v in items):
            raise ValueError("contains_any requires strings")
        lists.append((key, items))
        return " listvalue" + str(len(lists) - 1)

    phrase = LIST.sub(save_list, phrase)
    phrase = EMPTY_GROUP.sub(lambda m: "emptygroup" + m[1], phrase)
    phrase = re.sub(r"(?:outgoing payments?\s*)?\(?(?:a )?transfers?,\s*(?:an? )?mfs cash[ -]outs?,\s*"
                    r"(?:a )?card payments?\s*(?:,?\s*or|,?\s*and)\s*(?:a )?bill payments?\)?", "outgoing payments", phrase)
    phrase = re.sub(r"(transfers?|logins?|mfs cash-outs?) (?:or|and) (logins?|transfers?|mfs cash-outs?)", r"\1 / \2", phrase)
    phrase = re.sub(r"\b(logged in|(?:made|sent) transfers?) (?:or|and) (logged in|(?:made|sent) transfers?)\b",
                    r"\1 / \2", phrase)
    phrase = re.sub(r"\bon top of both of (?:those|these)\b", "", phrase)
    phrase = re.sub(r"\b(?:or more|or less|or older|or null)\b", lambda m: m[0].replace(" ", "_"), phrase)
    phrase = re.sub(r"\bcity or district\b", "city/district", phrase)
    phrase = re.sub(r",\s*(?=(?:including|excluding|counting|without counting|not counting)\b)", " ", phrase)
    phrase = re.sub(r"(?:,?\s+and|,)\s+(?:with )?(?=(?:the current|this) (?:event|one|payment) (?:also |does |counts))", " ", phrase)
    phrase = re.sub(r",\s*(?=(?:is|are|was|were|equals?|contains|has|totals?)\b)", " ", phrase)
    phrase = re.sub(r"\s+", " ", phrase).strip(" ,.;:")
    return phrase, lists


def comparison(phrase, fact, quotes, lists):
    found = re.search(r"\blistvalue(\d+)\b", phrase)
    if found:
        return lists[int(found[1])]
    # Window sizes and the two fixed filters are part of a feature's name.
    operand = WINDOW.sub(" window ", phrase)
    if fact in ("f.dev_big_60m", "f.small_card_10m"):
        operand = re.sub(r"(?:amount|payments?|charges?) (?:is |of |was |were )?(?:at least 10000|at most 100|"
                         r"no more than 100|10000 (?:taka )?or more|100 (?:taka )?or less)\b", " filtered ", operand)
    if fact == "f.out_new_sum_90m":
        operand = re.sub(r"(?:whose|where|with) [^,]*?(?:missing or null|never paid before)", "", operand)
    if re.search(r"\bis missing(?: or null)?\b", operand):
        return "is_missing", None
    if fact == "event.customer.age_band" and re.search(r"60 or (?:more|older)", operand):
        return "eq", "60+"
    # Try explicit comparisons before implied enum or boolean equality.
    prefixes = (
        ("neq", r"(?:is )?not equal to|(?:is )?something other than"),
        ("lte", r"no more than|at most"), ("gte", r"at least|no less than"),
        ("gt", r"more than|greater than"), ("lt", r"less than|fewer than"),
    )
    for op, pattern in prefixes:
        matches = list(re.finditer(rf"\b(?:{pattern})\s+{TYPED}", operand))
        if matches:
            return op, literal(matches[-1][1], quotes)
    suffix = re.search(r"(?<!\w)(-?\d+)(?:\s+(?:whole |full )?(?:minutes?|days?|taka|times?|payments?))?"
                       r"(?: ago)?\s+or (more|less)\b", operand)
    if suffix:
        return ("gte" if suffix[2] == "more" else "lte"), int(suffix[1])
    explicit = re.search(rf"\b(?:equals?|is equal to|is exactly)\s+{TYPED}", operand)
    if explicit:
        return "eq", literal(explicit[1], quotes)
    if fact in ("counterparty.is_new", "counterparty.confirmed_fraud", "txn.geo_is_home"):
        truth = re.search(rf"\b(?:is|was)\s+{TYPED}\s*$", operand)
        if truth:
            return "eq", literal(truth[1], quotes)
        return "eq", True
    equality = re.search(rf"\b(?:is|was|are|of|by)\s+{TYPED}", operand)
    if equality:
        return "eq", literal(equality[1], quotes)
    quoted = re.search(r"\bqv\d+\b", operand)
    if quoted:
        return "eq", literal(quoted[0], quotes)
    for word, enum in sorted(ENUMS.items(), key=lambda x: len(x[0]), reverse=True):
        if re.search(rf"(?<!\w){re.escape(word)}s?(?!\w)", operand):
            if fact in ("event.type", "event.rail", "event.customer.segment", "event.customer.age_band", "event.entry_mode", "event.verdict"):
                return "eq", enum
    exact = re.search(r"(?<!\w)-?\d+(?!\w)", operand)
    if exact:
        return "eq", int(exact[0])
    raise ValueError("no comparison in rule condition")


class ConditionParser:
    def __init__(self, phrase, quotes):
        condition, self.lists = prepare(phrase, quotes)
        # Split explicit openers as tokens even after a NOT, which scopes over
        # the entire following group. Words inside lexical nouns stay intact.
        self.parts = []
        for part in CONNECTOR.split(condition):
            token = part.strip()
            if not token:
                continue
            if CONNECTOR.fullmatch(token):
                self.parts.append(token)
                continue
            while token:
                neg = re.match(r"(?:it (?:is|was) not the case that|it's not the case that)\s+", token)
                if neg:
                    self.parts.append("NOT")
                    token = token[neg.end():]
                    continue
                prefix = GROUP_PREFIX.match(token)
                if not prefix:
                    self.parts.append(token)
                    break
                self.parts.append(("GROUP", prefix[1]))
                token = token[prefix.end():]
        self.quotes = quotes
        self.pos = 0

    def take(self):
        if self.pos >= len(self.parts):
            raise ValueError("incomplete group")
        self.pos += 1
        return self.parts[self.pos - 1]

    def separator(self):
        if self.pos == len(self.parts):
            return None
        item = self.parts[self.pos]
        if not isinstance(item, str) or not CONNECTOR.fullmatch(item):
            raise ValueError("expected condition separator")
        return "or" if "or" in item else "and" if "and" in item else ","

    def atom(self):
        token = self.take()
        if token == "NOT":
            return Group("not", (self.atom(),))
        if isinstance(token, tuple):
            name = token[1]
            kind = "any" if name.startswith(("either", "any")) else "all"
            length = {"either": 2, "both": 2, "two": 2, "three": 3, "four": 4, "five": 5}.get(name.split()[0])
            if name.split()[0].isdigit():
                length = int(name.split()[0])
            children = [self.atom()]
            while length is None or len(children) < length:
                sep = self.separator()
                if sep is None or (length is None and sep not in (",", "or" if kind == "any" else "and")):
                    break
                self.take()
                children.append(self.atom())
                if length is None and sep != ",":
                    break
            if length is not None and len(children) != length:
                raise ValueError("incomplete spoken list")
            return Group(kind, tuple(children))
        if token in ("emptygroupall", "emptygroupany"):
            return Group(token[len("emptygroup"):], ())
        if CONNECTOR.fullmatch(token):
            raise ValueError("empty condition")
        token = token.replace("or_", "or ")
        fact = resolve_name(token)
        op, value = comparison(token, fact, self.quotes, self.lists)
        return Leaf(fact, op, value)

    def parse(self):
        terms = [self.atom()]
        kind = None
        while self.pos < len(self.parts):
            separator = self.separator()
            self.take()
            if separator != ",":
                next_kind = "any" if separator == "or" else "all"
                if kind and kind != next_kind:
                    raise ValueError("ambiguous condition group")
                kind = next_kind
            terms.append(self.atom())
        return terms[0] if len(terms) == 1 else Group(kind or "all", tuple(terms))


def parse_rule(rule_id, text):
    quotes = []

    def save_quote(match):
        quotes.append(json.loads(match[0]))
        return f"qv{len(quotes) - 1}"

    text = QUOTED.sub(save_quote, text).replace("’", "'").lower().strip()
    if '"' in text:
        raise ValueError("unterminated quoted value")
    action = ACTION.search(text)
    stop = STOP.search(text)
    if not action or not stop:
        raise ValueError("missing decision or stop instruction")
    # A trailing stop sentence and its introductory words are outcome metadata.
    text = TRAILING_STOP.sub("", text).strip()
    action = ACTION.search(text)
    if not action:
        raise ValueError("missing decision")
    if text[:action.start()].strip(" ,.;") in ("", "then"):
        boundary = re.search(r"\b(?:when|if|provided that)\b", text[action.end():])
        if not boundary:
            raise ValueError("missing condition")
        cut = action.end() + boundary.start()
        outcome = text[:cut]
        condition = text[action.end() + boundary.end():]
    else:
        condition = re.sub(r"^(?:if|when|whenever)\s+", "", text[:action.start()])
        condition = re.sub(r"(?:,?\s*then|,\s*and)\s*$", "", condition)
        outcome = text[action.start():]
    reason = next((code for word, code in REASONS.items() if word in outcome), None)
    if reason is None:
        raise ValueError("missing outcome reason")
    when = ConditionParser(condition, quotes).parse()
    return Rule(rule_id, when, action[1].upper(), reason, "freeze the account" in outcome, bool(stop["stop"]))
