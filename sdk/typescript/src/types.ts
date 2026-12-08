/**
 * Typed interfaces for the hotato CLI JSON contract.
 *
 * Every interface here mirrors, field for field, the JSON a specific
 * `hotato <command> --format json` invocation emits. The shapes were written
 * by hand from output captured against hotato 1.6.2 running the bundled demo
 * fixtures; the captured documents live in `test/fixtures/` and pin these
 * types in the test suite. Field names keep the CLI's snake_case so a value
 * seen in a terminal, a CI log, and this SDK reads identically.
 */

/* ------------------------------------------------------------------ *
 * Shared                                                              *
 * ------------------------------------------------------------------ */

/** Voice stacks the CLI accepts for `--stack`. */
export type HotatoStack =
  | "generic"
  | "vapi"
  | "twilio"
  | "livekit"
  | "pipecat"
  | "retell";

/**
 * The JSON document hotato prints on stdout for a refusal (exit code 2)
 * in `--format json` mode.
 */
export interface ErrorEnvelope {
  tool: "hotato";
  schema_version: string;
  ok: false;
  /** Machine-readable refusal class, e.g. "usage_error", "file_not_found". */
  error_code: string;
  /** Human-readable reason for the refusal. */
  message: string;
  exit_code: number;
}

/* ------------------------------------------------------------------ *
 * hotato run --suite --format json                                    *
 * ------------------------------------------------------------------ */

/** The scoring engine block on every suite envelope. */
export interface EngineInfo {
  name: string;
  version: string;
  upstream: string;
}

/** The self-describing measurement-scope block on every suite envelope. */
export interface SuiteLimits {
  method: string;
  accuracy_claim: null;
  reproducible: string;
  ceiling: string;
  best_input: string;
  does_not_do: string[];
  scope: string;
  offline: string;
}

export interface SuiteSummary {
  events: number;
  passed: number;
  failed: number;
  regression: boolean;
}

/** Pass/fail verdict for one scenario event. */
export interface SuiteVerdict {
  passed: boolean;
  did_yield: boolean;
  seconds_to_yield: number | null;
  talk_over_sec: number;
  reasons: string[];
}

/** Frame-level measurement detail for one scenario event. */
export interface SuiteMeasurements {
  caller_onset_sec: number;
  agent_talking_at_onset: boolean;
  hop_sec: number;
  notes: string;
  onset_requested_sec: number | null;
  onset_frame_index: number;
  onset_effective_sec: number;
  yield_frame_index: number | null;
  decision_margin_sec: number | null;
  decision_margin_hops: number | null;
  boundary_sensitive: boolean;
}

export interface BargeInSignal {
  did_yield: boolean;
  time_to_yield_sec: number | null;
  talk_over_sec: number;
}

export interface LatencySignal {
  response_gap_sec: number | null;
  premature_start_sec: number | null;
}

export interface EchoSignal {
  coherence: number | null;
  lag_sec: number | null;
  echo_suspected: boolean;
}

export interface SuiteSignals {
  barge_in: BargeInSignal;
  latency: LatencySignal;
  echo: EchoSignal;
}

/** A concrete config parameter a fix suggestion points at. */
export interface FixKnob {
  stack: string;
  parameter: string;
  direction: string;
  trade_off: string;
}

/**
 * Where a failure needs a capability layer rather than a config knob,
 * the fix carries this pointer instead of a `knob`.
 */
export interface FixPointer {
  layer: string;
  what: string;
  honest_scope: string;
}

/** Fix suggestion attached to a failing event (null on a passing event). */
export interface EventFix {
  fix_class: string;
  title: string;
  detail: string;
  knob: FixKnob | null;
  pointer: FixPointer | null;
}

/** One row of the suite-level `fix_map` (one entry per failing event). */
export interface FixMapEntry extends EventFix {
  event_id: string;
  scenario_id: string;
}

/** Battery-level diagnosis emitted when the failure pattern crosses events. */
export interface SuiteFunnel {
  reason: string;
  pointer: FixPointer;
}

export interface AudioProvenanceSide {
  role: string;
  path: string;
  sha256: string;
  pcm_sha256: string;
  sample_rate: number;
  num_samples: number;
  duration_sec: number;
}

export interface AudioProvenance {
  schema_version: string;
  sha256: string;
  sides: AudioProvenanceSide[];
}

/** One scored scenario event in a suite run. */
export interface SuiteEvent {
  event_id: string;
  scenario_id: string;
  title: string;
  category: "should_yield" | "should_not_yield";
  expected_yield: boolean;
  verdict: SuiteVerdict;
  measurements: SuiteMeasurements;
  signals: SuiteSignals;
  fix: EventFix | null;
  audio_provenance: AudioProvenance;
  expected_yield_explicit: boolean;
}

/**
 * `hotato run --suite [NAME] --scenarios DIR --audio DIR --format json`.
 *
 * Exit code 0 (every event passed) and exit code 1 (at least one event
 * failed, `summary.regression` true) both emit this document; the CLI
 * records which inside it as `exit_code`.
 */
export interface SuiteResult {
  tool: "hotato";
  schema_version: string;
  mode: "suite";
  stack: string;
  offline: boolean;
  engine: EngineInfo;
  limits: SuiteLimits;
  summary: SuiteSummary;
  events: SuiteEvent[];
  fix_map: FixMapEntry[];
  funnel: SuiteFunnel | null;
  exit_code: number;
  suite: string;
}

/* ------------------------------------------------------------------ *
 * hotato contract verify DIR --format json                            *
 * ------------------------------------------------------------------ */

export interface ContractMeasurement {
  did_yield: boolean;
  seconds_to_yield: number | null;
  talk_over_sec: number;
}

/** Re-verification result for one `<id>.hotato` contract bundle. */
export interface ContractResult {
  id: string;
  dir: string;
  expect: "yield" | "hold";
  passed: boolean;
  scorable: boolean;
  verdict_eligible: boolean;
  verdict_ineligible_reason: string | null;
  not_scorable_reason: string | null;
  measurement: ContractMeasurement;
  authenticity: string;
  authenticated: boolean;
  authenticity_reason: string;
  /**
   * Embedded-assertions block: null when the contract carries none, and the
   * per-assertion result object when it does (its shape follows the
   * contract's own `assertions` block; see docs/CONTRACTS.md).
   */
  assertions: unknown;
}

/**
 * The full batch document `hotato contract verify DIR --format json`
 * prints on stdout. `summary.passed` / `summary.failed` are counts.
 */
export interface ContractVerifyReport {
  tool: "hotato";
  kind: "contract-verify";
  schema_version: string;
  offline: boolean;
  dir: string;
  count: number;
  results: ContractResult[];
  summary: { passed: number; failed: number };
  tampered: number;
  refused: number;
  assertions_failed: number;
  exit_code: number;
}

/**
 * What `verifyContracts()` resolves with. Exit code 1 (a contract regressed)
 * is a verification result, so it resolves rather than throws: `passed` is
 * `exitCode === 0`, and `report` is the CLI's JSON document verbatim.
 */
export interface ContractVerifyResult {
  passed: boolean;
  exitCode: 0 | 1;
  report: ContractVerifyReport;
}
