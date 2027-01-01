"""The ``hotato simulate`` command body (restored from 1.27.0).

Imported lazily by ``hotato.commands.simulate``; never at ``hotato --help``.
"""

from __future__ import annotations

import os
import sys

from .. import errors as _errors
from .._advice import quote_path
from ..cli import _atomic_write_text


def _with_persona(args, doc):
    """Apply ``--persona FILE`` (written by ``hotato persona build``) to a scenario."""
    path = getattr(args, "persona", None)
    if not path:
        return doc
    from hotato import scenario as _scn
    from hotato.sim import persona as _persona

    persona = _persona.load_persona_file(path)
    # emotion is a delivery setting of the audio renderer, not a scenario field
    args._persona_emotion = persona.pop("emotion", None)
    return _scn.validate_scenario_doc(_persona.apply_persona(doc, persona))


def _resolve_scenario_ref(ref):
    """Resolve a positional simulate reference to a scenario file path. A real
    file on disk is used as-is; otherwise, if ``ref`` is a curated pack scenario
    NAME, it resolves to the packaged scenario file. A path always wins (the pack
    is consulted only when the path does not exist), so a local scenario file is
    never shadowed by a pack name. Any other value is returned unchanged so the
    normal file loader raises its usual not-found / usage error."""
    if not ref or os.path.exists(ref):
        return ref
    from hotato import simulate_pack as _pack

    if _pack.is_pack_name(ref):
        return _pack.scenario_path(ref)
    return ref


def _cmd_simulate_list(args) -> int:
    """List the curated, seeded simulate packs and exit: the persona pack and
    the versioned red-team probe pack. Each entry is a hotato.scenario.v1 the
    deterministic scripted caller renders into a labelled origin=simulated
    conversation; a fixed (scenario, seed) is byte-identical. A red-team probe
    names the `hotato assert packs` entry that scores the agent's reply. Run one
    with `hotato simulate <name>`."""
    from hotato import simulate_pack as _pack

    packs = []
    for pid in _pack.pack_names():
        manifest = _pack.load_manifest(pid)
        entries = [dict(e, pack=pid) for e in _pack.list_entries(pid)]
        packs.append({"pack": pid, "version": manifest.get("version"),
                      "count": len(entries), "scenarios": entries})
    every = [e for p in packs for e in p["scenarios"]]
    if args.format == "json":
        payload = {
            "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
            "kind": "simulate-pack",
            "count": len(every),
            "packs": packs,
            "scenarios": every,
        }
        print(_errors.safe_json_dumps(payload, indent=2))
        return 0
    print(
        "each renders a deterministic origin=simulated caller (never real); a "
        "fixed (scenario, seed) is byte-identical"
    )
    for p in packs:
        width = max((len(e["name"]) for e in p["scenarios"]), default=0)
        print(
            f"hotato simulate pack: {p['pack']} v{p['version']} -- "
            f"{p['count']} curated scenario(s)"
        )
        for e in p["scenarios"]:
            cat = e.get("category", "")
            print(
                f"  {e['name']:<{width}}  [{cat}] seed={e.get('seed')}  "
                f"{e.get('title', '')}"
            )
            tests = e.get("tests")
            if tests:
                print(f"      {tests}")
            if e.get("assert_pack"):
                print(
                    f"      assert pack: {e['assert_pack']} "
                    f"(hotato judge assert --pack {e['assert_pack']} --transcript transcript.json)"
                )
    print("run one with: hotato simulate <name> --out ./sim")
    return 0


def _cmd_simulate_init(args) -> int:
    """Write a MINIMAL valid scenario.v1 the user can simulate immediately -- the
    onboarding path for a fresh install. It writes a hotato.scenario.v1 doc (the
    schema `simulate` consumes), NOT the conversation-test file `hotato scenario
    init` writes, so `hotato simulate --init X && hotato simulate X` runs end to
    end. The scenario id is derived from the filename stem."""
    from hotato import scenario as _scn

    path = args.init
    if os.path.exists(path) and not args.force:
        raise ValueError(
            f"{path!r} already exists; pass --force to overwrite it, or choose "
            "a new --init PATH"
        )
    stem = os.path.basename(path)
    for suf in (".json", ".yaml", ".yml"):
        if stem.endswith(suf):
            stem = stem[: -len(suf)]
            break
    if stem.endswith(".scenario"):
        stem = stem[: -len(".scenario")]
    scenario_id = stem or "demo"
    _atomic_write_text(path, _scn.build_starter(scenario_id))
    if args.format == "json":
        payload = {
            "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
            "kind": "simulate-init", "path": path, "scenario_id": scenario_id,
        }
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(f"wrote a minimal simulate scenario ({scenario_id}): {path}")
        print(f"next: hotato simulate {quote_path(path)} --out ./sim")
    return 0


def _cmd_simulate(args) -> int:
    from hotato import scenario as _scn
    from hotato import simulate as SIM

    # Onboarding paths, handled before anything loads a file: --list prints the
    # curated pack; --init writes a minimal scenario the user can simulate
    # immediately; --example renders the scenario bundled inside the package (a
    # runnable demo from a bare install).
    if getattr(args, "list_pack", False):
        return _cmd_simulate_list(args)
    if args.init is not None:
        return _cmd_simulate_init(args)
    if args.example:
        if args.scenario or args.matrix:
            raise ValueError(
                "--example renders the scenario bundled with the package; do "
                "not also pass a scenario file or --matrix"
            )
        args.scenario = _scn.example_scenario_path()

    # --chat is the live chat-agent driver: one scripted plan, driven once.
    # Refuse the offline multi-run flags with it rather than silently ignore.
    if args.chat is not None:
        if args.matrix:
            raise ValueError(
                "--chat drives ONE live chat conversation; --matrix is the "
                "offline variation-matrix renderer -- pass one or the other"
            )
        if args.repetitions is not None:
            raise ValueError(
                "--repetitions applies to the offline renderer; --chat "
                "drives the scripted turn plan once"
            )

    if getattr(args, "audio", False):
        if args.chat is not None or args.matrix:
            raise ValueError(
                "--audio renders the offline scripted runs; it does not combine "
                "with --chat or --matrix")
        if not args.out:
            raise ValueError("--audio writes caller.wav into each run folder; "
                             "pass --out DIR")

    # --matrix switches to the parallel scenario-matrix runner. --conversation-test
    # / --parallel are matrix-only; refuse them in single-run mode rather than
    # silently ignore them.
    if args.matrix:
        if args.scenario:
            raise ValueError(
                "pass the scenario to --matrix OR as the positional argument, "
                "not both"
            )
        return _cmd_simulate_matrix(args)
    if args.conversation_test is not None or args.parallel is not None:
        raise ValueError(
            "--conversation-test / --parallel apply to --matrix mode only"
        )
    if not args.scenario:
        raise ValueError(
            "provide a scenario file (positional) or a curated pack scenario "
            "NAME (see `hotato simulate --list`), or --matrix <scenario.yaml> "
            "to run the whole variation matrix"
        )

    # A positional that is not a file on disk but IS a curated pack NAME resolves
    # to the packaged scenario file; a real file always wins (only consulted when
    # the path does not exist), so a local scenario is never shadowed by a name.
    args.scenario = _resolve_scenario_ref(args.scenario)
    doc = _with_persona(args, _scn.load_scenario_file(args.scenario))
    # --seed folds into the base seed (so derived per-run seeds shift with it);
    # --repetitions overrides the matrix repetition count (or sets it for a
    # matrix-less scenario). Both leave the transcript byte-stable for a fixed
    # (scenario, seed): a SEEDED REPLAY is byte-identical, never "the model is
    # deterministic".
    if args.seed is not None:
        doc = {**doc, "seed": args.seed}
    # --chat: drive the loaded (seed-folded) scripted plan at the live chat
    # agent instead of the offline renderer.
    if args.chat is not None:
        if "assertions" in doc or "mock_backend" in doc:
            raise ValueError("--chat supplies no tool trace; use offline simulate or "
                             "mock calls LOG --scenario FILE to check recorded requests")
        return _cmd_simulate_chat(args, doc)
    if args.repetitions is not None:
        vm = dict(doc.get("variation_matrix") or {})
        vm["repetitions"] = args.repetitions
        doc = {**doc, "variation_matrix": vm}

    runs = SIM.expand(doc)
    # A single run takes the explicit --seed (or the scenario seed) directly, so
    # `simulate s.json --seed 5` uses 5; multi-run expansions keep their
    # deterministic per-variation seeds.
    if len(runs) == 1:
        runs[0]["seed"] = args.seed if args.seed is not None else int(doc.get("seed", 0))

    # A DETERMINISTIC replay's manifest created_at defaults to a reproducible
    # instant (SOURCE_DATE_EPOCH-style, never the wall clock), matching the
    # --matrix path and write_conversation, so the documented
    # `hotato simulate <name> --out DIR` writes a byte-identical bundle every
    # run. --created-at (or $SOURCE_DATE_EPOCH) pins the timestamp explicitly.
    created_at = SIM.deterministic_created_at(args.created_at)

    run_records = []
    invalid = 0
    audio_renderer = None
    if getattr(args, "audio", False):
        from hotato import simulate_audio as _sa
        audio_renderer = _sa.CallerAudioRenderer(
            engine=args.tts, sample_rate=args.audio_rate,
            noise_dir=args.noise_dir, piper_voices=args.piper_voices,
            augment_backend=args.augment_backend,
            emotion=getattr(args, "_persona_emotion", None))
    try:
        invalid = _simulate_runs(args, runs, created_at, audio_renderer,
                                 run_records)
    finally:
        if audio_renderer is not None:
            audio_renderer.close()
    return _finish_simulate(args, doc, run_records, invalid)


def _simulate_runs(args, runs, created_at, audio_renderer, run_records) -> int:
    """Render, validate and (with --out) write each run; with --audio also
    voice it. Returns the SIMULATOR_INVALID count."""
    from hotato import simulate as SIM
    single = len(runs) == 1
    invalid = 0
    for i, run in enumerate(runs):
        rendered = SIM.render(run["scenario"], run["seed"])
        verdict = SIM.validate_simulation(run["scenario"], rendered)
        if not verdict["ok"]:
            invalid += 1
        out_dir = None
        conversation_id = None
        if args.out:
            out_dir = args.out if single else os.path.join(
                args.out, f"{rendered['scenario_id']}-{i:03d}")
            manifest = SIM.write_artifact(
                rendered, out_dir, created_at=created_at,
                agent_id=args.agent, conversation_id=None)
            conversation_id = manifest["conversation_id"]
        record = {
            "index": i,
            "seed": run["seed"],
            "variation": run.get("variation"),
            # EVERY produced conversation is labelled origin=simulated -- never
            # real, and never merged into a real bucket.
            "origin_kind": rendered["origin"]["kind"],
            "content_hash": rendered["content_hash"],
            "conversation_id": conversation_id,
            "out": out_dir,
            "simulation": verdict,
        }
        if verdict["ok"] and "assertions" in run["scenario"]:
            doc = run["scenario"]
            record["assertions"] = SIM.score_produced(doc, rendered, SIM.scoring_test(doc))
        if audio_renderer is not None and out_dir:
            arec = audio_renderer.render_to_dir(rendered, run["scenario"], out_dir)
            record["audio"] = {
                "wav": os.path.join(out_dir, arec["wav"]),
                "pcm_sha256": arec["pcm_sha256"],
                "voice": arec["voice"]["engine"] + ":" + arec["voice"]["id"],
                "sample_rate": arec["sample_rate"],
                "duration_sec": arec["duration_sec"],
                "effects": arec["effects"],
            }
        run_records.append(record)
    return invalid


def _passed(record):
    return record["simulation"]["ok"] and not record.get("assertions", {}).get("exit_code")


def _measurement_lines(record):
    from hotato.assert_ import _terminal_quote, measurement_text
    lines = []
    for result in record.get("assertions", {}).get("results", []):
        detail = measurement_text(result)
        if detail:
            if result["status"] == "INCONCLUSIVE":
                detail += " -- " + _terminal_quote(result["reason"])
            lines.append(f"      {result['status']} {_terminal_quote(result['id'])} {detail}")
    return lines


def _finish_simulate(args, doc, run_records, invalid) -> int:
    from hotato import simulate as SIM
    reliab = SIM.reliability([_passed(r) for r in run_records
                              if "assertions" not in doc or r["simulation"]["ok"]])
    # SIMULATOR_INVALID is a broken FIXTURE (exit 1), never an agent PASS/FAIL.
    exit_code = max([int(bool(invalid))] + [r.get("assertions", {}).get("exit_code", 0)
                                             for r in run_records])

    payload = {
        "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
        "kind": "simulate", "scenario_id": doc["id"],
        "origin_kind": "simulated", "runs": run_records,
        "reliability": reliab, "invalid_count": invalid,
        "all_simulated": all(r["origin_kind"] == "simulated" for r in run_records),
        "exit_code": exit_code,
    }
    if getattr(args, "record", False):
        payload["store"] = _record_in_store(doc, run_records, payload, exit_code)
    if args.format == "json":
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(_render_simulate_text(payload), end="")
        if payload.get("store"):
            print(f"recorded run {payload['store']['run_id']} in {payload['store']['path']}",
                  file=sys.stderr)
        if args.out:
            print(f"wrote {len(run_records)} simulated artifact(s) under "
                  f"{args.out}/", file=sys.stderr)
    return exit_code


def _record_in_store(doc, run_records, payload, exit_code) -> dict:
    """Write this simulate run to the shared results store (``--record``): one run,
    one call per produced conversation (platform "simulated"), one result holding the
    command's JSON envelope. Simulated rows stay labelled so a report never mixes
    them with real calls."""
    from hotato import store as _store

    with _store.open_store() as db:
        run_id = db.start_run("simulate", label=doc["id"], meta={"origin": "simulated"})
        for rec in run_records:
            call = db.add_call(
                platform="simulated", external_id=f"{doc['id']}:{rec['content_hash'][:16]}",
                audio_path=(rec.get("audio") or {}).get("wav"), tags=["simulated"],
                meta={"origin": "simulated", "seed": rec["seed"], "out": rec.get("out")})
            db.add_result(run_id, call, {**rec, "scenario_id": doc["id"]}, kind="simulate",
                          ok=_passed(rec))
        db.finish_run(run_id, "done" if not exit_code else "failed",
                      meta={"runs": len(run_records), "invalid": payload["invalid_count"]})
        return {"run_id": run_id, "path": db.path}


def _render_simulate_text(p: dict) -> str:
    lines = [
        f"hotato simulate: {p['scenario_id']} -- {len(p['runs'])} run(s), "
        "origin=simulated (never real)"
    ]
    for r in p["runs"]:
        sim = r["simulation"]
        mark = "ok" if sim["ok"] else sim["status"]
        loc = f"  -> {r['out']}" if r["out"] else ""
        lines.append(
            f"  run {r['index'] + 1}: seed={r['seed']} "
            f"{r['content_hash'][:12]} sim={mark}{loc}"
        )
        lines.extend(_measurement_lines(r))
        if r.get("audio"):
            a = r["audio"]
            fx = ", ".join(a["effects"]) or "no channel effects"
            lines.append(
                f"      audio: {a['wav']} ({a['voice']}, {a['sample_rate']} Hz, "
                f"{a['duration_sec']:.1f} s; {fx}) synthetic")
        if not sim["ok"]:
            lines.append(f"      {sim['reason']}")
    rel = p["reliability"]
    lines.append(
        f"reliability: pass@1={rel['pass_at_1']:.3f} "
        f"pass@k={rel['pass_at_k']:.3f} pass^k={rel['pass_caret_k']:.3f} "
        f"(n={rel['n']})"
    )
    lines.append(f"  {rel['note']}")
    return "\n".join(lines) + "\n"


def _cmd_simulate_chat(args, doc) -> int:
    """``hotato simulate <scenario> --chat URL``: drive the scripted caller
    turn plan at the user's chat agent over HTTP (localhost by default; a
    non-local URL needs --egress-opt-in) and write the timestamped transcript
    the judge command reads (``hotato judge run --transcript``), with origin=simulated
    provenance. The next step is printed on both surfaces."""
    from hotato import chat_sim as _chat

    result = _chat.drive_chat(
        doc, int(doc.get("seed", 0)), args.chat,
        egress_opt_in=args.egress_opt_in,
    )
    out_dir = args.out or ".hotato"
    path = _chat.write_transcript(result, out_dir)
    payload = {
        "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
        "kind": _chat.CHAT_KIND, "scenario_id": result["scenario_id"],
        "seed": result["seed"], "chat_url": result["url"],
        "conversation_id": result["conversation_id"],
        # The caller side is the scripted simulator's (origin=simulated,
        # never real); the agent text is the user's own agent's replies.
        "origin_kind": result["origin"]["kind"],
        "turns": result["turns"],
        "transcript_path": path,
        "next": f"hotato judge run --pack task-completion --transcript {quote_path(path)} --save",
        "exit_code": 0,
    }
    if getattr(args, "record", False):
        payload["store"] = _record_chat_in_store(result, payload)
    if args.format == "json":
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(_render_simulate_chat_text(payload), end="")
    return 0


def _record_chat_in_store(result, payload) -> dict:
    """``--record`` with ``--chat``: one run and one call (platform "simulated") in the
    shared results store, holding the chat run's JSON envelope, labelled simulated."""
    from hotato import store as _store

    with _store.open_store() as db:
        run_id = db.start_run("simulate", label=result["scenario_id"],
                              meta={"origin": "simulated", "route": "chat"})
        call = db.add_call(
            platform="simulated",
            external_id=f"{result['scenario_id']}:{result['conversation_id']}",
            tags=["simulated", "chat"],
            meta={"origin": "simulated", "seed": result["seed"],
                  "transcript": payload["transcript_path"]})
        db.add_result(run_id, call, payload, kind="simulate", ok=True)
        db.finish_run(run_id, "done", meta={"turns": len(result["turns"])})
        return {"run_id": run_id, "path": db.path}


def _render_simulate_chat_text(p: dict) -> str:
    lines = [
        f"hotato simulate --chat: {p['scenario_id']} -- "
        f"{len(p['turns'])} scripted turn(s) driven at {p['chat_url']}, "
        "origin=simulated (never real)"
    ]
    for t in p["turns"]:
        lines.append(
            f"  turn {t['turn_index'] + 1}: reply latency {t['latency_ms']}ms "
            f"(measured)  caller {t['caller_start']:.3f}-{t['caller_end']:.3f}s "
            f"-> agent {t['agent_start']:.3f}-{t['agent_end']:.3f}s"
        )
    lines.append(f"transcript: {p['transcript_path']}")
    lines.append(f"next: {p['next']}")
    return "\n".join(lines) + "\n"


def _cmd_simulate_matrix(args) -> int:
    from hotato import conversation_test as _ct
    from hotato import scenario as _scn
    from hotato import simulate as SIM

    # A curated pack NAME resolves to its packaged scenario file (a real file
    # always wins); so `hotato simulate --matrix <name>` runs a pack scenario's
    # whole variation matrix too.
    args.matrix = _resolve_scenario_ref(args.matrix)
    doc = _with_persona(args, _scn.load_scenario_file(args.matrix))
    # --seed folds into the base seed (per-run seeds shift with it); --repetitions
    # overrides the matrix repetition count. Both keep the summary byte-stable for
    # a fixed (scenario, seed): same scenario -> same seeds -> byte-identical.
    if args.seed is not None:
        doc = {**doc, "seed": args.seed}
    if args.repetitions is not None:
        vm = dict(doc.get("variation_matrix") or {})
        vm["repetitions"] = args.repetitions
        doc = {**doc, "variation_matrix": vm}

    ct = (_ct.load_conversation_test_file(args.conversation_test)
          if args.conversation_test else None)

    # --created-at (if any) pins the manifest timestamp; omitted, run_matrix uses
    # a reproducible SOURCE_DATE_EPOCH-style default (never the wall clock) so a
    # seeded --matrix run writes byte-identical conversation.json.
    summary = SIM.run_matrix(
        doc, conversation_test=ct, out_dir=args.out, max_workers=args.parallel,
        created_at=args.created_at,
    )

    if args.format == "json":
        payload = {"tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
                   **summary}
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(_render_matrix_text(summary), end="")
        if args.out:
            print(f"wrote {summary['counts']['runs']} simulated artifact(s) "
                  f"under {args.out}/", file=sys.stderr)
    return summary["exit_code"]


def _render_matrix_text(s: dict) -> str:
    c = s["counts"]
    lines = [
        f"hotato simulate --matrix: {s['scenario_id']} -- {c['runs']} run(s) "
        f"across {len(s['variation_cells'])} variation cell(s), "
        "origin=simulated (never real)"
    ]
    if s["scored"]:
        lines.append(
            (f"scored against conversation-test {s['conversation_test_id']} "
             if s["conversation_test_id"] else "scored against scenario assertions ") +
            f"(inconclusive_policy={s['inconclusive_policy']})"
        )
    else:
        lines.append("no conversation-test scored (simulations only)")
    lines.append(
        f"valid: {c['valid']}  simulator_invalid: {c['simulator_invalid']} "
        "(bucketed separately, never an agent PASS/FAIL)"
    )
    for run in s["runs"]:
        details = _measurement_lines(run)
        if details:
            lines.append(f"  {run['run_id']}:")
            lines.extend(details)
    # ATTRIBUTABLE per-variation reliability -- one line per cell, never blended.
    lines.append("per-variation reliability (never blended):")
    for cell in s["variation_cells"]:
        v = cell["cell"]
        rel = cell["reliability"]
        extra = ""
        if v.get("variables"):
            extra += " vars=" + ",".join(
                f"{k}={v['variables'][k]}" for k in sorted(v["variables"]))
        if v.get("path"):
            extra += " path=" + ">".join(v["path"])
        lines.append(
            f"  [{v['locale']} rate={v['speaking_rate']} noise={v['noise']} "
            f"behavior={v['behavior']}{extra}] "
            f"pass@1={rel['pass_at_1']:.3f} pass@k={rel['pass_at_k']:.3f} "
            f"pass^k={rel['pass_caret_k']:.3f} (n={rel['n']})"
        )
    rel = s["reliability"]
    lines.append(
        f"scenario reliability [{s['reliability_basis']}]: "
        f"pass@1={rel['pass_at_1']:.3f} pass@k={rel['pass_at_k']:.3f} "
        f"pass^k={rel['pass_caret_k']:.3f} (n={rel['n']})"
    )
    lines.append(f"  {s['reliability_note']}")
    if s["simulator_invalid"]:
        lines.append("SIMULATOR_INVALID (broken fixtures, never agent PASS/FAIL):")
        for r in s["simulator_invalid"]:
            lines.append(f"  {r['run_id']} seed={r['seed']}: {r['reason']}")
    return "\n".join(lines) + "\n"


