"""``hotato improve``: an agent-driven loop that tunes one agent setting or
prompt file against the pinned-call suite and keeps the better one.

Each round a PROPOSER suggests a changed version of your config file (a prompt,
or a settings file); the suite (the pinned calls and optional caller variants,
:mod:`hotato.ab`) is replayed against your agent running with that candidate;
the candidate is kept only when its pass rate is higher than the best so far.
At the end hotato writes ``improve.patch`` (a unified diff of the original
against the best version) and the best file next to it. It never writes to your
config file, a vendor dashboard or any API: applying the patch is yours.

Proposers (``--proposer``):

* ``cmd:<command>``  a coding agent or script you run. It reads one JSON object
  on stdin (``config``, ``config_path``, ``failures``, ``history``, ``round``)
  and prints one JSON object ``{"config": "<the whole new file>", "rationale":
  "..."}``; ``{"config": null}`` ends the loop.
* ``llm``            the local model of :mod:`hotato.llm` (Ollama or llama.cpp).
* ``sweep:KEY=a,b,c[;KEY2=x,y]``  no model: try each value of a top-level (or
  dotted) key of a JSON config, one change at a time, from the best so far.

Your agent target must be a ``cmd:`` command, because it has to start with the
candidate: write ``{config}`` in the command where the candidate path goes, or
read the ``HOTATO_AGENT_CONFIG`` environment variable.
"""

from __future__ import annotations

import difflib
import json
import os
import subprocess
from typing import Any, Dict, List, Optional

from . import ab as _ab
from .errors import open_regular as _open_regular

__all__ = ["KIND", "VERSION", "run_improve", "sweep_proposer", "cmd_proposer",
           "llm_proposer", "make_proposer", "render_text", "unified_patch"]

KIND = "hotato.improve"
VERSION = 1
CONFIG_ENV = "HOTATO_AGENT_CONFIG"


# --------------------------------------------------------------- proposers --

def _get(d: Any, dotted: str):
    for part in dotted.split("."):
        if not isinstance(d, dict) or part not in d:
            raise ValueError(f"sweep: key {dotted!r} is not in the config")
        d = d[part]
    return d


def _set(d: Dict[str, Any], dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    for part in parts[:-1]:
        d = d[part]
    d[parts[-1]] = value


def _value(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return text


def sweep_proposer(spec: str):
    """``KEY=a,b,c;KEY2=x,y``: each proposal changes one key of a JSON config
    to the next untried value, starting from the best config so far."""
    grid: List[tuple] = []
    for part in filter(None, (p.strip() for p in spec.split(";"))):
        if "=" not in part:
            raise ValueError("--proposer sweep: write KEY=a,b,c (use ; between keys)")
        key, vals = part.split("=", 1)
        grid.extend((key.strip(), _value(v.strip())) for v in vals.split(",") if v.strip())
    if not grid:
        raise ValueError("--proposer sweep: no values given")
    state = {"i": 0}

    def propose(ctx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            cfg = json.loads(ctx["config"])
        except ValueError:
            raise ValueError("--proposer sweep needs a JSON config file")
        while state["i"] < len(grid):
            key, val = grid[state["i"]]
            state["i"] += 1
            if _get(cfg, key) == val:
                continue
            _set(cfg, key, val)
            return {"config": json.dumps(cfg, indent=2, sort_keys=False) + "\n",
                    "rationale": f"set {key} to {json.dumps(val)}"}
        return None

    return propose


def cmd_proposer(command: str, *, timeout: float = 600.0):
    from .replay import _split_command

    argv = _split_command(command)
    if not argv:
        raise ValueError("--proposer cmd: needs a command")

    def propose(ctx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            p = subprocess.run(argv, input=json.dumps(ctx), capture_output=True,
                               text=True, timeout=timeout)
        except subprocess.TimeoutExpired:       # its text holds the whole command
            raise ValueError(f"the proposer command did not finish within {timeout:g} s; "
                             "it must print one JSON object and exit") from None
        except OSError as exc:
            raise ValueError("the proposer command failed to run "
                             f"({exc.strerror or type(exc).__name__}); after cmd: comes a program "
                             "that can be found from here") from None
        if p.returncode != 0:
            raise ValueError(f"the proposer command exited {p.returncode}: {p.stderr.strip()[:200]}")
        try:
            out = json.loads(p.stdout)
        except ValueError:
            raise ValueError("the proposer command did not print one JSON object")
        if not isinstance(out, dict):
            raise ValueError("the proposer command did not print one JSON object")
        return out if out.get("config") is not None else None

    return propose


def llm_proposer():
    from . import llm as _llm

    def propose(ctx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        msg = (
            "You tune a voice agent's configuration so it holds more of its pinned "
            "turn-taking tests (not talking over the caller, yielding fast, no "
            "dead air). Here is the current configuration file:\n\n"
            f"{ctx['config']}\n\nTrials it fails now: {ctx['failures'] or 'none'}.\n"
            f"Earlier rounds: {json.dumps(ctx['history'])}.\n"
            'Reply with JSON only: {"config": "<the whole new file text>", '
            '"rationale": "<one sentence>"}. Change as little as possible. '
            'If nothing else is worth trying reply {"config": null}.')
        out = _llm.client().chat_json([{"role": "user", "content": msg}])
        if not isinstance(out, dict) or not isinstance(out.get("config"), (str, type(None))):
            raise ValueError("the local model did not return the config JSON")
        return out if out.get("config") is not None else None

    return propose


def make_proposer(spec: str):
    if spec == "llm":
        return llm_proposer()
    if spec.startswith("cmd:"):
        return cmd_proposer(spec[4:])
    if spec.startswith("sweep:"):
        return sweep_proposer(spec[6:])
    raise ValueError("--proposer must be cmd:<command>, llm or sweep:KEY=a,b")


# -------------------------------------------------------------- the loop ---

def unified_patch(original: str, best: str, name: str) -> str:
    return "".join(difflib.unified_diff(
        original.splitlines(keepends=True), best.splitlines(keepends=True),
        fromfile=f"a/{name}", tofile=f"b/{name}"))


def _rate(trials: Dict[str, Optional[bool]]) -> Optional[float]:
    scored = [v for v in trials.values() if v is not None]
    return (sum(1 for v in scored if v) / len(scored)) if scored else None


def _loses_on_scored(trials: Dict[str, Optional[bool]], reference: Dict[str, Optional[bool]]) -> bool:
    """Compare held counts on the same denominator, ignoring newly scored calls."""
    return sum(bool(trials[k]) - held for k, held in reference.items() if held is not None) < 0


def _run_suite(contracts, agent, cfg_path, out_dir, variants, seed, pace, noise=None):
    from .replay import _quote_path

    target = agent.replace("{config}", _quote_path(cfg_path))
    prior = os.environ.get(CONFIG_ENV)
    os.environ[CONFIG_ENV] = cfg_path
    try:
        replay = _ab._replay_opts(target, out_dir, pace, False)
        return _ab.collect_trials(contracts, replay, variants, seed, noise)
    finally:
        if prior is None:
            os.environ.pop(CONFIG_ENV, None)
        else:
            os.environ[CONFIG_ENV] = prior


def run_improve(contracts: str, config_path: str, agent: str, propose, *,
                rounds: int = 5, variants: int = 0, seed: Optional[int] = None,
                out_dir: str = "hotato-improve", pace: Optional[str] = None,
                confidence: float = 0.95,
                noise=None) -> Dict[str, Any]:
    """Run the loop; write ``improve.json``, ``improve.patch`` and the best
    config under ``out_dir``. Never touches ``config_path``."""
    if rounds < 1:
        raise ValueError("--rounds must be 1 or more")
    if noise:
        from . import noise_scenes as _scenes
        noise = _scenes.parse(noise)
        if not variants:
            raise ValueError("--noise needs --variants N: scenes are applied to the variants")
    if not agent.startswith("cmd:"):
        raise ValueError("improve needs a cmd: agent target (it has to start the "
                         "agent with each candidate config); put {config} in the command")
    if not os.path.isdir(contracts):
        raise ValueError(f"--contracts {contracts!r} is not a directory of pinned contracts")
    try:
        with _open_regular(config_path, "r", encoding="utf-8") as f:
            original = f.read()
    except OSError as exc:
        raise ValueError(f"cannot read --config {config_path!r}: {exc.strerror or exc}")
    name = os.path.basename(config_path)
    os.makedirs(out_dir, exist_ok=True)

    def stage(rnd: int, text: str) -> str:
        d = os.path.join(out_dir, f"round-{rnd:02d}")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    base_path = stage(0, original)
    base_trials = _run_suite(contracts, agent, base_path,
                             os.path.join(out_dir, "round-00", "replay"), variants, seed, pace, noise)
    base_rate = _rate(base_trials)
    if base_rate is None:
        raise ValueError("no trial of the suite could be scored on your current "
                         "config: fix the replay first (hotato prove --contracts "
                         "DIR --replay-agent TARGET)")
    best_text, best_rate, best_trials = original, base_rate, base_trials
    history: List[Dict[str, Any]] = [{"round": 0, "rate": round(base_rate, 4),
                                      "kept": True, "rationale": "your current config"}]
    for rnd in range(1, rounds + 1):
        if best_rate >= 1.0:
            break
        ctx = {"kind": "hotato.improve.propose", "round": rnd, "config": best_text,
               "config_path": name,
               "failures": sorted(k for k, v in best_trials.items() if v is False),
               "history": history}
        prop = propose(ctx)
        if prop is None:
            break
        text = prop["config"]
        if text == best_text:
            history.append({"round": rnd, "rate": None, "kept": False,
                            "rationale": "the proposal changed nothing"})
            continue
        cand_path = stage(rnd, text)
        trials = _run_suite(contracts, agent, cand_path,
                            os.path.join(out_dir, f"round-{rnd:02d}", "replay"),
                            variants, seed, pace, noise)
        if trials.keys() != base_trials.keys():
            history.append({"round": rnd, "rate": None, "kept": False,
                            "rationale": "not the same trials as in round 0"})
            continue
        # A trial the config to beat completed and this one did not (the agent
        # died, or said nothing) is a failure, never a smaller denominator.
        trials = {k: False if v is None and best_trials.get(k) is not None else v
                  for k, v in trials.items()}
        rate = _rate(trials)
        kept = rate is not None and rate > best_rate
        rationale = str(prop.get("rationale") or "")
        # A higher overall rate can hide a loss against the incumbent or,
        # after several changes in coverage, against round zero.
        if kept and any(_loses_on_scored(trials, ref) for ref in (best_trials, base_trials)):
            kept = False
            rationale += " (holds fewer of the trials that were judged before)"
        history.append({"round": rnd, "rate": None if rate is None else round(rate, 4),
                        "kept": kept, "rationale": rationale})
        if kept:
            best_text, best_rate, best_trials = text, rate, trials
    improved = best_text != original
    patch = unified_patch(original, best_text, name) if improved else ""
    with open(os.path.join(out_dir, "improve.patch"), "w", encoding="utf-8") as f:
        f.write(patch)
    best_file = os.path.join(out_dir, "best-" + name)
    with open(best_file, "w", encoding="utf-8") as f:
        f.write(best_text)
    result = {
        "kind": KIND, "version": VERSION, "agent": agent.split()[0],
        "config": name, "rounds_run": len(history) - 1,
        "improved": improved, "baseline_rate": round(base_rate, 4),
        "best_rate": round(best_rate, 4),
        "comparison": _ab.compare_trials(base_trials, best_trials, confidence=confidence),
        "history": history,
        "patch": os.path.join(out_dir, "improve.patch") if improved else None,
        "best_config": best_file,
        "note": ("improve.patch is a suggestion: hotato wrote nothing to your "
                 "config, your agent's vendor or any API. Apply it with "
                 "`patch -p1` or `git apply` after reading it, then run "
                 "hotato prove --contracts DIR --replay-agent TARGET. These calls "
                 "chose the config, so they cannot prove it: compare both "
                 "versions on calls that are not in this folder."
                 + (" " + _ab.VARIANTS_NOTE if variants else "")),
    }
    with open(os.path.join(out_dir, "improve.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
        f.write("\n")
    return result


def render_text(res: Dict[str, Any]) -> str:
    lines = [f"hotato improve: {res['config']}  ({res['rounds_run']} round(s))"]
    for h in res["history"]:
        rate = "n/a" if h["rate"] is None else f"{100 * h['rate']:.1f}%"
        mark = "kept" if h["kept"] else "dropped"
        lines.append(f"  round {h['round']}: {rate:>6}  {mark}  {h['rationale']}")
    if res["improved"]:
        c = res["comparison"]
        lines.append(f"pass rate {100 * res['baseline_rate']:.1f}% -> "
                     f"{100 * res['best_rate']:.1f}% "
                     f"(difference interval {100 * c['interval'][0]:+.1f} to "
                     f"{100 * c['interval'][1]:+.1f} points over {c['trials']} trials)")
        lines.append(f"patch: {res['patch']}")
    else:
        lines.append("no proposal beat your current config; nothing to patch.")
    lines.append(res["note"])
    return "\n".join(lines) + "\n"
