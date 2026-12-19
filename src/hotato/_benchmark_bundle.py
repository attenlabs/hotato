"""Portable benchmark bundles. Replay reads published bytes, never re-renders."""
import json
import math
import platform
import shutil
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from . import __version__
from . import benchmark as bench
from ._benchmark_sweep import SEEDS, STEPS, render, step_name
from ._engine.score import ScoreConfig
from .core import _read_wav
from .errors import open_regular
from .synth import _raw_sha256


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _load(path):
    with open_regular(path, encoding="utf-8", mode="r") as f:
        data = json.load(f, object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise ValueError(f"expected JSON object in {path.name}")
    json.dumps(data, allow_nan=False)  # also catches overflow to infinity
    return data


def _write(path, data):
    text = json.dumps(data, sort_keys=True, indent=2, allow_nan=False)
    path.write_bytes((text + "\n").encode())


def _copy(src, dst):
    with open_regular(src) as reader, dst.open("xb") as writer:
        shutil.copyfileobj(reader, writer)


def _prepare(inputs, args):
    inputs.mkdir()
    if args.scenarios:
        for label in sorted(Path(args.scenarios).iterdir()):
            if label.suffix != ".json" or label.name == "manifest.json":
                continue
            sid = _load(label)["id"]
            name = sid + args.suffix
            if not sid or any(c in name for c in "/\\:"):
                raise ValueError("expected a simple recording name")
            _copy(label, inputs / (sid + ".json"))
            _copy(Path(args.audio) / name, inputs / (sid + ".wav"))
        mode = "byo"
    else:
        for sc in render(inputs, args.sweep):
            _write(inputs / (sc["id"] + ".json"), sc)
        mode = "sweep" if args.sweep else "synthetic"
    if args.events is not None:
        _copy(args.events, inputs / "events.external")
    return mode


def _events(path, ids):
    doc = _load(path)
    if set(doc) != {"source", "events"} or not isinstance(doc["source"], str) or not doc["source"].strip():
        raise ValueError("expected source and events")
    events = doc["events"]
    if not isinstance(events, dict) or set(events) != ids:
        raise ValueError("events must cover exactly the recording IDs")
    for sid, row in events.items():
        if row is None:  # explicit refusal
            continue
        if (not isinstance(row, dict) or set(row) != {*bench.ERROR_SIGNALS, "did_yield"}
                or type(row["did_yield"]) is not bool):
            raise ValueError(f"invalid event for {sid}")
        for key in bench.ERROR_SIGNALS:
            v = row[key]
            if v is not None and (type(v) not in (int, float) or v < 0 or not math.isfinite(v * 1000.0)):
                raise ValueError(f"invalid {key} for {sid}")
        if not row["did_yield"] and row["time_to_yield_sec"] is not None:
            raise ValueError(f"hold with a yield time for {sid}")
    return doc


def _coverage(section, rows):
    section["refused"] = sum(r["did_yield"] is None for r in rows)
    for sig, stats in section["error_stats_ms"].items():
        stats["no_reference"] = sum(sig not in r["reference_sec"] for r in rows)
        stats["missing"] = len(rows) - stats["no_reference"] - stats["n"]


def _score(inputs, mode, expected_files=None):
    # Enumerate locally; never treat a path from a published result as a read request.
    entries = sorted(inputs.iterdir())
    if inputs.is_symlink() or any(p.is_symlink() or not p.is_file() for p in entries):
        raise ValueError("inputs must be a real folder of regular files, without links")
    files = {p.name: _raw_sha256(p) for p in entries}
    if expected_files is not None and files != expected_files:
        changed = sorted(k for k in files.keys() | expected_files.keys() if files.get(k) != expected_files.get(k))
        raise ValueError(f"missing, extra or changed inputs: {changed}")
    ids = {name[:-5] for name in files if name.endswith(".json")}
    if not ids or set(files) - {"events.external"} != {i + ext for i in ids for ext in (".json", ".wav")}:
        raise ValueError("expected paired labels and recordings")
    kind = "byo" if mode == "byo" else "synthetic"
    steps = [step_name(*s) for s in STEPS] if mode == "sweep" else ["clean"]
    if kind == "synthetic" and ids != {s + suffix for s in steps for suffix in ("-yield", "-hold")}:
        raise ValueError("incomplete synthetic run")
    sets = {}
    for sid in sorted(ids):
        sc = _load(inputs / (sid + ".json"))
        if sc["id"] != sid or type(sc["expected"]["yield"]) is not bool:
            raise ValueError(f"invalid label for {sid}")
        label_kind = "synthetic" if sc.get("synthetic") is True else kind
        name = label_kind if mode == "byo" else sid.rsplit("-", 1)[0]
        group = sets.setdefault(name, bench.FixtureSet(name, label_kind, label_kind))
        group.fixtures.append((sc, str(inputs / (sid + ".wav"))))
    groups = [sets[s] for s in steps] if kind == "synthetic" else list(sets.values())
    external = _events(inputs / "events.external", ids) if "events.external" in files else None

    def measure(sc, wav, *, cfg):
        if external is None:
            return bench.measure_fixture(sc, wav, cfg=cfg)
        signal = _read_wav(wav)
        if signal.num_channels != 2:
            raise ValueError("expected dual-channel audio")
        row = external["events"][sc["id"]] or {}
        if any(row.get(k) is not None and row[k] > signal.duration_sec for k in bench.ERROR_SIGNALS):
            raise ValueError(f"time exceeds recording duration for {sc['id']}")
        measured = {k: row.get(k) for k in bench.ERROR_SIGNALS}
        return bench._measurement_row(sc, wav, measured, row.get("did_yield"))

    cfg = ScoreConfig()
    report = bench._assemble_report(groups, cfg, measure)
    for group in report["sets"]:
        _coverage(group, group["rows"])
    _coverage(report["aggregate"], [r for group in report["sets"] for r in group["rows"]])
    if external:
        report["honesty"] = {"no_accuracy_percent": bench.HONESTY["no_accuracy_percent"],
                             "source": "Imported measurements; detector settings unknown."}
        report["config"] = None
    report["manifest"] = {
        "format": "hotato-benchmark-1", "mode": mode, "files_sha256": files,
        "hotato": __version__, "python": platform.python_version(),
        "platform": platform.system() + "-" + platform.machine(),
        "voice_seeds": list(SEEDS) if kind == "synthetic" else None,
        "noise_seeds": [s + 100 for s in SEEDS] if mode == "sweep" else None,
        "settings": {"score_config": None if external else asdict(cfg),
                     "channels": ["caller", "agent"], "error": "absolute_ms", "decimals": 3},
        "external_source": external["source"] if external else None,
    }
    return report


def _compare(old, new, path="result"):
    """Validate shape and yield every leaf, including null measurements."""
    if isinstance(new, dict):
        if not isinstance(old, dict) or old.keys() != new.keys():
            raise ValueError(f"unexpected fields at {path}")
        for k in sorted(new):
            yield from _compare(old[k], new[k], f"{path}.{k}")
    elif isinstance(new, list):
        if not isinstance(old, list) or len(old) != len(new):
            raise ValueError(f"unexpected list at {path}")
        for i, value in enumerate(new):
            yield from _compare(old[i], value, f"{path}[{i}]")
    else:
        numeric = (int, float)
        # A lost (or recovered) timing is a different value, not a broken schema.
        nullable_time = (".measured_sec." in path or ".error_ms." in path or
                         path.endswith((".median_ms", ".mean_ms", ".max_ms", ".min_ms")))
        allowed = numeric + (type(None),) if nullable_time else numeric
        if type(old) is not type(new) and not (type(old) in allowed and type(new) in allowed):
            raise ValueError(f"unexpected type at {path}")
        yield path, old, new


def _verify(path, quiet):
    old = _load(path)
    m = old["manifest"]
    if (m["format"] != "hotato-benchmark-1" or m["mode"] not in ("synthetic", "sweep", "byo")
            or not isinstance(m["files_sha256"], dict)):
        raise ValueError("invalid benchmark manifest")
    new = _score(path.parent / "inputs", m["mode"], m["files_sha256"])
    values = list(_compare(old, new))
    differences = 0
    for key, before, now in values:
        if before != now:
            differences += 1
            print(f"different {key}: {before!r} -> {now!r}")
        elif not quiet:
            print(f"same {key}: {now!r}")
    print(f"{len(values) - differences} same, {differences} different")
    return int(bool(differences))


def _summary(report):
    kinds = sorted({group["kind"] for group in report["sets"]})
    print("+".join(kinds), report["manifest"]["external_source"] or "hotato")
    print("step median_ms(onset/yield/gap) missing no_ref refused CY/MY/FY/CH")
    for group in report["sets"]:
        stats = [group["error_stats_ms"][k] for k in bench.ERROR_SIGNALS]
        def column(key):
            return "/".join(bench._fmt(s[key]) for s in stats)
        print(group["name"], column("median_ms"), column("missing"), column("no_reference"),
              group["refused"], "/".join(map(str, group["confusion"].values())))


def public_run(args):
    try:
        if (args.scenarios is not None or args.audio is not None) and not (args.publish and args.scenarios and args.audio):
            raise ValueError("recordings require --publish --scenarios DIR --audio DIR")
        if args.verify is not None and args.events is None:
            return _verify(Path(args.verify), args.quiet)
        if not (args.publish or args.sweep):
            raise ValueError("--events requires --publish or --sweep")
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        if (out / "inputs").exists() or (out / "result.json").exists():
            raise ValueError("use a fresh --out; refusing to overwrite a published run")
        with TemporaryDirectory(dir=out) as tmp:
            inputs = Path(tmp) / "inputs"
            mode = _prepare(inputs, args)
            result = _score(inputs, mode)
            _write(Path(tmp) / "result.json", result)
            inputs.rename(out / "inputs")
            (Path(tmp) / "result.json").rename(out / "result.json")
        if not args.quiet:
            _summary(result)
        return 0
    except (KeyError, TypeError, IndexError, AttributeError, OverflowError, RecursionError) as exc:
        raise ValueError(f"invalid benchmark data: {exc}") from exc
