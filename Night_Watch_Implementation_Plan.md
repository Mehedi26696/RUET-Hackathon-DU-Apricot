# Night Watch implementation plan

Build one HTTP service that reads the risk desk’s English rules, applies them in sequence order, and returns the bank’s decision and available balance on the same request. The first acceptance test is the official Night 0 replay. The remaining tests must exercise behavior that Night 0 never reaches.

## 1. Service contract

| Request | Planned behavior |
| --- | --- |
| `GET /health` | Return HTTP 200 and `{"status":"ok"}`. |
| `POST /decide` | Accept one event object. Return the decision, ordered reasons, ordered matched rule IDs and actions. Add the available balance and an explanation for each money event. Echo the required facts whenever the event reaches the rules. |
| Invalid request | Return the specified HTTP 400 error. Leave the sequence slot available for a corrected delivery. |
| Conflicting or stale delivery | Return HTTP 409 with `PAYLOAD_MISMATCH` for a different payload at a known sequence, or `STALE_SEQ` for a sequence already skipped. |
| Rule compilation failure | Return HTTP 422 with `COMPILATION_FAILED` and consume the sequence. A failed start keeps the opening configuration and ruleset default. A failed update keeps the previous live rules. |

Use Python 3.12 and aiohttp, with one process serving multiple sessions asynchronously. Keep balances in integer Taka. Use a local English compiler by default so ordinary decisions have no network dependency.

## 2. Build order

| Step | Deliverable | Acceptance check |
| --- | --- | --- |
| 1. Validate requests | Validate the envelope, all 15 event types, required nested fields, timestamps, enum values, amounts and account references. Distinguish an absent `first_seen` key from its permitted null value. | Invalid requests return the documented status and error. Correcting an invalid event at the same sequence succeeds. |
| 2. Order deliveries | Give each session its own next sequence number, pending requests, monotonic gap timer and completed-response cache. Duplicate pending requests share the eventual result. | Send 4 before 3, wait for both, and verify that 3 affected 4. Drop a sequence, wait the configured 1,500 ms and confirm that its late arrival is stale. |
| 3. Implement the ledger | Apply credits, frozen-account rejection, funds checks, rules, hourly hold capacity, freezes and settlement in the specified order. Reserve a held amount immediately. Credit an internal recipient only after approval or a LEGIT verdict. | A 30-request burst cannot overdraw the same account. A repeated verdict cannot release or capture money twice. A frozen account can receive a credit. |
| 4. Index history | Implement all 49 named history features and eight built-in facts. Keep per-entity rolling windows, distinct-value counts, running sums, maxima and latest-event values. | Check both window endpoints, floor rounding, the Dhaka date change, missing keys and inclusion of the current event. A new rule sees earlier valid events, including declined payments. |
| 5. Compile English | Preserve quoted strings, map desk phrases to the keyword table, then build a typed condition tree. Support all/any/not, lists, empty groups, comparisons, missing values, Unicode text matching, outcome-first wording and stop/continue. Compile only on starts and updates. | The two official phrasings produce the same condition. Swapping thresholds or rule IDs changes behavior according to the text. An undefined feature reads as missing. |
| 6. Assemble responses | Sort enabled rules by priority then ID. Evaluate until a matching stop rule. Echo every built-in or history fact read by any enabled rule, including rules after a stop, with null for a missing value. | Match the official Night 0 bodies. An early funds or freeze rejection bypasses rules. A capacity override preserves the matched IDs. |
| 7. Verify and package | Provide a real HTTP replay tool, independent edge-case tests, a burst benchmark, a Dockerfile and run instructions. | Rebuild from the package, run the test suite, replay Night 0 in its declared wave order, and record local latency together with the test conditions. |

**Agreed interpretation for multiple matches.** The PDFs specify evaluation order and stopping but leave the decision combination and duplicate reasons open. Use DECLINE > HOLD > APPROVE. Return each distinct fraud reason once in first-match order. Use `["NONE"]` when there is no fraud reason. Keep this logic in one place so an organizer clarification is easy to apply.

## 3. Project structure

```text
night-watch/
  README.md                         Setup, replay, benchmark and deployment
  requirements.txt                  HTTP dependency
  Dockerfile                        Single-process service
  .dockerignore                     Keep the build context small
  fixtures/
    Night_Watch_Night_0.json         Original public practice trace
  nightwatch/
    __init__.py
    __main__.py                     Start the service
    server.py                       HTTP routes and JSON error mapping
    schema.py                       Event schemas and validation
    sequencing.py                   Per-session ordering, gaps and duplicate replies
    ledger.py                       Balances, holds, verdicts and freezes
    features.py                     Fact catalog and per-entity history indexes
    vocabulary.py                   English phrases mapped to published keywords
    english.py                      Quoted values, comparisons and condition groups
    compiler.py                     Compile, replace or retain a live ruleset
    rules.py                        Typed conditions and multi-match evaluation
  tests/
    __init__.py
    test_rules.py                   Wording, operators, grouping and rule ordering
    test_features.py                Independent expected values and boundary cases
    test_service.py                 Validation, sequencing and ledger behavior
    test_http.py                    Real HTTP replay and concurrency checks
  tools/
    replay.py                       Compare every official delivery with its answer
    benchmark.py                    Measure latency under concurrent money requests
```

## 4. Exact Night 0 checkpoint

Start session S-014. Deliver sequence 2, then issue 4 and 3 as overlapping HTTP requests in that order. Wait for both before sending rules update 5. The transfer at sequence 6 is the first money decision.

| Field on sequence 6 | Expected |
| --- | --- |
| Decision and reason | `HOLD`, `["ACCOUNT_TAKEOVER"]` |
| Matched rules and actions | `["R-ATO-03"]`, `[]` |
| Available balance | 65,000 Taka |
| Echoed facts | `f.mins_since_sim_swap = 15`, `counterparty.is_new = true`, `f.out_count_10m = 0`, `f.failed_logins_45m = 2` |

The two failed logins happened before rule R-ATO-03 was installed. This proves why the history index must start with the night. The replay must also check the six ACK responses and all seven HTTP statuses.

## 5. Tests beyond the sample

- **Timing and isolation.** Run simultaneous nights with identical account IDs. While one waits on a gap, another must finish. Use event time for features and Dhaka hourly capacity, and elapsed wall time for missing deliveries.
- **Ledger and analyst decisions.** Cover insufficient funds, internal transfers, capacity exhaustion and the next hour, both verdicts, repeated verdicts, a verdict about a future or skipped sequence, and a FRAUD verdict on an approved or declined transfer.
- **Rule and fact accuracy.** Cover false versus the number zero, missing versus an empty string, negation of a missing comparison, case-sensitive equality, NFC and lowercase substring matching, empty lists, disabled rules and unsupported windows.
- **Load.** Send 30 concurrent eligible debits to one account and verify every response and the final balance. Measure median, p95 and maximum latency locally. Repeat against the public URL to include the host and network in the 8-second request budget.

## 6. Run and submission handoff

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m nightwatch
```

With the service running, use a second terminal for the replay and benchmark.

```bash
python tools/replay.py --url http://127.0.0.1:8000
python tools/benchmark.py --url http://127.0.0.1:8000
```

The contest asks for a public HTTPS base URL, a GitHub repository accessible to the organizer, and an explanation video. Use one always-on instance for the in-memory design. A restart loses active nights, and separate workers would keep different ledgers. Verify health and replay through the public URL before submitting. The supplied statement sets an 8-second response timeout, a 90-second initial health check and a 48-hour evaluation window.

The hidden nights and the separate Participant Guidelines were not supplied. Use the public fixture and independent tests to report precisely what was verified. The widest remaining uncertainty is unseen English phrasing.
