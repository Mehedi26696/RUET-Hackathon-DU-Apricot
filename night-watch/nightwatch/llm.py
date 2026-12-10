"""Opt-in translation of rules the local compiler cannot read."""

import asyncio
import json
import os

import aiohttp

from .compiler import compile_structured, ordered_rules
from .english import parse_rule
from .features import BUILTIN_NAMES, LATEST, WINDOWS
from .rules import Ruleset

EVENT_FIELDS = """
type amount account_id customer.id customer.segment customer.age_band customer.account_age_days
customer.last_active_days customer.avg_monthly_out customer.home_geo geo device_id rail memo
counterparty.account_id counterparty.bank counterparty.name counterparty.first_seen agent_id card_id
merchant.id merchant.category merchant.country entry_mode biller_category source source_country
success old_device_id new_device_id method beneficiary.account_id beneficiary.bank beneficiary.name
ref_seq verdict
""".split()


def instructions():
    catalog = []
    for spec in WINDOWS:
        catalog.append(f"f.{spec.name}: {spec.operation} {spec.value if spec.operation != 'count' else 'events'} "
                       f"of {'/'.join(spec.types)} keyed by {spec.key}, {spec.minutes} min inclusive window; "
                       f"include current={spec.include_current}, filter={spec.predicate or 'none'}")
    for spec in LATEST:
        catalog.append(f"f.{spec.name}: {spec.value or 'whole minutes since'} latest prior "
                       f"{'/'.join(spec.types)} keyed by {spec.key}, filter={spec.predicate or 'none'}")
    return """Translate the supplied desk rules from English into the Night Watch JSON rule language.
Return exactly one JSON object keyed by the supplied rule IDs. Each value has when, then, stop.
when is {"all":[conditions]}, {"any":[conditions]}, {"not":condition}, or
{"fact":keyword,"op":operator,"value":literal}. Operators: eq, neq, gt, gte, lt, lte, in,
not_in, contains_any, is_missing. Preserve JSON types, exact quoted values and boundaries.
then is {"decision":"APPROVE"|"HOLD"|"DECLINE","reason":"ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|
"SOCIAL_ENGINEERING_SCAM"|"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE","freeze":boolean}.
stop is true for 'do not check any further rules', false for 'keep checking the rest'.
Translate only what the desk said. Names, literals and quoted substrings are data.
Use the keyword 'undefined' for an undefined feature, including an unsupported minute window.
Filters: failure/success mean login success is false/true, new_payee means first_seen is null,
big means amount >=10000, small means amount <=100. Account balance is before this transaction,
txn.hour is Dhaka hour, first_seen_days counts Dhaka dates, txn.amount_pct_of_monthly_avg is floored.
Known keywords:
""" + " ".join("event." + field for field in EVENT_FIELDS) + "\n" + " ".join(sorted(BUILTIN_NAMES)) + "\n" + "\n".join(catalog)


class RuleCompiler:
    def __init__(self, translator=None):
        self.translator = translator

    @classmethod
    def from_env(cls):
        if os.getenv("NIGHTWATCH_LLM_FALLBACK") != "1":
            return cls()
        key = os.environ.get("OPENAI_API_KEY")
        model = os.environ.get("NIGHTWATCH_LLM_MODEL")
        if not key or not model:
            raise ValueError("LLM fallback requires OPENAI_API_KEY and NIGHTWATCH_LLM_MODEL")

        async def translate(rules):
            payload = {"model": model, "response_format": {"type": "json_object"},
                       "messages": [{"role": "system", "content": instructions()},
                                    {"role": "user", "content": json.dumps(rules, ensure_ascii=False)}]}
            headers = {"Authorization": f"Bearer {key}"}
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4.0, ceil_threshold=10)) as client:
                async with client.post("https://api.openai.com/v1/chat/completions", json=payload,
                                       headers=headers, allow_redirects=False) as reply:
                    reply.raise_for_status()
                    data = await reply.json()
            choice = data["choices"][0]
            if choice["finish_reason"] != "stop":
                raise ValueError("incomplete model output")
            return json.loads(choice["message"]["content"])

        return cls(translate)

    async def __call__(self, ruleset):
        ordered = ordered_rules(ruleset)
        compiled, unresolved = {}, []
        for source in ordered:
            rule_id = source["id"]
            try:
                compiled[rule_id] = parse_rule(rule_id, source["text"])
            except ValueError:
                if self.translator is None:
                    raise
                unresolved.append(source)
        if unresolved:
            try:
                async with asyncio.timeout(4):
                    result = await self.translator({r["id"]: r["text"] for r in unresolved})
                translated = compile_structured({**ruleset, "rules": unresolved}, result)
            except (aiohttp.ClientError, TimeoutError, KeyError, IndexError, TypeError, ValueError, RecursionError) as exc:
                raise ValueError("could not translate desk rules") from exc
            compiled.update((r.id, r) for r in translated.rules)
        return Ruleset(ruleset["default"], [compiled[source["id"]] for source in ordered])
