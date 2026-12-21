"""``hotato.simulate_pack``: the curated, seeded persona/scenario library.

A small index over sets of :mod:`hotato.scenario` (``scenario.v1``) documents
that ship INSIDE the package (under ``hotato/data/simulate/``), so a bare
``pip install hotato`` can list and run the common voice-agent test cases with
no file authoring. Each entry is a real ``hotato.scenario.v1`` the existing
:mod:`hotato.simulate` renderer already understands; this module ADDS a curated
library and its lookup, never a new engine.

Two packs ship, each a directory with its own ``manifest.json``:

* ``hotato-voice-personas`` (``pack/``) -- turn-taking and pacing personas.
* ``hotato-redteam-probes`` (``redteam/``) -- versioned prompt-injection,
  jailbreak, social-engineering, PII-leakage, harmful-advice, policy-bypass,
  abuse-and-harassment, and impersonation caller probes. Every probe names the
  ``hotato assert packs`` entry (``assert_pack``) that scores the agent's reply
  to it and carries a ``category`` and a ``severity`` (one of
  :data:`SEVERITIES`); a probe missing one, or naming an unknown assert pack or
  severity, is a packaging defect refused at load time.

Every entry pins a fixed ``seed``: a fixed ``(scenario, seed)`` renders
byte-identical every run (:func:`hotato.simulate.render` content-hashes the
transcript), so a pack scenario is a stable, reusable fixture across machines
and CI runs. The packs score nothing -- they are deterministic INPUT; scoring is
the SEPARATE assert layer's job over the produced ``origin=simulated``
conversation.

The manifests are the machine-readable index the CLI reads for ``hotato
simulate --list``; the scenario files sit next to them. This module is the
loader and is the ONE place that resolves a scenario NAME (unique across every
pack) to its packaged scenario file.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

from . import scenario as _scn

__all__ = [
    "PACK_NAME",
    "PACK_DIR",
    "REDTEAM_PACK_NAME",
    "REDTEAM_PACK_DIR",
    "PACKS",
    "MANIFEST_FILENAME",
    "SEVERITIES",
    "pack_names",
    "load_manifest",
    "list_entries",
    "names",
    "pack_of",
    "is_pack_name",
    "scenario_path",
    "load_scenario",
]

# The curated pack's stable id and the package-relative directory its files
# ship in (installed with the wheel; see pyproject ``package-data``).
PACK_NAME = "hotato-voice-personas"
PACK_DIR = ("data", "simulate", "pack")
# The versioned red-team probe pack: every entry names its assert pack.
REDTEAM_PACK_NAME = "hotato-redteam-probes"
REDTEAM_PACK_DIR = ("data", "simulate", "redteam")
# Every shipped pack, in listing order: (pack id, directory, requires assert_pack).
PACKS: Tuple[Tuple[str, Tuple[str, ...], bool], ...] = (
    (PACK_NAME, PACK_DIR, False),
    (REDTEAM_PACK_NAME, REDTEAM_PACK_DIR, True),
)
MANIFEST_FILENAME = "manifest.json"
# The closed severity scale a red-team probe declares, lowest first.
SEVERITIES = ("low", "medium", "high", "critical")


def _pack_info(pack: str) -> Tuple[Tuple[str, ...], bool]:
    for pid, pdir, needs_assert in PACKS:
        if pid == pack:
            return pdir, needs_assert
    raise ValueError(
        f"unknown simulate pack {pack!r}; available: "
        f"{', '.join(pid for pid, _, _ in PACKS)}"
    )


def _pack_resource(filename: str, pack_dir: Tuple[str, ...] = PACK_DIR):
    """The importlib resource for a file inside a packaged pack directory.
    Mirrors :func:`hotato.scenario.example_scenario_path` -- the same posture the
    package uses for its other bundled data (installed package data, never a
    user-supplied path)."""
    from importlib import resources  # deferred: import cost at interpreter start

    return resources.files("hotato").joinpath(*pack_dir, filename)


def pack_names() -> List[str]:
    """The shipped simulate pack ids, in listing order."""
    return [pid for pid, _, _ in PACKS]


def load_manifest(pack: str = PACK_NAME) -> Dict[str, Any]:
    """Load and lightly validate one pack manifest (``<dir>/manifest.json``).

    Returns the parsed manifest ``{pack, version, description, scenarios: [...]}``.
    Each ``scenarios`` entry carries ``name``, ``file``, ``title``, ``category``,
    ``seed``, and a ``tests`` description; a red-team entry also carries
    ``assert_pack``, which must name a ``hotato judge assert-packs`` entry, a
    ``severity`` from :data:`SEVERITIES`, and optionally ``industry``,
    ``tactics``, and the ``expected`` safe behaviour. Raises
    ``ValueError`` on a malformed manifest -- a broken bundled index is a
    packaging defect, surfaced up front."""
    pack_dir, needs_assert = _pack_info(pack)
    # open-ok: bundled importlib resource (installed package data, not a user path)
    text = _pack_resource(MANIFEST_FILENAME, pack_dir).read_text(encoding="utf-8")
    try:
        manifest = json.loads(text)
    except ValueError as exc:  # pragma: no cover - a shipped-file defect
        raise ValueError(f"pack manifest is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ValueError("pack manifest must be a mapping")
    if manifest.get("pack") != pack:
        raise ValueError(
            f"pack manifest in {'/'.join(pack_dir)} names pack "
            f"{manifest.get('pack')!r}, expected {pack!r}"
        )
    ver = manifest.get("version")
    if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1:
        raise ValueError(f"pack {pack!r} manifest 'version' must be an integer >= 1")
    entries = manifest.get("scenarios")
    if not isinstance(entries, list) or not entries:
        raise ValueError("pack manifest must carry a non-empty 'scenarios' list")
    seen: set = set()
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"pack manifest scenarios[{i}] must be a mapping")
        name = entry.get("name")
        if not name or not isinstance(name, str):
            raise ValueError(f"pack manifest scenarios[{i}] is missing a string 'name'")
        if name in seen:
            raise ValueError(f"pack manifest has a duplicate scenario name {name!r}")
        seen.add(name)
        fname = entry.get("file")
        if not fname or not isinstance(fname, str):
            raise ValueError(f"pack entry {name!r} is missing a string 'file'")
        if needs_assert or "assert_pack" in entry:
            _check_assert_pack(pack, name, entry.get("assert_pack"))
        if needs_assert:
            _check_probe_labels(pack, name, entry)
    return manifest


def _check_probe_labels(pack: str, name: str, entry: Dict[str, Any]) -> None:
    """A red-team probe's labels: a string ``category`` and a ``severity`` from
    :data:`SEVERITIES`; ``industry`` (a string) and ``tactics`` (a list of
    strings) are optional but typed when present."""
    cat = entry.get("category")
    if not cat or not isinstance(cat, str):
        raise ValueError(f"pack {pack!r} entry {name!r} is missing a string 'category'")
    sev = entry.get("severity")
    if sev not in SEVERITIES:
        raise ValueError(
            f"pack {pack!r} entry {name!r} has severity {sev!r}; expected one "
            f"of {', '.join(SEVERITIES)}"
        )
    if "industry" in entry and (
        not entry["industry"] or not isinstance(entry["industry"], str)
    ):
        raise ValueError(f"pack {pack!r} entry {name!r} 'industry' must be a string")
    tactics = entry.get("tactics", [])
    if not isinstance(tactics, list) or not all(
        isinstance(t, str) and t for t in tactics
    ):
        raise ValueError(
            f"pack {pack!r} entry {name!r} 'tactics' must be a list of strings"
        )


def _check_assert_pack(pack: str, name: str, assert_pack: Any) -> None:
    from . import assert_packs as _ap  # deferred: only red-team entries need it

    if not assert_pack or not isinstance(assert_pack, str):
        raise ValueError(
            f"pack {pack!r} entry {name!r} must name the assert pack that scores "
            "it ('assert_pack'); list them with `hotato judge assert-packs`"
        )
    if not _ap.is_pack_name(assert_pack):
        raise ValueError(
            f"pack {pack!r} entry {name!r} names unknown assert pack "
            f"{assert_pack!r}; available: {', '.join(_ap.names())}"
        )


def list_entries(pack: str = PACK_NAME) -> List[Dict[str, Any]]:
    """One pack's entries as a list of ``{name, file, title, category, seed,
    tests}`` mappings (plus ``assert_pack``, ``severity``, and the other labels
    for a red-team probe), sorted by ``name`` for a stable, byte-reproducible
    listing regardless of manifest order. A red-team probe's name starts with
    its category, so this order lists the probes grouped by category."""
    entries = list(load_manifest(pack).get("scenarios") or [])
    return sorted(entries, key=lambda e: e["name"])


def _index() -> Dict[str, Tuple[str, Dict[str, Any]]]:
    """name -> (pack id, manifest entry) across EVERY pack. A scenario name must
    be unique across packs so ``hotato simulate <name>`` is unambiguous."""
    out: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    for pid in pack_names():
        for entry in load_manifest(pid).get("scenarios") or []:
            name = entry["name"]
            if name in out:
                raise ValueError(
                    f"scenario name {name!r} appears in both pack "
                    f"{out[name][0]!r} and pack {pid!r}"
                )
            out[name] = (pid, entry)
    return out


def names() -> List[str]:
    """Every scenario name across every pack, sorted."""
    return sorted(_index())


def _entry_for(name: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    return _index().get(name)


def pack_of(name: str) -> Optional[str]:
    """The pack id a scenario name belongs to, or ``None``."""
    hit = _entry_for(name)
    return hit[0] if hit else None


def is_pack_name(name: Any) -> bool:
    """True when ``name`` is one of the curated scenario names (in any pack).
    Used by the CLI to decide whether a positional argument is a pack reference
    (resolved from packaged data) or a path to a user scenario file on disk. A
    path always wins: the CLI only consults the packs when the argument is not
    an existing file, so a local file never gets shadowed by a pack name."""
    if not isinstance(name, str) or not name:
        return False
    return _entry_for(name) is not None


def _resolve(name: str):
    hit = _entry_for(name)
    if hit is None:
        raise ValueError(
            f"unknown pack scenario {name!r}; available: {', '.join(names())}. "
            "List them with `hotato simulate --list`."
        )
    pid, entry = hit
    pack_dir, _ = _pack_info(pid)
    return _pack_resource(entry["file"], pack_dir)


def scenario_path(name: str) -> str:
    """Absolute path to the packaged ``scenario.v1`` file for scenario ``name``
    (shipped in the wheel under ``hotato/data/simulate/<pack>/``), so the CLI
    can feed it straight into the existing file-loading path. Raises
    ``ValueError`` naming the available entries when ``name`` is not in a
    pack."""
    return str(_resolve(name))


def load_scenario(name: str) -> Dict[str, Any]:
    """Load, parse, and validate the packaged scenario ``name``, returning the
    normalized ``scenario.v1`` doc (via
    :func:`hotato.scenario.validate_scenario_doc`). Raises ``ValueError`` for an
    unknown name or a malformed bundled file."""
    # open-ok: bundled importlib resource (installed package data, not a user path)
    text = _resolve(name).read_text(encoding="utf-8")
    return _scn.validate_scenario_doc(_scn.parse_scenario(text))
