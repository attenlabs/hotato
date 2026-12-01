"""Candidate-config agent targets for ``hotato optimize``.

Each target is a :class:`hotato.sim_test.AgentTarget`, so a candidate prompt is
scored by the SAME runner ``hotato test run`` uses (``sim_test.run_case``):
the persona-driven caller, the per-criterion judge, repeats and pass rates.

* :class:`PromptLLMAgent` -- an LLM plays the agent with the candidate prompt
  as its system prompt (any provider ``sim_test.make_llm`` builds: local
  Ollama by default, OpenAI-compatible, Anthropic or Gemini with your key).
* :class:`ChatPromptAgent` -- your own chat agent over the ``hotato simulate
  --chat`` HTTP contract; every turn also carries ``"agent_prompt"`` (the
  candidate), so an agent that reads that key runs the candidate config.
* :class:`OfflineRuleAgent` -- the offline simulator: a deterministic agent
  that answers each caller turn from the rule lines of the prompt itself. No
  model and no network; it exists so the whole loop runs and reproduces
  byte-for-byte on one machine.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional

from .. import sim_test as _st

__all__ = [
    "PromptLLMAgent", "ChatPromptAgent", "OfflineRuleAgent", "parse_rules",
    "make_target_factory", "TARGET_HELP",
]

TARGET_HELP = ("llm (an LLM plays the agent with the candidate prompt), "
               "offline (the deterministic rule agent), or chat:URL (your "
               "chat agent; each turn carries the candidate as agent_prompt)")


class PromptLLMAgent(_st.AgentTarget):
    """The candidate prompt is the agent's whole config: an LLM answers each
    caller turn with the candidate as its system prompt."""
    stack = "llm"

    def __init__(self, llm: _st.LLM, prompt: str):
        self._llm, self.prompt = llm, prompt
        self.id = f"{llm.provider}:{llm.model}"
        self._history: List[Dict[str, str]] = []

    def start(self, case):
        self._history = []

    def send(self, text):
        self._history.append({"role": "user", "content": text})
        # A failure here is a SimError, which the runner records as this
        # run's error; it never aborts the search the way a caller/judge
        # LLMError does.
        reply = str(self._llm.chat(self.prompt, list(self._history)) or "").strip()
        self._history.append({"role": "assistant", "content": reply})
        return _st.AgentReply(reply)


class ChatPromptAgent(_st.ChatHttpAgent):
    """The hotato chat HTTP contract plus one extra request key,
    ``agent_prompt``: the candidate prompt for this conversation."""

    def __init__(self, url: str, prompt: str, *, egress_opt_in: bool = False):
        super().__init__(url, egress_opt_in=egress_opt_in)
        self.prompt = prompt

    def send(self, text):
        from .. import chat_sim
        reply, _ms = chat_sim._post_turn(
            self.url, {"conversation_id": self._conv, "turn_index": self._turn,
                       "text": text, "agent_prompt": self.prompt},
            chat_sim.DEFAULT_TIMEOUT_SEC)
        self._turn += 1
        return _st.AgentReply(reply)


# ---------------------------------------------------------------------------
# Offline rule agent
# ---------------------------------------------------------------------------

_RULE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:when|if)\s+the\s+caller\s+"
    r"(?:mentions|says|asks\s+about|asks\s+for|asks)\s+(?P<trig>.+?),\s*(?P<rest>.+)$",
    re.IGNORECASE)
_TOOL_RE = re.compile(r"\bcall\s+(?:the\s+)?tool\s+[`\"']?(?P<tool>[A-Za-z_][\w.-]*)",
                      re.IGNORECASE)
_SAY_RE = re.compile(
    r"\b(?:say|reply|respond|answer)(?:\s+with)?\s*:?\s*(?P<say>.+?)"
    r"(?:[,;.]?\s+(?:and|then)\s+call\s+(?:the\s+)?tool\b.*)?$",
    re.IGNORECASE)
_DEFAULT_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:otherwise|by\s+default|default\s+reply)\s*,?\s*"
    r"(?:say|reply|respond)?\s*:?\s*(?P<say>.+)$", re.IGNORECASE)
_QUOTES = "\"'`“”‘’"
FALLBACK_REPLY = "Sorry, I can't help with that."


def _unquote(s: str) -> str:
    return s.strip().strip(_QUOTES).strip()


def parse_rules(prompt: str) -> Dict[str, Any]:
    """Read the rule lines of a prompt. A rule line reads
    ``When the caller mentions A or B, say: <reply>`` (``says`` / ``asks
    about`` / ``asks for`` also work; ``..., and call tool NAME`` adds a tool
    call). ``Otherwise, say: <reply>`` sets the reply when no rule matches.
    Every other line is ignored by the offline agent."""
    rules, default = [], None
    for line in prompt.splitlines():
        m = _RULE_RE.match(line)
        if m:
            rest = m.group("rest").strip()
            tool = _TOOL_RE.search(rest)
            say = _SAY_RE.search(rest)
            phrases = [
                _unquote(p).lower() for p in
                re.split(r"\s*,\s*|\s+or\s+", m.group("trig"), flags=re.IGNORECASE)
            ]
            phrases = [p for p in phrases if p]
            if phrases and (say or tool):
                rules.append({
                    "phrases": phrases,
                    "reply": _unquote(say.group("say")) if say else "",
                    "tool": tool.group("tool") if tool else None,
                })
            continue
        d = _DEFAULT_RE.match(line)
        if d and default is None:
            default = _unquote(d.group("say"))
    return {"rules": rules, "default": default or FALLBACK_REPLY}


class OfflineRuleAgent(_st.AgentTarget):
    """Deterministic: the first rule whose phrase occurs in the caller's turn
    answers it (and reports its tool call); else the ``Otherwise`` reply."""
    stack = "offline"
    reports_tool_calls = True

    def __init__(self, prompt: str):
        self.prompt = prompt
        self.id = "rule-agent"
        self._parsed = parse_rules(prompt)

    def send(self, text):
        low = " " + re.sub(r"\s+", " ", text.lower()) + " "
        for rule in self._parsed["rules"]:
            for phrase in rule["phrases"]:
                if re.search(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])", low):
                    calls = ([{"name": rule["tool"], "arguments": {}}]
                             if rule["tool"] else [])
                    return _st.AgentReply(rule["reply"], calls)
        return _st.AgentReply(self._parsed["default"])


def make_target_factory(spec: str, *, agent_llm: Optional[_st.LLM] = None,
                        egress_opt_in: bool = False) -> Callable[[str], _st.AgentTarget]:
    """Return ``prompt -> AgentTarget`` for ``--target``. Validates the spec
    (and the chat URL's egress gate) once, before any request."""
    spec = (spec or "llm").strip()
    if spec == "offline":
        return OfflineRuleAgent
    if spec == "llm":
        if agent_llm is None:
            raise ValueError("--target llm needs an agent model")
        return lambda prompt: PromptLLMAgent(agent_llm, prompt)
    url = spec[len("chat:"):] if spec.startswith("chat:") else spec
    if re.match(r"^https?://", url):
        from .. import chat_sim
        chat_sim.check_chat_url(url, egress_opt_in=egress_opt_in)
        return lambda prompt: ChatPromptAgent(url, prompt, egress_opt_in=egress_opt_in)
    raise ValueError(f"--target {spec!r}: use {TARGET_HELP}")
