"""Leaderboard targets: one platform + agent config each, and how its calls are captured.

A targets file (``hotato.leaderboard.targets.v1``)::

    {
      "schema": "hotato.leaderboard.targets.v1",
      "targets": [
        {
          "id": "platform-a-default",
          "platform": "platform-a",
          "label": "Platform A",
          "config_rule": "default",
          "agent_config": {"llm": "...", "voice": "...", "overrides": []},
          "adapter": {"kind": "recordings", "dir": "captures/platform-a"}
        }
      ]
    }

``config_rule`` is ``"default"`` (every turn-taking setting at the platform's
default; ``agent_config.overrides`` must be empty) or ``"configured"`` (the
overrides list names every non-default setting). See
docs/LEADERBOARD-METHOD.md.

Adapters say where each call's two-channel recording comes from. None of them
opens a network connection from this module:

* ``synthetic`` -- the simulated agent of :mod:`hotato.leaderboard.sim`, from a
  ``profile`` mapping. Results are labelled ``origin: simulated``.
* ``recordings`` -- two-channel WAVs the operator captured beforehand, at
  ``<dir>/<scenario_id>/r<NN>.wav`` (``NN`` = repeat number from 01).
* ``command`` -- an operator-supplied capture command run once per call, without
  a shell. ``argv`` elements may contain ``{scenario_json}``, ``{stimulus_wav}``,
  ``{out_wav}``, ``{scenario_id}``, ``{repeat}`` and ``{target_id}``; the
  command must write the two-channel recording to ``{out_wav}``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from typing import Any, Dict, List

from ..errors import open_regular as _open_regular
from . import sim as _sim

__all__ = [
    "TARGETS_SCHEMA",
    "ADAPTER_KINDS",
    "CONFIG_RULES",
    "load_targets",
    "validate_targets",
    "config_sha256",
    "public_config",
    "capture",
    "example_targets",
]

TARGETS_SCHEMA = "hotato.leaderboard.targets.v1"
ADAPTER_KINDS = ("synthetic", "recordings", "command")
CONFIG_RULES = ("default", "configured")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PLACEHOLDERS = ("scenario_json", "stimulus_wav", "out_wav", "scenario_id",
                 "repeat", "target_id")
_TARGET_KEYS = {"id", "platform", "label", "config_rule", "agent_config",
                "adapter", "caller_channel", "agent_channel"}


def _str(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where} must be a non-empty string")
    return value


def _validate_adapter(adapter: Any, where: str, base_dir: str) -> Dict[str, Any]:
    if not isinstance(adapter, dict):
        raise ValueError(f"{where}.adapter must be a mapping with a 'kind'")
    kind = adapter.get("kind")
    if kind not in ADAPTER_KINDS:
        raise ValueError(f"{where}.adapter.kind must be one of {list(ADAPTER_KINDS)}, got {kind!r}")
    if kind == "synthetic":
        extra = sorted(set(adapter) - {"kind", "profile"})
        if extra:
            raise ValueError(f"{where}.adapter: unknown key(s) {extra}")
        return {"kind": kind, "profile": _sim.validate_profile(adapter.get("profile"))}
    if kind == "recordings":
        extra = sorted(set(adapter) - {"kind", "dir"})
        if extra:
            raise ValueError(f"{where}.adapter: unknown key(s) {extra}")
        d = _str(adapter.get("dir"), f"{where}.adapter.dir")
        return {"kind": kind, "dir": d,
                "_abs_dir": os.path.normpath(os.path.join(base_dir, d))}
    extra = sorted(set(adapter) - {"kind", "argv", "timeout_sec"})
    if extra:
        raise ValueError(f"{where}.adapter: unknown key(s) {extra}")
    argv = adapter.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
        raise ValueError(f"{where}.adapter.argv must be a non-empty list of strings")
    for a in argv:
        for name in re.findall(r"\{([^{}]*)\}", a):
            if name not in _PLACEHOLDERS:
                raise ValueError(f"{where}.adapter.argv: unknown placeholder {{{name}}}")
    timeout = adapter.get("timeout_sec", 600)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ValueError(f"{where}.adapter.timeout_sec must be a positive number")
    return {"kind": kind, "argv": list(argv), "timeout_sec": timeout}


def validate_targets(doc: Any, *, base_dir: str = ".") -> List[Dict[str, Any]]:
    """Validate a parsed targets document; return the normalized target list."""
    if not isinstance(doc, dict) or doc.get("schema") != TARGETS_SCHEMA:
        raise ValueError(f"targets file must be a mapping with schema {TARGETS_SCHEMA!r}")
    raw = doc.get("targets")
    if not isinstance(raw, list) or not raw:
        raise ValueError("'targets' must be a non-empty list")
    out, seen = [], set()
    for i, t in enumerate(raw):
        where = f"targets[{i}]"
        if not isinstance(t, dict):
            raise ValueError(f"{where} must be a mapping")
        extra = sorted(set(t) - _TARGET_KEYS)
        if extra:
            raise ValueError(f"{where}: unknown key(s) {extra}")
        tid = _str(t.get("id"), f"{where}.id")
        if not _ID_RE.fullmatch(tid):
            raise ValueError(f"{where}.id {tid!r} must match {_ID_RE.pattern}")
        if tid in seen:
            raise ValueError(f"duplicate target id {tid!r}")
        seen.add(tid)
        platform = _str(t.get("platform"), f"{where}.platform")
        rule = t.get("config_rule", "default")
        if rule not in CONFIG_RULES:
            raise ValueError(f"{where}.config_rule must be one of {list(CONFIG_RULES)}")
        agent_config = t.get("agent_config", {})
        if not isinstance(agent_config, dict):
            raise ValueError(f"{where}.agent_config must be a mapping")
        overrides = agent_config.get("overrides", [])
        if not isinstance(overrides, list):
            raise ValueError(f"{where}.agent_config.overrides must be a list")
        if rule == "default" and overrides:
            raise ValueError(
                f"{where}: config_rule 'default' allows no agent_config.overrides; "
                "use config_rule 'configured' and list every non-default setting")
        if rule == "configured" and not overrides:
            raise ValueError(
                f"{where}: config_rule 'configured' must list its non-default "
                "settings in agent_config.overrides")
        cc = t.get("caller_channel", 0)
        ac = t.get("agent_channel", 1)
        for name, v in (("caller_channel", cc), ("agent_channel", ac)):
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError(f"{where}.{name} must be an integer >= 0")
        if cc == ac:
            raise ValueError(f"{where}: caller_channel and agent_channel must differ")
        out.append({
            "id": tid,
            "platform": platform,
            "label": t.get("label") or platform,
            "config_rule": rule,
            "agent_config": agent_config,
            "caller_channel": cc,
            "agent_channel": ac,
            "adapter": _validate_adapter(t.get("adapter"), where, base_dir),
        })
    return out


def load_targets(path: str) -> List[Dict[str, Any]]:
    with _open_regular(path, "r", encoding="utf-8") as fh:
        try:
            doc = json.load(fh)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}: not valid JSON ({exc})") from exc
    return validate_targets(doc, base_dir=os.path.dirname(os.path.abspath(path)))


def public_config(target: Dict[str, Any]) -> Dict[str, Any]:
    """The target's configuration as published (no resolved local paths)."""
    adapter = {k: v for k, v in target["adapter"].items() if not k.startswith("_")}
    if adapter["kind"] == "command":
        adapter = {"kind": "command"}  # the capture command line is the operator's
    return {
        "platform": target["platform"],
        "config_rule": target["config_rule"],
        "agent_config": target["agent_config"],
        "caller_channel": target["caller_channel"],
        "agent_channel": target["agent_channel"],
        "adapter": adapter,
    }


def config_sha256(target: Dict[str, Any]) -> str:
    text = json.dumps(public_config(target), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def capture(target: Dict[str, Any], sc: Dict[str, Any], repeat: int, out_wav: str, *,
            battery_version: str, constants: Dict[str, Any], scenario_json: str,
            stimulus_wav: str) -> Dict[str, Any]:
    """Produce the two-channel recording for one call at ``out_wav``.

    Returns ``{"status": "captured"}`` or ``{"status": "missing" |
    "capture_failed", "reason": ...}``."""
    adapter = target["adapter"]
    kind = adapter["kind"]
    if kind == "synthetic":
        seed = _sim.derive_seed(battery_version, target["id"], sc["id"], repeat)
        timeline = _sim.simulate_call(
            sc, adapter["profile"], seed=seed,
            max_anchor_wait_sec=float(constants["max_anchor_wait_sec"]))
        _sim.render_call(timeline, out_wav,
                         sample_rate=int(constants["render_sample_rate"]), seed=seed)
        return {"status": "captured"}
    if kind == "recordings":
        src = os.path.join(adapter["_abs_dir"], sc["id"], f"r{repeat:02d}.wav")
        if not os.path.isfile(src):
            return {"status": "missing",
                    "reason": f"no recording at {os.path.join(adapter['dir'], sc['id'], f'r{repeat:02d}.wav')}"}
        shutil.copyfile(src, out_wav)
        return {"status": "captured"}
    values = {
        "scenario_json": scenario_json, "stimulus_wav": stimulus_wav,
        "out_wav": out_wav, "scenario_id": sc["id"], "repeat": str(repeat),
        "target_id": target["id"],
    }
    argv = [re.sub(r"\{([a-z_]+)\}", lambda m: values[m.group(1)], a)
            for a in adapter["argv"]]
    # The command's stderr goes to the operator's terminal; nothing it prints is
    # copied into the published results (they carry the exit code only). No pipe
    # is held open, so a grandchild process cannot stall the timeout.
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              timeout=adapter["timeout_sec"], check=False)
    except subprocess.TimeoutExpired:
        return {"status": "capture_failed",
                "reason": f"capture command timed out after {adapter['timeout_sec']} s"}
    except OSError as exc:
        return {"status": "capture_failed",
                "reason": f"capture command could not start ({type(exc).__name__})"}
    if proc.returncode != 0:
        return {"status": "capture_failed",
                "reason": f"capture command exited {proc.returncode}"}
    if not os.path.isfile(out_wav):
        return {"status": "capture_failed",
                "reason": "capture command exited 0 but wrote no recording"}
    return {"status": "captured"}


def example_targets() -> Dict[str, Any]:
    """A starter targets file: two simulated agents (runs offline as-is) and the
    shape of a recordings target to copy for a platform."""
    return {
        "schema": TARGETS_SCHEMA,
        "targets": [
            {
                "id": "sim-quick",
                "platform": "simulated",
                "label": "Simulated agent (quick yield)",
                "config_rule": "default",
                "agent_config": {"overrides": []},
                "adapter": {"kind": "synthetic", "profile": {
                    "yield_sec": 0.45, "endpoint_sec": 0.5, "reprompt_sec": 4.0,
                    "jitter_sec": 0.03}},
            },
            {
                "id": "sim-slow",
                "platform": "simulated",
                "label": "Simulated agent (slow yield)",
                "config_rule": "default",
                "agent_config": {"overrides": []},
                "adapter": {"kind": "synthetic", "profile": {
                    "yield_sec": 1.1, "endpoint_sec": 1.7, "reprompt_sec": None,
                    "stops_for_backchannel": True, "jitter_sec": 0.1}},
            },
        ],
    }
