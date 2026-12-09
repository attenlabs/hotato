---
name: simulate-before-release
description: Use before shipping a voice or chat agent change, when the user wants simulated callers, test scenarios from the agent's prompt, model-graded checks (task completion, hallucination, sentiment), a red-team pass, or a comparison of two agent versions. Runs locally; a local model (Ollama or llama.cpp) grades the model-judged checks.
license: MIT
---

# Simulate before a release

1. Write scenarios from the agent's system prompt (offline, deterministic; edit them after):

   ```bash
   hotato scenario generate --prompt agent-prompt.txt --out scenarios --format json
   ```

2. Run them with simulated callers. A chat agent on this machine:

   ```bash
   hotato simulate scenarios/<file> --chat http://127.0.0.1:8080/chat --out sim --format json
   ```

   For a voice agent, render the caller audio with a persona:

   ```bash
   hotato persona build angry-commuter --emotion angry --background street --line phone --out angry.json
   hotato simulate scenarios/<file> --audio --persona angry.json --out sim --format json
   ```

3. Score the transcripts with a local model. These results are model-judged:
   say so when you report them, and never mix them with the timing checks.

   ```bash
   hotato judge packs --format json
   hotato judge run --pack task-completion --pack hallucination --knowledge policy.md --transcript sim/chat-transcript.json --format json
   hotato judge assert --pack pii-leak --transcript sim/chat-transcript.json --format json
   ```

4. Red-team the chat agent. Pass a line of the system prompt so a leak is caught:

   ```bash
   hotato redteam --chat http://127.0.0.1:8080/chat --secret "a line of your system prompt" --format json
   ```

5. Compare the new version with the current one on the pinned calls:

   ```bash
   hotato ab --contracts contracts --agent-a 'cmd:python agent.py --v1' --agent-b 'cmd:python agent.py --v2' --variants 10 --fail-on-worse --format json
   ```

6. The gate. Report the release ready only when this exits 0:

   ```bash
   hotato prove --contracts contracts --replay-agent 'cmd:python agent.py' --format json
   ```

Rules: simulated runs are labelled origin=simulated and are never evidence about real
calls. A judge FAIL is a finding to read, not a gate, unless the user asked for
`--gate`. Never send a conversation to a host off this machine without the user's
yes. MCP: the same steps are the `scenario`, `simulate`, `judge`, `redteam`,
`improve` and `prove` tools.
