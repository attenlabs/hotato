"""``hotato optimize``: the self-improve loop.

Two search spaces over one agent, both scored on the agent's own cases:

* the PROMPT (:mod:`.prompt_search`): reflective, targeted edits proposed from
  the failing runs' transcripts and verdicts, kept on a per-case Pareto set,
  scored through the ``hotato test run`` scenario runner against a candidate
  config target (:mod:`.targets`);
* the platform's INTERRUPTION SETTINGS (:mod:`.turn_search`): fix-plan steps
  and bounds, ranked against pinned contracts by the offline
  interruption-gate model.

The result is a ``hotato.optimize.v1`` document (:mod:`.report`) plus an
audit log of every candidate (:mod:`.audit`). Nothing is applied.
"""

from .audit import AuditLog
from .prompt_search import apply_edits, load_prompt_cases, pareto_front, run_prompt_search
from .report import SCHEMA, build_document, render_text, write_outputs
from .targets import OfflineRuleAgent, PromptLLMAgent, make_target_factory, parse_rules
from .turn_search import cases_from_contracts, load_turn_cases, run_turn_search

__all__ = [
    "SCHEMA", "AuditLog", "apply_edits", "load_prompt_cases", "pareto_front",
    "run_prompt_search", "build_document", "render_text", "write_outputs",
    "OfflineRuleAgent", "PromptLLMAgent", "make_target_factory", "parse_rules",
    "cases_from_contracts", "load_turn_cases", "run_turn_search",
]
