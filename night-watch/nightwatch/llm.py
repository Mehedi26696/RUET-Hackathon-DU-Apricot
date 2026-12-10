"""Multi-provider LLM translation of spoken Night Watch desk rules with automatic fallback."""

import asyncio
from contextvars import ContextVar
import json
import os
import re

import aiohttp

from .compiler import COMPILE_DEADLINE, compile_structured, condition_from_json, ordered_rules
from .english import REASONS, parse_rule
from .features import LATEST, WINDOW_BY_NAME, WINDOWS
from .rules import Ruleset

PARTIAL_TRANSLATIONS = ContextVar("partial_translations", default=None)
MAX_TEXT_CACHE_ENTRIES = 2048
MAX_COMPILE_BUDGET_SECONDS = 5.5
MIN_USABLE_LLM_BUDGET_SECONDS = 0.15
VALID_PROVIDER_PREFS = frozenset({"", "auto", "local_only", "deepseek_only", "vertex_only", "openai_only"})

EVENT_FIELDS = """
type amount account_id customer.id customer.segment customer.age_band customer.account_age_days
customer.last_active_days customer.avg_monthly_out customer.home_geo geo device_id rail memo
counterparty.account_id counterparty.bank counterparty.name counterparty.first_seen agent_id card_id
merchant.id merchant.category merchant.country entry_mode biller_category source source_country
success old_device_id new_device_id method beneficiary.account_id beneficiary.bank beneficiary.name
ref_seq verdict
""".split()

BUILTIN_CATALOG = """account.balance (int): available balance customer could still spend from account_id just before this event
txn.hour (int): hour shown on a clock in Dhaka when this event happened, 0-23
txn.geo_is_home (bool): whether geo equals customer.home_geo (transaction is from customer's home city/district)
txn.amount_pct_of_monthly_avg (int): floor(amount * 100 / max(1, avg_monthly_out)), amount as % of average monthly outgoing
counterparty.is_new (bool): whether this is a transfer to a payee this customer has never paid before (first_seen is null)
counterparty.first_seen_days (int): calendar days in Dhaka since customer first paid this payee
counterparty.confirmed_fraud (bool): whether bank's analysts have confirmed this payee as a fraudster
counterparty.mins_since_beneficiary_add (int): whole minutes since customer last added this payee as a beneficiary"""

VERTEX_ENDPOINT = "https://aiplatform.googleapis.com/v1/publishers/google/models/{model}:generateContent"
DEEPSEEK_DEFAULT_URL = "https://api.deepseek.com/chat/completions"
OPENAI_DEFAULT_URL = "https://api.openai.com/v1/chat/completions"


def instructions():
    catalog = []
    for spec in WINDOWS:
        scope = "INCLUDES current event" if spec.include_current else "EXCLUDES current event"
        catalog.append(f"f.{spec.name}: {spec.operation} {spec.value if spec.operation != 'count' else 'events'} "
                       f"of {'/'.join(spec.types)} keyed by {spec.key}, {spec.minutes}m window, "
                       f"{scope}, filter={spec.predicate or 'none'}")
    for spec in LATEST:
        catalog.append(f"f.{spec.name}: {spec.value or 'whole minutes since'} latest prior "
                       f"{'/'.join(spec.types)} keyed by {spec.key}, filter={spec.predicate or 'none'}")
    return (
        """Translate the supplied Night Watch desk rules from English into the exact Night Watch JSON rule language.
Return ONLY a single JSON object keyed by the supplied rule IDs.
Each rule value MUST have exact keys: {"when": <condition>, "then": <outcome>, "stop": <boolean>}.

Condition grammar:
- {"all": [cond, ...]}  ("both ... and ...", "all of these", "when N things come together", empty [] if "empty list of conditions")
- {"any": [cond, ...]}  ("either ... or ...", "any one of these", empty [] if "empty list of conditions")
- {"not": cond}         ("it is not the case that ...")
- {"fact": "<keyword>", "op": "<op>", "value": <literal>}   (for op "is_missing", omit "value")

Operators (exact strings):
- eq, neq ("is not equal to", "is something other than")
- gt ("more than X"), gte ("X or more", "at least X"), lt ("less than X"), lte ("X or less", "no more than X", "at most X")
- in ("is one of"), not_in ("is none of", including 1-element lists like "is none of these: \\"BD\\"")
- contains_any ("contains any of these, ignoring case:") -> value MUST be array of exact quoted strings (keep Bangla/case/spacing)
- is_missing ("is missing or null") -> omit "value"

Outcome:
- "then": {"decision": "APPROVE"|"HOLD"|"DECLINE", "reason": "ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|"SOCIAL_ENGINEERING_SCAM"|"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE", "freeze": boolean}
- Set "freeze": true ONLY when decision is "DECLINE" AND the text says "freeze the account". Otherwise set "freeze": false.
- "stop": true for "don't check any further rules" / "do not check any further rules"; false for "keep checking the rest".

CRITICAL RULES (follow strictly):
1. ALWAYS use the Built-in facts below whenever the text describes them!
   - "it's a transfer to a payee they/this customer have never paid before" or "whether the payee is new" -> MUST be {"fact":"counterparty.is_new","op":"eq","value":true} (NEVER use event.type + event.counterparty.first_seen!).
   - "whether this transaction is from the customer's home city/geo" -> MUST use txn.geo_is_home.
   - "the bank's analysts have confirmed this payee as a fraudster" -> MUST use counterparty.confirmed_fraud.
   - "the memo" / "the transfer memo" (on the current event) -> MUST be event.memo (use f.last_memo ONLY for "latest earlier transfer").
   - Quoted tokens like "__Q0__", "__Q1__" are opaque literal strings: copy them verbatim into "value" without interpreting them.
2. Preserve EXACT JSON types and numbers!
   - If the text explicitly names a mismatched type like "equals the number 1" on a boolean fact, output integer 1 (NOT true). If it says "the string \\"7000\\"", output "7000" (NOT 7000).
   - Map plain enum words to exact uppercase codes:
     event.type: LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, SALARY_CREDIT, REMITTANCE_IN, ANALYST_VERDICT
     event.rail: NPSB, BEFTN, RTGS, INTERNAL
     event.customer.segment: STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL
     event.customer.age_band: "18-25", "26-35", "36-45", "46-59", "60+"
     event.entry_mode: "ONLINE", "POS"
     event.verdict: "FRAUD", "LEGIT"
3. Undefined features — STRICT EXACT MATCH on ALL 4 dimensions (metric/event types, grouping key, window minutes, AND INCLUDES vs EXCLUDES current event):
   - If the text mentions ANY metric not in Known Features below, OR mismatches ANY of those 4 dimensions, you MUST output "fact": "undefined". NEVER substitute a nearby feature!
   - NEVER substitute a different window (e.g. 120m failed logins -> "undefined", NOT f.failed_logins_60m).
   - NEVER substitute a different grouping key (e.g. outgoing payments by same customer instead of same account, or failed logins on same account instead of same customer, or card txns on same account instead of same card -> "undefined").
   - NEVER substitute INCLUDES current event for EXCLUDES current event or vice versa!
     * ONLY these 6 rolling features INCLUDE the current event: f.agents_90m, f.card_max_120m, f.cp_senders_30m, f.out_sum_30m_inc, f.senders_15m, f.senders_to_cp_60m.
     * ALL other rolling features EXCLUDE the current event.
     * For 15m/30m payee senders, 90m cash-out agents, or 120m card max: if the text excludes the current event ("excluding this event", "not counting the current event", "without counting this event", "current event does not count", "before this event" without saying this/current event counts or is included), NO exclude-current feature exists -> MUST output "fact": "undefined" (NEVER f.senders_15m, f.cp_senders_30m, f.agents_90m, or f.card_max_120m)!
     * Conversely, if the text says "including this event" / "this event also counts" for an EXCLUDES-current feature that has no include-current twin (only f.out_sum_30m_inc and f.senders_to_cp_60m have twins) -> MUST output "fact": "undefined"!
4. Feature filters: failure/success mean login success is false/true, new_payee means first_seen is null, big means amount >= 10000, small means amount <= 100.

Examples:
Input: {"R-ATO-02": "Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules."}
Output: {"R-ATO-02":{"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"then":{"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true},"stop":true}}

Input: {"R-MIX": "If whether the payee is new equals the number 1, or the customer's risk score is 50 or more, hold it for the analysts with no fraud reason, and keep checking the rest."}
Output: {"R-MIX":{"when":{"any":[{"fact":"counterparty.is_new","op":"eq","value":1},{"fact":"undefined","op":"gte","value":50}]},"then":{"decision":"HOLD","reason":"NONE","freeze":false},"stop":false}}

Input: {"R-EXCL15": "If the number of different sender accounts among transfers to the same payee account in the 15 minutes before this event, not counting the current event, is missing or null, hold it for the analysts as mule activity, and keep checking the rest."}
Output: {"R-EXCL15":{"when":{"fact":"undefined","op":"is_missing"},"then":{"decision":"HOLD","reason":"MULE_ACTIVITY","freeze":false},"stop":false}}

Input: {"R-INC15": "If the number of distinct sender accounts transferring to the same payee account in the past 15 minutes, including this event, is 3 or more, hold it for the analysts as mule activity, and keep checking the rest."}
Output: {"R-INC15":{"when":{"fact":"f.senders_15m","op":"gte","value":3},"then":{"decision":"HOLD","reason":"MULE_ACTIVITY","freeze":false},"stop":false}}

Known Event fields:
"""
        + " ".join("event." + field for field in EVENT_FIELDS)
        + "\n\nKnown Built-in facts:\n"
        + BUILTIN_CATALOG
        + "\n\nKnown Features:\n"
        + "\n".join(catalog)
    )


def _reject_constant(token):
    raise ValueError(f"Invalid JSON constant {token}")


def _parse_json_object(raw_text):
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    parsed = json.loads(text, parse_constant=_reject_constant)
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


def _extract_rule_obj(parsed, rule_id):
    if rule_id in parsed and set(parsed) == {rule_id}:
        rule_obj = parsed[rule_id]
    elif set(parsed) == {"when", "then", "stop"}:
        rule_obj = parsed
    else:
        raise ValueError("translation ID does not match requested rule")
    _validate_single_translation(rule_obj)
    return rule_obj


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


def _make_deepseek_caller(api_key, model, base_url, reasoning_effort, timeout_s):
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    async def call_one(client, system_text, rule_id, text):
        payload = {
            "model": model,
            "response_format": {"type": "json_object"},
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system_text},
                {"role": "user", "content": json.dumps({rule_id: text}, ensure_ascii=False)},
            ],
        }
        effort = (reasoning_effort or "").strip().lower()
        if effort in ("none", "disabled", "off"):
            payload["thinking"] = {"type": "disabled"}
        elif effort in ("low", "high", "max"):
            payload["reasoning_effort"] = effort
        async with client.post(
            base_url,
            json=payload,
            headers=headers,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=timeout_s, ceil_threshold=10),
        ) as reply:
            reply.raise_for_status()
            data = await reply.json()
        choice = data["choices"][0]
        if choice.get("finish_reason") not in ("stop", None):
            raise ValueError("incomplete DeepSeek output")
        return _extract_rule_obj(_parse_json_object(choice["message"]["content"]), rule_id)

    return call_one


def _make_vertex_caller(api_key, model, thinking_level, timeout_s):
    url = VERTEX_ENDPOINT.format(model=model)
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}

    async def call_one(client, system_text, rule_id, text):
        gen_cfg = {
            "responseMimeType": "application/json",
            "temperature": 0,
        }
        if thinking_level and "lite" not in model.lower():
            gen_cfg["thinkingConfig"] = {"thinkingLevel": thinking_level}
        payload = {
            "systemInstruction": {"parts": [{"text": system_text}]},
            "contents": [{"role": "user", "parts": [{"text": json.dumps({rule_id: text}, ensure_ascii=False)}]}],
            "generationConfig": gen_cfg,
        }
        async with client.post(
            url,
            headers=headers,
            json=payload,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=timeout_s, ceil_threshold=10),
        ) as reply:
            reply.raise_for_status()
            data = await reply.json()
        return _extract_rule_obj(_parse_json_object(_extract_vertex_text(data)), rule_id)

    return call_one


_QUOTED_LITERAL = re.compile(r'"(?:\\.|[^"\\])*"')
_EXC_CURRENT = re.compile(
    r"\b(?:excluding|not counting|without counting|not including|without including)\s+(?:this|the\s+current|current)\b"
    r"|\b(?:does\s+not|doesn't)\s+(?:count|include)\s+(?:this|the\s+current|current)\b"
    r"|\b(?:this|the\s+current|current)\s+(?:one|payment|event|transfer|transaction)\s+(?:does\s+not|doesn't)\s+count\b"
)
_INC_CURRENT = re.compile(
    r"\binclud(?:es?|ing)\s+(?:this|the\s+current)\b"
    r"|\b(?:this|the\s+current|current)\s+(?:one|payment|event|transfer|transaction)\s+(?:also\s+)?counts\b"
    r"|\bcounting\s+(?:this|the\s+current)\b"
)
_INC_TO_EXC = {"f.senders_to_cp_60m": "f.payers_60m", "f.out_sum_30m_inc": "f.out_sum_30m"}
_EXC_TO_INC = {"f.payers_60m": "f.senders_to_cp_60m", "f.out_sum_30m": "f.out_sum_30m_inc"}


def _reconcile_current_scope(rule_obj, masked_text):
    """Prevent single-leaf include/exclude-current rolling feature substitution."""
    when = rule_obj.get("when")
    if not isinstance(when, dict) or "fact" not in when:
        return rule_obj
    spec = WINDOW_BY_NAME.get(when["fact"])
    if spec is None:
        return rule_obj
    low = masked_text.lower()
    has_exc = bool(_EXC_CURRENT.search(low))
    has_inc = (not has_exc) and bool(_INC_CURRENT.search(low))
    if spec.include_current and has_exc:
        replacement = _INC_TO_EXC.get(when["fact"], "undefined")
        return {**rule_obj, "when": {**when, "fact": replacement}}
    if not spec.include_current and has_inc:
        replacement = _EXC_TO_INC.get(when["fact"], "undefined")
        return {**rule_obj, "when": {**when, "fact": replacement}}
    return rule_obj


def _mask_quotes(text):
    """Replace double-quoted data literals with inert tokens before sending to any LLM."""
    prefix = "__Q"
    while prefix in text:
        prefix += "X"
    quotes = {}

    def repl(match):
        raw = match.group(0)
        try:
            decoded = json.loads(raw)
        except ValueError:
            decoded = raw[1:-1]
        token = f"{prefix}{len(quotes)}__"
        quotes[token] = decoded
        return f'"{token}"'

    return _QUOTED_LITERAL.sub(repl, text), quotes


def _unmask_ast(obj, quotes):
    """Restore original data literals verbatim inside the compiled JSON AST."""
    if not quotes:
        return obj
    if isinstance(obj, str):
        return quotes.get(obj, obj)
    if isinstance(obj, list):
        return [_unmask_ast(item, quotes) for item in obj]
    if isinstance(obj, dict):
        return {k: _unmask_ast(v, quotes) for k, v in obj.items()}
    return obj


def _cache_put(cache, text, rule_obj):
    if text not in cache and len(cache) >= MAX_TEXT_CACHE_ENTRIES:
        cache.pop(next(iter(cache)), None)
    cache[text] = rule_obj


def _valid_key(value):
    key = (value or "").strip()
    if not key or key.lower().startswith("replace-with-"):
        return ""
    return key


def _build_chained_translator(callers):
    """Parallel per-rule translator with single-flight dedup, ordered fallback, partial capture, and bounded cache."""
    system_text = instructions()
    text_cache = {}
    inflight = {}

    async def run_text(rule_id, text):
        masked_text, quotes = _mask_quotes(text)
        last_exc = None
        try:
            async with aiohttp.ClientSession() as client:
                for caller in callers:
                    try:
                        rule_obj = await caller(client, system_text, rule_id, masked_text)
                        rule_obj = _reconcile_current_scope(rule_obj, masked_text)
                        rule_obj = _unmask_ast(rule_obj, quotes)
                        _validate_single_translation(rule_obj)
                        _cache_put(text_cache, text, rule_obj)
                        return rule_obj
                    except (aiohttp.ClientError, TimeoutError, KeyError, IndexError, TypeError, ValueError, RecursionError) as exc:
                        last_exc = exc
            raise ValueError(f"all LLM providers failed for {rule_id}") from last_exc
        finally:
            inflight.pop(text, None)

    async def resolve_one(rule_id, text, partial_sink):
        task = inflight.get(text)
        if task is None or task.done():
            task = asyncio.create_task(run_text(rule_id, text))
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            inflight[text] = task
        rule_obj = await asyncio.shield(task)
        if partial_sink is not None:
            partial_sink[rule_id] = rule_obj
        return rule_id, rule_obj

    async def translate(rules):
        partial_sink = PARTIAL_TRANSLATIONS.get()
        result = {}
        missing = {}
        for rule_id, text in rules.items():
            cached = text_cache.get(text)
            if cached is not None:
                result[rule_id] = cached
                if partial_sink is not None:
                    partial_sink[rule_id] = cached
            else:
                missing[rule_id] = text
        if not missing:
            return result

        outcomes = await asyncio.gather(
            *(resolve_one(rid, txt, partial_sink) for rid, txt in missing.items()),
            return_exceptions=True,
        )
        first_exc = None
        for item in outcomes:
            if isinstance(item, BaseException):
                if isinstance(item, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                    raise item
                if first_exc is None:
                    first_exc = item
            else:
                rule_id, rule_obj = item
                result[rule_id] = rule_obj
        if first_exc is not None:
            raise ValueError("one or more rules failed LLM translation") from first_exc
        return result

    return translate


class RuleCompiler:
    def __init__(self, translator=None, *, llm_primary=False):
        self.translator = translator
        self.llm_primary = llm_primary

    @classmethod
    def from_env(cls):
        provider_pref = os.getenv("NIGHTWATCH_LLM_PROVIDER", "").strip().lower()
        if provider_pref not in VALID_PROVIDER_PREFS:
            raise ValueError(f"Unsupported NIGHTWATCH_LLM_PROVIDER: {provider_pref!r}")
        if provider_pref == "local_only":
            return cls()

        callers = []

        # 1. DeepSeek (primary when DEEPSEEK_API_KEY is configured)
        ds_key = _valid_key(os.getenv("DEEPSEEK_API_KEY"))
        if ds_key and provider_pref in ("", "auto", "deepseek_only"):
            ds_model = os.getenv("DEEPSEEK_MODEL", "deepseek-flash").strip()
            ds_url = os.getenv("DEEPSEEK_BASE_URL", DEEPSEEK_DEFAULT_URL).strip()
            ds_effort = os.getenv("DEEPSEEK_REASONING_EFFORT", "none").strip()
            callers.append(_make_deepseek_caller(ds_key, ds_model, ds_url, ds_effort, timeout_s=2.2))

        # 2. OpenAI-compatible (only when explicitly configured via OPENAI_API_KEY + NIGHTWATCH_LLM_MODEL)
        oa_key = _valid_key(os.getenv("OPENAI_API_KEY"))
        oa_model = os.getenv("NIGHTWATCH_LLM_MODEL", "").strip()
        if oa_key and oa_model and provider_pref in ("", "auto", "openai_only"):
            oa_url = os.getenv("OPENAI_BASE_URL", OPENAI_DEFAULT_URL).strip()
            callers.append(_make_deepseek_caller(oa_key, oa_model, oa_url, "", timeout_s=2.5))

        # 3. Vertex AI Express (primary if no DeepSeek/OpenAI, otherwise automatic fallback)
        vtx_key = _valid_key(os.getenv("VERTEX_API_KEY"))
        if vtx_key and provider_pref in ("", "auto", "vertex_only"):
            vtx_primary = os.getenv("VERTEX_MODEL", "gemini-3.5-flash-lite").strip()
            vtx_fallback = os.getenv("VERTEX_FALLBACK_MODEL", "gemini-4-hydrogen").strip()
            vtx_thinking = os.getenv("VERTEX_THINKING_LEVEL", "LOW").strip()
            if vtx_primary:
                t_primary = 1.8 if "lite" in vtx_primary.lower() else 2.2
                callers.append(_make_vertex_caller(vtx_key, vtx_primary, vtx_thinking, timeout_s=t_primary))
            if vtx_fallback and vtx_fallback != vtx_primary:
                t_fb = 1.5 if "lite" in vtx_fallback.lower() else 1.8
                callers.append(_make_vertex_caller(vtx_key, vtx_fallback, vtx_thinking, timeout_s=t_fb))

        if not callers:
            return cls()
        return cls(_build_chained_translator(callers), llm_primary=True)

    def _remaining_budget(self):
        deadline = COMPILE_DEADLINE.get()
        if deadline is None:
            return MAX_COMPILE_BUDGET_SECONDS
        remaining = deadline - asyncio.get_running_loop().time()
        return max(0.0, min(MAX_COMPILE_BUDGET_SECONDS, remaining))

    async def __call__(self, ruleset):
        ordered = ordered_rules(ruleset)
        compiled, unresolved = {}, []
        for source in ordered:
            rule_id = source["id"]
            if self.llm_primary:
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
            partial_sink = {}
            token = PARTIAL_TRANSLATIONS.set(partial_sink)
            try:
                budget = self._remaining_budget()
                if budget < MIN_USABLE_LLM_BUDGET_SECONDS:
                    raise TimeoutError("compilation deadline exhausted")
                async with asyncio.timeout(budget):
                    result = await self.translator({r["id"]: r["text"] for r in unresolved})
                translated = compile_structured({**ruleset, "rules": unresolved}, result)
                compiled.update((r.id, r) for r in translated.rules)
            except (aiohttp.ClientError, TimeoutError, KeyError, IndexError, TypeError, ValueError, RecursionError) as exc:
                if not self.llm_primary:
                    raise ValueError("could not translate desk rules") from exc
                # Preserve any individual rules that succeeded via LLM, falling back to local parser only for failed rules.
                succeeded_sources = [s for s in unresolved if s["id"] in partial_sink]
                if succeeded_sources:
                    try:
                        partial_map = {s["id"]: partial_sink[s["id"]] for s in succeeded_sources}
                        translated = compile_structured({**ruleset, "rules": succeeded_sources}, partial_map)
                        compiled.update((r.id, r) for r in translated.rules)
                    except ValueError:
                        pass
                try:
                    for source in unresolved:
                        if source["id"] not in compiled:
                            compiled[source["id"]] = parse_rule(source["id"], source["text"])
                except ValueError:
                    raise ValueError("could not translate desk rules") from exc
            finally:
                PARTIAL_TRANSLATIONS.reset(token)
        return Ruleset(ruleset["default"], [compiled[source["id"]] for source in ordered])
