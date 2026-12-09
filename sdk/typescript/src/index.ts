/**
 * @hotato/sdk: typed TypeScript client for the hotato CLI JSON contract.
 *
 * The CLI's `--format json` output is the contract; these functions spawn
 * `hotato`, decode its exit code, and return that JSON typed. Start with
 * `runSuite` and `verifyContracts`.
 */

export {
  decodeCliJson,
  execHotato,
  runSuite,
  verifyContracts,
  type HotatoOptions,
  type RunSuiteOptions,
  type VerifyContractsOptions,
} from "./client.js";

export { HotatoError, RefusalError, type CliOutcome } from "./errors.js";

export type {
  AudioProvenance,
  AudioProvenanceSide,
  BargeInSignal,
  ContractMeasurement,
  ContractResult,
  ContractVerifyReport,
  ContractVerifyResult,
  EchoSignal,
  EngineInfo,
  ErrorEnvelope,
  EventFix,
  FixKnob,
  FixMapEntry,
  FixPointer,
  HotatoStack,
  LatencySignal,
  SuiteEvent,
  SuiteFunnel,
  SuiteLimits,
  SuiteMeasurements,
  SuiteResult,
  SuiteSignals,
  SuiteSummary,
  SuiteVerdict,
} from "./types.js";
