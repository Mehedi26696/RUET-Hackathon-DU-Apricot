"""Opt-in translation of rules the local compiler cannot read."""

import asyncio
import json
import os
import re

import aiohttp

from .compiler import compile_structured, condition_from_json, ordered_rules
from .english import REASONS, parse_rule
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

VERTEX_ENDPOINT = "https://aiplatform.googleapis.com/v1/publishers/google/models/{model}:generateContent"
OPENAI_DEFAULT_URL = "https://api.openai.com/v1/chat/completions"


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


def _parse_json_object(raw_text):
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("model output must be a JSON object")
    return parsed


def _validate_single_translation(rule):
    if not isinstance(rule, dict) or set(rule) != {"when", "then", "stop"} or type(rule["stop"]) is not bool:
        raise ValueError("invalid translated rule shape")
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
    condition_from_json(rule["when"])


def _extract_vertex_text(data):
    candidate = data["candidates"][0]
    finish = candidate.get("finishReason")
    if finish and finish != "STOP":
        raise ValueError(f"incomplete Vertex output: {finish}")
    parts = candidate["content"]["parts"]
    texts = [part["text"] for part in parts if "text" in part and not part.get("thought")]
    if not texts:
        raise ValueError("empty Vertex output")
    return "".join(texts)


def _build_vertex_translator(api_key, primary_model, fallback_model, thinking_level):
    system_text = instructions()
    text_cache = {}
    models = [m for m in (primary_model, fallback_model) if m]

    async def call_model(model, missing_rules, timeout_s):
        gen_cfg = {
            "responseMimeType": "application/json",
            "temperature": 0,
        }
        if thinking_level and "lite" not in model.lower():
            gen_cfg["thinkingConfig"] = {"thinkingLevel": thinking_level}
        payload = {
            "systemInstruction": {"parts": [{"text": system_text}]},
            "contents": [{"role": "user", "parts": [{"text": json.dumps(missing_rules, ensure_ascii=False)}]}],
            "generationConfig": gen_cfg,
        }
        url = VERTEX_ENDPOINT.format(model=model)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_s, ceil_threshold=10)) as client:
            async with client.post(url, params={"key": api_key}, json=payload, allow_redirects=False) as reply:
                reply.raise_for_status()
                data = await reply.json()
        parsed = _parse_json_object(_extract_vertex_text(data))
        if set(parsed) != set(missing_rules):
            raise ValueError("Vertex translation IDs do not match requested rules")
        for rule_id, rule_obj in parsed.items():
            _validate_single_translation(rule_obj)
        return parsed

    async def translate(rules):
        result = {}
        missing = {}
        for rule_id, text in rules.items():
            cached = text_cache.get(text)
            if cached is not None:
                result[rule_id] = cached
            else:
                missing[rule_id] = text
        if not missing:
            return result

        last_exc = None
        for idx, model in enumerate(models):
            budget = 3.8 if idx == 0 and len(models) > 1 else 2.4
            try:
                translated = await call_model(model, missing, budget)
                for rule_id, rule_obj in translated.items():
                    text_cache[missing[rule_id]] = rule_obj
                    result[rule_id] = rule_obj
                return result
            except (aiohttp.ClientError, TimeoutError, KeyError, IndexError, TypeError, ValueError, RecursionError) as exc:
                last_exc = exc
        raise ValueError("Vertex AI translation failed") from last_exc

    return translate


def _build_openai_translator(api_key, model, base_url):
    system_text = instructions()
    text_cache = {}

    async def translate(rules):
        result = {}
        missing = {}
        for rule_id, text in rules.items():
            cached = text_cache.get(text)
            if cached is not None:
                result[rule_id] = cached
            else:
                missing[rule_id] = text
        if not missing:
            return result

        payload = {
            "model": model,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_text},
                {"role": "user", "content": json.dumps(missing, ensure_ascii=False)},
            ],
        }
        headers = {"Authorization": f"Bearer {api_key}"}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4.5, ceil_threshold=10)) as client:
            async with client.post(base_url, json=payload, headers=headers, allow_redirects=False) as reply:
                reply.raise_for_status()
                data = await reply.json()
        choice = data["choices"][0]
        if choice.get("finish_reason") not in ("stop", None):
            raise ValueError("incomplete model output")
        parsed = _parse_json_object(choice["message"]["content"])
        if set(parsed) != set(missing):
            raise ValueError("OpenAI translation IDs do not match requested rules")
        for rule_id, rule_obj in parsed.items():
            _validate_single_translation(rule_obj)
            text_cache[missing[rule_id]] = rule_obj
            result[rule_id] = rule_obj
        return result

    return translate


class RuleCompiler:
    def __init__(self, translator=None):
        self.translator = translator

    @classmethod
    def from_env(cls):
        provider = os.getenv("NIGHTWATCH_LLM_PROVIDER", "").strip().lower()
        if not provider and os.getenv("VERTEX_API_KEY"):
            provider = "vertex"
        if not provider and os.getenv("OPENAI_API_KEY") and os.getenv("NIGHTWATCH_LLM_MODEL"):
            provider = "openai"
        if not provider:
            return cls()

        if provider == "vertex":
            api_key = os.environ.get("VERTEX_API_KEY", "").strip()
            if not api_key:
                raise ValueError("Vertex AI LLM fallback requires VERTEX_API_KEY")
            primary = os.getenv("VERTEX_MODEL", "gemini-4-hydrogen").strip()
            fallback = os.getenv("VERTEX_FALLBACK_MODEL", "gemini-3.5-flash-lite").strip()
            thinking = os.getenv("VERTEX_THINKING_LEVEL", "LOW").strip()
            return cls(_build_vertex_translator(api_key, primary, fallback, thinking))

        if provider in ("openai", "openai_compat", "deepseek"):
            key = os.environ.get("OPENAI_API_KEY", "").strip()
            model = os.environ.get("NIGHTWATCH_LLM_MODEL", "").strip()
            if not key or not model:
                raise ValueError("LLM fallback requires OPENAI_API_KEY and NIGHTWATCH_LLM_MODEL")
            base_url = os.getenv("OPENAI_BASE_URL", OPENAI_DEFAULT_URL).strip()
            return cls(_build_openai_translator(key, model, base_url))

        raise ValueError(f"Unsupported NIGHTWATCH_LLM_PROVIDER: {provider}")

    async def __call__(self, ruleset):
        ordered = ordered_rules(ruleset)
        compiled, unresolved = {}, []
        # A configured LLM is the default compiler. The local parser remains
        # available when no provider credentials are configured.
        llm_primary = self.translator is not None
        for source in ordered:
            rule_id = source["id"]
            if llm_primary:
                if self.translator is None:
                    raise ValueError("LLM primary requires an enabled LLM translator")
                unresolved.append(source)
                continue
            try:
                compiled[rule_id] = parse_rule(rule_id, source["text"])
            except ValueError:
                if self.translator is None:
                    raise
                unresolved.append(source)
        if unresolved:
            try:
                async with asyncio.timeout(6.5):
                    result = await self.translator({r["id"]: r["text"] for r in unresolved})
                translated = compile_structured({**ruleset, "rules": unresolved}, result)
            except (aiohttp.ClientError, TimeoutError, KeyError, IndexError, TypeError, ValueError, RecursionError) as exc:
                raise ValueError("could not translate desk rules") from exc
            compiled.update((r.id, r) for r in translated.rules)
        return Ruleset(ruleset["default"], [compiled[source["id"]] for source in ordered])
