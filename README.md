# Night Watch -- Team DU Apricot

Real-time banking fraud rule engine and high-availability HTTP decision service built for **BYTE CITY AI Hackathon (RUET CSE Fest 2K27 -- Mission 01: Night Watch)**.

- **Public Base URL:** `https://bytecity.dibbajothy.me`
- **Public Endpoints:** `GET /health`, `POST /decide` (`/docs` and `/openapi.json` disabled by default in production; opt-in via `NIGHTWATCH_ENABLE_DOCS=1`)
- **Runtime:** Python 3.12, single dependency (`aiohttp==3.14.5`), containerized via Docker and published to GitHub Container Registry (`ghcr.io/mehedi26696/night-watch`)

---

## 1. System Architecture

Night Watch uses a dual-origin high-availability topology fronted by a stateless L7 Cloudflare Worker reverse proxy (`edge-router`), combining datacenter-grade single-writer state consistency on Azure with automatic failover to a self-hosted k3s cluster running the exact same container image digest.

```text
                           Grader / Client (HTTPS)
                                     |
                                     v
             +-----------------------------------------------+
             |   Cloudflare Edge Worker (edge-router, L7)    |
             |   - Reverse proxy & failover (NGINX-style)    |
             |   - 3-state circuit breaker (CLOSED/OPEN/HO)  |
             |   - 5 MB bounded body buffer for safe replay  |
             |   - Loop guard (508), hop-by-hop sanitization |
             |   - Injects X-Origin-Secret header            |
             +----------------------+------------------------+
                                    |
                 +------------------+------------------+
                 | Primary                             | Automatic Failover
                 v                                     v
   +---------------------------+         +---------------------------+
   | Azure VM (East Asia / HK) |         | Home k3s Node (server-443)|
   | Standard D4s_v3 (4c/16GB) |         | Cloudflare Tunnel         |
   | Caddy (TLS 1.3 + 403 gate)|         | Traefik + nginx 403 gate  |
   | Docker Compose (restart)  |         | Kubernetes Deployment     |
   | ghcr.io/.../night-watch   |         | ghcr.io/.../night-watch   |
   +-------------+-------------+         +-------------+-------------+
                 |                                     |
                 +------------------+------------------+
                                    |
                                    v
        +-------------------------------------------------------+
        |  4-Tier Parallel Rule Compilation Fallback Chain      |
        |  1. DeepSeek API (deepseek-flash, thinking disabled)  |
        |  2. Vertex AI Express (gemini-3.5-flash-lite)         |
        |  3. Vertex AI Express (gemini-4-hydrogen, LOW)        |
        |  4. Local Deterministic Parser (english.py, <1 ms)    |
        +-------------------------------------------------------+
```

### Edge Reverse Proxy (`edge-router`)
- Pure TypeScript L7 router with zero external bindings (no KV, D1, or edge logging), operating within Cloudflare Workers' 10 ms CPU budget.
- Enforces transparent failover only on upstream network failures, header-arrival timeouts, and gateway/tunnel `502`/`503`/`504`/`520`-`526`/`530` responses -- never on `4xx`, application `500`, or client aborts (`request.signal`).
- Maintains an isolate-local 3-state circuit breaker (`CLOSED`, `OPEN`, `HALF_OPEN`) with single-probe locking and automatic recovery back to the primary origin.
- Both origins reject all direct public requests lacking the shared `X-Origin-Secret` header with HTTP `403`.

### Dual-Origin Hosting Strategy
- **Primary Origin (Azure East Asia / Hong Kong):** Runs one single-process asynchronous `aiohttp` container behind Caddy (`TLS 1.3`, HTTP keep-alive connection pooling, bounded Docker JSON log rotation, OS auto-upgrades disabled). Consolidating active sessions onto one always-on datacenter instance eliminates cross-region distributed locking overhead and mid-night session split-brain while keeping in-memory transaction latency sub-millisecond.
- **Backup Origin (Self-Hosted k3s Control Plane `server-443`):** Runs the exact same container image digest behind an `nginx:alpine` secret-verification sidecar, Traefik ingress, and Cloudflare Tunnel. If the primary origin ever fails, `edge-router` fails over automatically so subsequent nights continue uninterrupted.

---

## 2. Rule Compilation Pipeline & Security Controls

Rules arrive as spoken natural English in `SESSION_START` and `RULES_UPDATE`. Rather than running LLMs on individual transactions, rules are compiled once per ruleset into a strictly validated, non-executable JSON AST evaluated deterministically on every money-out event.

### 4-Tier Provider Fallback Chain (`nightwatch/llm.py`)
1. **Primary -- DeepSeek (`deepseek-flash`):** Thinking mode disabled (`"thinking": {"type": "disabled"}`) with `temperature: 0` and a static keyword/grammar system prompt to maximize automatic KV-cache hits. Cold multi-rule compilation completes in ~0.7-1.1 s.
2. **Fallback 1 -- Google Vertex AI Express (`gemini-3.5-flash-lite`):** Authenticated via `x-goog-api-key` header (never query-string secrets), `responseMimeType: "application/json"`, `temperature: 0`.
3. **Fallback 2 -- Google Vertex AI Express (`gemini-4-hydrogen`):** Configured with `thinkingLevel: "LOW"` for complex phrasings if the fast fallback fails.
4. **Safety Net -- Local Deterministic Parser (`english.py` + `vocabulary.py`):** Hand-written recursive-descent English parser enforcing explicit exclusion guards (`not counting` / `excluding` / `does not count`), entity-grouping strictness, and all 49 published window/latest features in under 1 ms.

### Compilation Hardening
- **Prompt-Injection Defense via Quoted-Literal Masking:** Before any rule text is sent to an external LLM, `_mask_quotes()` replaces every double-quoted literal with an inert token (`"__Q0__"`, `"__Q1__"`, ...). Untrusted memo keywords, payee names, Bangla text, and jailbreak/JSON-breakout strings never reach the model. After the LLM returns the AST, `_unmask_ast()` restores the exact original literals byte-for-byte (preserving Unicode NFC/Bangla, leading/trailing spaces, casing, and escaped quotes).
- **Strict AST Validation:** `compile_structured()` and `condition_from_json()` enforce exact keys, strict JSON types (`bool` is never treated as `int`), max nesting depth 5, valid operators/enums, and `parse_constant` rejection of `NaN`/`Infinity`. No `eval` or `exec` exists anywhere in the codebase.
- **Parallel Per-Rule Compilation & Partial Recovery:** Rules within a ruleset compile concurrently. Using `return_exceptions=True` and a per-call `PARTIAL_TRANSLATIONS` `ContextVar`, any individual rule failure falls back locally without discarding sibling rules' validated LLM ASTs.
- **Single-Flight Deduplication & Bounded Cache:** Concurrent identical rule texts (across parallel sessions or within one ruleset) share a single shielded in-flight task (`inflight`), backed by a bounded 2,048-entry `text_cache`.
- **Dynamic Arrival-Deadline Budgeting (`COMPILE_DEADLINE`):** Every incoming event records its monotonic arrival timestamp in `Session.submit()`. Remaining time below an internal `6.8 s` budget (reserving `1.2 s` margin under the `8.0 s` grader timeout) propagates via `ContextVar` into `RuleCompiler`. If queue or gap waiting leaves less than `0.15 s`, external LLM calls are skipped immediately in favor of the sub-millisecond local parser.

---

## 3. Core Decision Engine (`night-watch/nightwatch`)

- **Per-Session Single-Writer Sequencer (`sequencing.py`):** Each `session_id` runs an isolated `asyncio` worker (`Session.drain()`). Concurrent rush-hour requests (30+ simultaneous debits on the same account) execute atomically in strict `seq` order with zero race conditions.
- **Out-of-Order & Gap Handling:** Per-gap deadlines (`gap_seq`, `gap_deadline = loop.time() + gap_timeout_ms`) prevent slow earlier events (such as a `RULES_UPDATE`) from prematurely truncating subsequent gap waits. Late arrivals for dropped sequence numbers return `409 STALE_SEQ`.
- **Idempotency & Memory Compaction:** Duplicate deliveries compute a SHA-256 payload digest excluding `received_at` (per contest clarifications), replaying the exact cached response even after mid-night rule updates and returning `409 PAYLOAD_MISMATCH` on content conflicts. After `SESSION_END` plus a 10-minute grace window (when >500 sessions exist), heavy rolling-window history is compacted while retaining `completed` duplicate-response records indefinitely.
- **Validation & Extra-Field Isolation (`schema.py`):** Non-mutating strict JSON validation runs before sequence-slot allocation so `400` errors never alter state or consume a `seq` slot (`validate_accounts()` runs before `STALE_SEQ`). `project_event()` recursively strips undocumented extra fields from events, nested blocks, `config`, and `rules` before ledger/history processing while preserving raw payload hashing for duplicate checks.
- **Rolling Feature Engine (`features.py`):** Implements all 8 built-in facts and all 49 historical rolling-window and latest-event features in Dhaka time (`UTC+06:00`) using monotonic deques and reference-counted sets for O(1) amortized updates, exact `[t - W, t]` inclusive windows, and exact current-event inclusion/exclusion semantics.
- **Rule Evaluation & Banking Ledger (`rules.py`, `ledger.py`):** Evaluates enabled rules sorted by `(priority, id)` code-point order, enforces `DECLINE > HOLD > APPROVE` precedence, collects deduplicated `reason_codes` strictly from matched rules matching the winning decision (omitting `NONE` when fraud reasons exist), and implements the full 7-step banking pipeline: credits into frozen accounts, reserved holds, non-replenishing per-Dhaka-hour hold capacity (`HOLD_CAPACITY_EXCEEDED`), deferred `INTERNAL` transfer credits, `ANALYST_VERDICT` settlement and `counterparty.confirmed_fraud` flagging, and permanent account `FREEZE`.

---

## 4. Repository Structure

```text
.
├── .github/workflows/ci-cd.yml         # CI tests, live Night 0 replay, and GHCR Docker build/push
├── README.md                           # Architecture, engineering controls, setup, and credits
└── night-watch/
    ├── Dockerfile                      # Python 3.12-slim non-root container with stdlib HEALTHCHECK
    ├── docker-compose.yml              # Standalone Compose definition
    ├── .env.example                    # Environment configuration template (no secrets committed)
    ├── requirements.txt                # Single runtime dependency: aiohttp==3.14.5
    ├── fixtures/Night_Watch_Night_0.json
    ├── nightwatch/
    │   ├── __main__.py                 # HTTP server entrypoint
    │   ├── server.py                   # /health, /decide, strict JSON decoding
    │   ├── schema.py                   # Strict schema validation and recursive event projection
    │   ├── sequencing.py               # Per-session OOO sequencer, gap deadlines, idempotency, compaction
    │   ├── ledger.py                   # 7-step decision pipeline, balances, holds, verdicts, freezes
    │   ├── features.py                 # 8 built-in facts and 49 rolling/latest historical features
    │   ├── rules.py                    # Non-executable AST evaluator and precedence logic
    │   ├── compiler.py                 # AST schema verifier and deadline ContextVar
    │   ├── llm.py                      # 4-tier LLM chain, quote masking, single-flight dedup, cache
    │   ├── english.py                  # Deterministic English condition/outcome parser
    │   └── vocabulary.py               # Published keyword-table phrase resolver
    ├── tests/                          # 38 unit and regression tests
    └── tools/
        ├── replay.py                   # Official Night 0 wave replay verifier
        └── benchmark.py                # 30-request concurrent burst benchmark
```

---

## 5. CI/CD and Verification

Every push to `main` triggers `.github/workflows/ci-cd.yml`:
1. Installs dependencies on Python 3.12 and runs all unit and regression tests (`python -m unittest discover -s tests -v`).
2. Boots the live HTTP server and verifies exact 7/7 replay against `fixtures/Night_Watch_Night_0.json`.
3. Builds and pushes `ghcr.io/mehedi26696/night-watch:latest` and `:sha-<commit>` for `linux/amd64`.

### Verification Highlights (Production Commit)
- **Unit & Regression Suite:** 38/38 passing (including OOO gap-timer preservation, `<8 s` hanging-LLM deadline enforcement, partial-batch recovery, single-flight dedup, session compaction, recursive projection, author clarifications, and prompt-injection masking).
- **Independent Oracle & Mutation QA:** 103,740/103,740 feature-oracle comparisons (0 mismatches), 49/49 end-to-end HTTP feature checks, 800/800 stateful ledger checks, 300/300 randomized AST round-trips, 14/14 targeted semantic mutants killed, 239/239 malformed fuzz inputs handled with zero unhandled exceptions.
- **Live Production Drills (`https://bytecity.dibbajothy.me`):** Official Night 0 replay 7/7 pass; 30-request concurrent rush-hour burst median ~206 ms / max ~221 ms; 5/5 live prompt-injection and exact-whitespace checks pass; live primary-outage failover drill verified automatic fallback to `server-443` with full 7/7 replay and automatic circuit recovery back to Azure Primary.

---

## 6. Local Setup & Running Tests

```bash
cd night-watch
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Optional: configure DeepSeek and/or Vertex AI keys in .env
cp .env.example .env

# Run service locally (http://127.0.0.1:8000)
python -m nightwatch
```

In a second terminal:

```bash
cd night-watch
python -m unittest discover -s tests -v
python tools/replay.py --url http://127.0.0.1:8000
python tools/benchmark.py --url http://127.0.0.1:8000
```

### Docker

```bash
cd night-watch
docker build -t night-watch .
docker run --rm -p 8000:8000 --env-file .env night-watch
```

---

## 7. Credits & Disclosures

- **Core Stack:** Python 3.12, `aiohttp`, Docker, Docker Compose, Caddy, NGINX, Traefik, k3s, Cloudflare Workers, Cloudflare Tunnel, GitHub Actions, GitHub Container Registry, Microsoft Azure.
- **AI Models & APIs Used at Runtime:**
  - DeepSeek API (`deepseek-flash`) -- primary spoken-rule-to-AST translator.
  - Google Cloud Vertex AI Express (`gemini-3.5-flash-lite` and `gemini-4-hydrogen`) -- secondary and tertiary fallback translators.
- **AI Development Tools Used:** AI coding assistants (Google Antigravity / Gemini, Claude, and Codex/GPT-class tools) were used during the contest window for code implementation, architecture review, automated QA harness generation, and security/fault-injection testing.
