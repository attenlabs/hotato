# Load tests

`hotato load` runs a declared workload against a voice agent and judges it against declared limits: how many calls at once, how fast calls arrive, how the stages ramp, the latency percentiles, and the failure rate. It needs no install beyond hotato.

```
hotato load caller run PLAN.json --out DIR --target-ws ws://127.0.0.1:8765/
hotato load caller verify DIR
hotato load telephony run PLAN.json --out DIR
hotato load telephony verify DIR
```

| Family | What each call is | Transport |
|---|---|---|
| `caller` | a full caller program (script or local model) | the WebSocket caller sidecar (`--target-ws`) |
| `telephony` | a provider call lifecycle | the provider named in the plan (`local` for a dry run) |

A run writes one package: `summary.json` (or `result.json` for `caller`) with per-stage and total counts, p50, p95 and max for scheduling delay, creation and terminal time, the dropped-start rate and the completion rate, plus one child package per started call and an HTML report. `verify` recomputes every number and the verdict from the children, offline.

`run` exit codes: 0 every declared limit held, 1 a limit failed, 2 the plan was refused, the package did not verify, or no limit was declared (a run with no limits is inconclusive). `verify` checks integrity, not whether the workload passed: 0 for a verified package, 2 otherwise.

Remote targets need `--allow-remote` and a `safety.remote_execution` block (endpoint, `max_calls`, `external_cost_state`, and the fixed acknowledgement phrase `I_ACCEPT_REMOTE_CALL_SIDE_EFFECTS_AND_UNOBSERVABLE_EXTERNAL_COST`). A `--target-ws` that is not a loopback address, run without `--allow-remote`, is refused before any call is scheduled: exit 2, no package written. Header secrets come only from `--header-env HEADER=ENV_VAR`; they are never written to a package. A concurrent load over one LiveKit room is not supported; use a sidecar.


Hotato schedules calls in either a closed concurrency model or an open arrival
model. It preserves one verifiable child package per started call. Provider
completion, delivered-media evidence, tool/state evidence, scheduling loss,
and recovery remain separate measurements.

## Caller plan

```json
{
  "schema": "hotato.caller-load-plan.v1",
  "id": "checkout-load",
  "caller_plan": {"schema": "hotato.caller-plan.v1", "id": "book", "mode": "scripted", "start": "bye",
    "nodes": [{"id": "bye", "type": "hangup", "reason": "scenario_complete"}],
    "limits": {"max_duration_ms": 5000, "max_cost_microusd": 0}},
  "stages": [
    {"id": "warm", "model": "closed", "concurrency": 2, "calls": 10},
    {"id": "ramp", "model": "closed", "concurrency": 10, "calls": 50},
    {"id": "spike", "model": "open", "arrival_rate_per_second": 4, "duration_seconds": 30, "max_in_flight": 40}
  ],
  "slos": {"min_completion_rate": 0.99, "max_p95_duration_ms": 8000, "max_dropped_start_rate": 0.01}
}
```

Limits for a caller plan: `min_completion_rate`, `max_p95_duration_ms`, `max_p95_scheduling_delay_ms`, `max_dropped_start_rate`, `max_blocked_error_rate`, `min_child_verification_rate`, `min_evidence_complete_rate`.

## Telephony plan

```json
{
  "schema": "hotato.load-plan.v2",
  "id": "refund-release",
  "call": {
    "schema": "hotato.telephony-call.v1",
    "id": "base",
    "provider": "vapi",
    "to": "+15551234567",
    "agent_id": "agent-id",
    "phone_number_id": "phone-id"
  },
  "stages": [
    {"name": "warm", "phase": "warmup", "model": "closed", "concurrency": 2, "calls": 10},
    {"name": "spike", "phase": "spike", "model": "open", "arrival_rate_per_second": 4, "duration_seconds": 30, "max_in_flight": 40},
    {"name": "recover", "phase": "recovery", "model": "closed", "concurrency": 4, "calls": 20}
  ],
  "safety": {
    "max_calls": 150,
    "estimated_cost_per_call_usd": 0.05,
    "max_estimated_cost_usd": 7.50,
    "allowed_destinations": ["+1555"],
    "stop_file": ".hotato/STOP"
  },
  "slos": {
    "max_dropped_start_rate": 0.01,
    "max_p95_scheduling_delay_seconds": 0.25,
    "min_lifecycle_completion_rate": 0.99,
    "min_evidence_complete_rate": 0.99
  }
}
```

An open stage does not queue work when its generator is saturated. It records a
`generator_saturated` dropped start so coordinated omission remains visible.
Closed stages keep a fixed number of calls in flight and start a replacement
only after one finishes.

The safety block is evaluated before a provider call. Twilio, Vapi, Retell, and Telnyx
workloads require a v2 plan with a positive per-call estimate, a positive total
budget, and a non-empty destination allowlist. Omitting any one refuses the
workload before the first provider request. Destination prefixes, a hard call
ceiling, and an operator stop file bound execution. Hotato performs zero
automatic create retries because the provider-neutral interface has no shared
idempotency guarantee.

Each `calls/*/manifest.json` binds redacted lifecycle receipts and any evidence
export to the provider, provider-namespaced call pseudonym, normalized call
digest, and normalized workload digest. The four evidence states are
`PRESENT`, `MISSING`, `UNSUPPORTED`, and `UNOBSERVABLE`. `PRESENT` requires a
content digest and an explicit authority for every lane; a bare string cannot
satisfy an evidence SLO. `min_evidence_complete_rate` is stricter than artifact
presence: all three non-lifecycle lanes must be `PRESENT` and carry either
`measured` or `signed_attestation` authority, with
`eligible_for_execution_claim=true`. Provider-, sidecar-, target-, and
unverified reports remain portable evidence but cannot satisfy that execution
evidence SLO. A provider-reported completed call can satisfy lifecycle
completion while evidence completeness remains zero.

`hotato load telephony verify DIR` hashes every child and recomputes per-stage and aggregate
metrics, recovery windows, SLO rows, the HTML report, overall status, and exit
code from `observations.jsonl` plus the bound, non-secret
`verification-plan.json`. It rejects missing/duplicate observations, swapped
child references, extra artifacts, invalid evidence states, and a summary that
has merely been rehashed after its verdict changed. No network or model is
required.

The package hashes establish internal identity and consistency. They do not
authenticate who produced a directory: a party able to replace every artifact
can construct a different, internally consistent package. Preserve the package
in an access-controlled artifact store or attach an external organization
signature before using publisher identity as a trust decision.

Fault schedules require a call controller that exposes the named injection.
Unsupported injection produces an explicit call error; it is never simulated
silently. Recovery is measured from the end of the declared fault window to the
first later successful lifecycle observation and stays separate from quality.
