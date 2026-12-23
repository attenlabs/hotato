# Environment variables

These settings configure local model access, contract reviewer display names,
signing keys, and notices for retired commands. Set them in the environment of the process
running hotato.

| Variable | What it changes | Default when unset | Commands affected |
| --- | --- | --- | --- |
| `HOTATO_LLM_API_KEY` | The API key sent to the configured OpenAI-compatible model server, if that server requires authentication. Explicit `api_key` arguments take precedence; this variable takes precedence over `api_key` in `llm.json`. | The `api_key` in `$HOTATO_HOME/llm.json` (`~/.hotato/llm.json` by default), or no key if none is configured. | Commands using `hotato.llm`, including `judge` without an explicit judge specification, model-backed scenario generation, `redteam`, and `improve`. |
| `HOTATO_JUDGE_MODEL` | The model used when the rubric evaluator constructs its default `OllamaJudge`. An explicitly supplied model, including one pinned in a rubric, takes precedence. | `qwen3:4b-instruct-2507-q4_K_M`. | Rubric evaluation using the default `OllamaJudge`. `hotato judge` normally uses `hotato.llm` instead; configure that path with `HOTATO_LLM_MODEL` or an explicit `--judge` specification. |
| `HOTATO_CLOUD_SCENARIO_JUDGE` | A model on the same machine that judges the plain-language lines of a saved scenario in the self-hosted app, as `ollama:http://127.0.0.1:PORT#MODEL` or `openai-compat:http://127.0.0.1:PORT/v1#MODEL`. Set it for the app and the worker. Only a loopback address is accepted, and that server gets the call's transcript. Unset, those lines are shown as not judged; `says:` lines and tool checks work without it. |
| `HOTATO_CLOUD_SCENARIO_JUDGE_KEY` | The key sent to an `openai-compat` scenario judge, if that server asks for one. |
| `HOTATO_REVIEWER` | The reviewer display name recorded in a newly created contract when no reviewer is supplied explicitly. It supplies a display name only; it does not count as an explicit reviewer for signing or human review attestation. | `unsigned`. | Contract creation, including `hotato pin` and the compatibility command `hotato contract create`; an explicit `--reviewer` takes precedence. |
| `HOTATO_ATTEST_KEY` | The shared HMAC key itself, not a path to it. It signs new contract bundles and checks the signature on existing ones. It also signs human label records and judge verdicts when no saved Ed25519 key is selected. A signed contract checked with a different key is reported as `tampered` and fails; checked with no key, it is reported as `unverified` and its result is unchanged. | The contents of `~/.hotato/attest.key`, or no key if that file is missing or empty. Signing is opt-in: without a key, contracts are created unsigned. | Signing: `pin`, `monitor pin`, `monitor promote`, `contract create`, `judge run`, and `suite run` when a rubric is judged. Checking: `prove --contracts`, `ab`, `pin --unpack`, and `contract verify`. |
| `HOTATO_SIGN_KEY_ID` | Which saved Ed25519 key signs human label records and judge verdicts: the name of a file in `~/.hotato/keys/`, without `.ed25519`. A selected key is used ahead of the shared HMAC key; if no key with that name is saved, the HMAC key is used when there is one. Contract bundle signatures always use the HMAC key. | The one key saved in `~/.hotato/keys/`. With none or several saved, no Ed25519 key is selected. | `pin`, `monitor pin`, `monitor promote`, and `contract create` when a named reviewer confirms the label, `judge run`, and `suite run` when a rubric is judged. |
| `HOTATO_NO_RETIRE_NOTICE` | Suppresses the one-line notice on stderr for a retired command when set to exactly `1`. Other values leave notices enabled. | Notices enabled. | Retired compatibility commands listed in [RETIRED.md](RETIRED.md). Command behavior and exit codes are unchanged. |

For model server URLs, model selection, and remote-server opt-in, see
[LOCAL-MODELS.md](LOCAL-MODELS.md). The shared model configuration resolves
each setting separately: explicit arguments, then environment variables, then
`llm.json`, then built-in defaults.

For judge specifications, see [JUDGE.md](JUDGE.md). For the public command
reference, including monitor alert settings, see [CLI.md](CLI.md).
