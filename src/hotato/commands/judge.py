"""``hotato judge``: model-judged checks and deterministic transcript scoring.

Two lanes, kept apart on purpose:

* ``judge run`` / ``packs`` / ``calibrate``: a local model scores rubrics
  (task completion, hallucination against a knowledge file, sentiment, ...). Every result is ``deterministic: false``, is
  labelled as model-judged, and is never merged into a timing verdict.
* ``judge assert`` / ``assert-packs``: deterministic checks on a transcript,
  a trace or the call timing. ``judge accuracy`` measures WER and CER against
  reference text. Same input, same answer.

The model is a local server (Ollama, llama.cpp, vLLM, LM Studio) reached
through :mod:`hotato.llm`, or named with ``--judge``. A host off this machine
is refused unless ``--judge-egress-opt-in`` is given. No hosted per-call API
is offered here.

The module top imports only the standard library and ``hotato.commands``.
"""

from __future__ import annotations

import argparse
import os
import sys

from . import Command

NOTE = ("model-judged (non-deterministic): kept apart from the timing verdicts of "
        "`hotato check`")


def _add_format(p, default="text"):
    p.add_argument("--format", default=default, choices=["text", "json"],
                   help="text (default) or JSON")


def _add_judge_args(p) -> None:
    p.add_argument("--judge", default=None, metavar="SPEC",
                   help="the model in one value: ollama:<model>, "
                        "ollama:<base_url>#<model> or "
                        "openai-compat:<base_url>#<model>; or $HOTATO_JUDGE. "
                        "Default: the local model server hotato.llm finds "
                        "(HOTATO_LLM_URL, HOTATO_LLM_MODEL)")
    p.add_argument("--judge-timeout", default=120.0, type=float, metavar="SECONDS",
                   help="seconds to wait on the model per request (default 120)")
    p.add_argument("--judge-egress-opt-in", action="store_true",
                   help="allow a judge host that is not on this machine")
    p.add_argument("--cache-dir", default=None, metavar="DIR",
                   help="verdict cache (default ~/.hotato/rubric-cache); a hit "
                        "replays a byte-identical verdict")
    p.add_argument("--no-cache", action="store_true",
                   help="re-query the model and diff against the cached verdict")
    p.add_argument("--no-store", action="store_true",
                   help="do not read or write the verdict cache")


def _atomic_write(path: str, text: str) -> None:
    from ..cli import _atomic_write_text
    _atomic_write_text(path, text)


def build_judge(args):
    """The judge for this run: ``--judge``, else ``$HOTATO_JUDGE``, else the
    local model server of :mod:`hotato.llm`."""
    from .. import llm
    from .. import rubric as R

    timeout = float(args.judge_timeout)
    if timeout <= 0:
        raise ValueError("--judge-timeout must be > 0 seconds")
    egress = bool(args.judge_egress_opt_in)
    spec = args.judge or (os.environ.get(R.JUDGE_ENV) or "").strip() or None
    if spec:
        return R.make_judge(spec, egress_opt_in=egress, timeout=timeout)
    client = llm.client(timeout=timeout, allow_remote=egress or None)
    base = client.endpoint()  # raises LLMUnavailable (exit 2) when no server answers
    model = client.model()
    j = R.OpenAICompatJudge(model, base, timeout=timeout, egress_opt_in=egress)
    j.source = "hotato.llm"
    return j


def build_cache(args):
    from .. import rubric as R

    if args.no_store:
        return None
    explicit = args.cache_dir
    cache_dir = explicit or os.path.join(os.path.expanduser("~"), ".hotato", "rubric-cache")
    try:
        return R.VerdictCache(cache_dir)
    except OSError as exc:
        if explicit is not None:
            raise
        print(f"warning: the default rubric cache is unavailable ({cache_dir}: {exc}); "
              "continuing without verdict caching.", file=sys.stderr)
        return None


def _save(env) -> int:
    """Record each judged result in the local results store (judgments table)."""
    from .. import store

    n = 0
    with store.open_store() as db:
        run = db.start_run("judge")
        for r in env["results"]:
            j = r.get("judge") or {}
            status = r.get("status")
            db.add_judgment(
                rubric=str(r.get("id")), model=str(j.get("model") or "unknown"),
                run_id=run, criterion=r.get("criterion"),
                passed=(True if status == "PASS" else False if status == "FAIL" else None),
                reasoning=r.get("rationale"),
                meta={"status": status, "deterministic": False,
                      "cached": bool(j.get("cached"))},
            )
            n += 1
        db.finish_run(run)
    return n


def _run(args) -> int:
    from .. import assert_ as A
    from .. import errors as _errors
    from .. import rubric as R

    _configure_metrics(args)
    rubrics = R.rubrics_for_run(args.rubrics, list(args.pack or []))
    transcript = A.load_transcript_file(args.transcript) if args.transcript else None
    trace = A.load_spans_file(args.trace) if args.trace else None
    knowledge = R.load_knowledge_file(args.knowledge) if args.knowledge else None
    if knowledge is not None and not any(r.get("knowledge") for r in rubrics):
        print("warning: --knowledge was given but no selected rubric declares "
              "'knowledge', so no rubric reads it", file=sys.stderr)
    judge = build_judge(args)
    env = R.evaluate_rubric_lane(
        rubrics, transcript=transcript, trace=trace, judge=judge,
        cache=build_cache(args), no_cache=bool(args.no_cache), gate=bool(args.gate),
        knowledge=knowledge,
    )
    env["label"] = NOTE
    if args.save:
        env["saved_judgments"] = _save(env)
    if args.out:
        _atomic_write(args.out, _errors.safe_json_dumps(env, indent=2) + "\n")
    if args.format == "json":
        print(_errors.safe_json_dumps(env, indent=2))
    else:
        print(R.render_run_text(env), end="")
        if args.out:
            print(f"wrote rubric.v1 envelope to {args.out}", file=sys.stderr)
    return env["exit_code"]


def _packs(args) -> int:
    from .. import errors as _errors
    from .. import rubric as R

    entries = R.rubric_pack_entries()
    if args.format == "json":
        print(_errors.safe_json_dumps({
            "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
            "kind": "rubric-packs", "pack_set": R.RUBRIC_PACK_SET,
            "deterministic": False, "packs": entries}, indent=2))
        return 0
    lines = [f"{len(entries)} judge pack(s) [{R.RUBRIC_PACK_SET}], {NOTE}:"]
    for e in entries:
        extra = (f", knowledge source {'/'.join(e['knowledge'])}"
                 if e["knowledge"] else "")
        lines.append(f"  {e['name']}  ({e['family']}{extra})")
        if e.get("description"):
            lines.append(f"    {e['description']}")
    lines.append("run: hotato judge run --pack NAME --transcript call.json "
                 "[--knowledge FILE]")
    print("\n".join(lines))
    return 0


def _calibrate(args) -> int:
    from .. import errors as _errors
    from .. import rubric as R

    if args.review_labels:
        labels = R.load_review_labels(args.review_labels)
        report = R.review_agreement(labels)
        text = _errors.safe_json_dumps(report, indent=2)
        if args.out:
            _atomic_write(args.out, text + "\n")
        print(text if args.format == "json" else R.render_review_agreement_text(report), end="\n")
        return 0
    items = R.load_labeled_corpus(args.labeled)
    artifact = R.calibrate(items, judge=build_judge(args), cache=build_cache(args),
                           held_out_pct=args.held_out_pct)
    text = _errors.safe_json_dumps(artifact, indent=2)
    if args.out:
        _atomic_write(args.out, text + "\n")
    if args.format == "json" or not args.out:
        print(text)
    else:
        c = artifact["counts"]
        agree, sel = artifact["agreement"], artifact["selective_accuracy"]
        print(f"calibration: {c['total']} items, {c['held_out']} held out; agreement="
              + (f"{agree:.3f}" if agree is not None else "n/a")
              + ", selective_accuracy=" + (f"{sel:.3f}" if sel is not None else "n/a"))
        print(f"wrote calibration artifact to {args.out}", file=sys.stderr)
    return 0


def _configure_metrics(args) -> None:
    from .. import metrics as _metrics

    _metrics.configure_autoload(getattr(args, "metrics", None) or ())


def _check_refusal(path):
    """Why plain `hotato check` refuses this recording (exit 2), else None."""
    from ..autopsy import run_autopsy
    from ..cli import _not_judged

    try:
        call, _html = run_autopsy(path, hide_source=True)
    except ValueError as exc:
        why = getattr(exc, "reason", None) or str(exc)
    else:
        if not _not_judged(call, False):
            return None
        why = call["signal_check"]["message"]
    return f"hotato check refuses this recording: {why}"


def _assert(args) -> int:
    from .. import assert_ as A
    from .. import errors as _errors

    _configure_metrics(args)
    timing = refused = None
    if args.stereo:
        from ..core import run_single
        timing = run_single(stereo=args.stereo)["events"]
        refused = _check_refusal(args.stereo)
        if refused:
            timing = None
    ctx = A.build_context(transcript=None, transcript_path=args.transcript,
                          trace_path=args.trace, timing=timing)
    ctx.timing_refused = refused
    packs = list(args.pack or [])
    if not args.assertions and not packs:
        raise ValueError("pass --assertions FILE and/or one or more --pack NAME")
    if packs:
        from .. import assert_packs as AP

        env = A.run_assertions(AP.load_and_merge(args.assertions, packs), ctx,
                               inconclusive_policy=args.inconclusive_policy)
    else:
        env = A.run_assertions_from_file(args.assertions, ctx,
                                         inconclusive_policy=args.inconclusive_policy)
    # Keep raw replies in this local view. Stored assertion reports and
    # shareable reasons need only the row numbers.
    from ..reply_runs import evidence
    for result in env["results"]:
        if result.get("reply_rows"):
            result["replies"] = evidence((n - 1, ctx.transcript[n - 1])
                                         for n in result["reply_rows"])
    if args.format == "json":
        print(_errors.safe_json_dumps(env, indent=2))
    else:
        print(A.render_run_text(env), end="")
        _print_reply_quotes(env["results"], _errors.safe_json_dumps)
    return env["exit_code"]


def _print_reply_quotes(results, dumps):
    from ..assert_ import _terminal_quote

    for result in results:
        for part in result.get("replies", []):
            quote = dumps(part["text"], ensure_ascii=False)
            quote = _terminal_quote(quote)
            print(f'  {result["id"]} · agent row {part["turn"]}  {quote}')


def _assert_packs(args) -> int:
    from .. import assert_packs as AP
    from .. import errors as _errors

    entries = AP.list_entries()
    if args.format == "json":
        print(_errors.safe_json_dumps({
            "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
            "kind": "assert-packs", "pack_set": AP.PACK_SET_NAME, "packs": entries}, indent=2))
        return 0
    lines = [f"{len(entries)} assertion pack(s) [{AP.PACK_SET_NAME}] (deterministic):"]
    for e in entries:
        lines.append(f"  {e['name']}  ({len(e['assertion_ids'])} assertion(s), "
                     f"kinds: {', '.join(e['kinds'])})")
        if e.get("description"):
            lines.append(f"    {e['description']}")
    lines.append("run: hotato judge assert --pack NAME --transcript call.json")
    print("\n".join(lines))
    return 0


def _accuracy(args) -> int:
    from ..errors import safe_json_dumps
    from ..transcript_accuracy import load_text, measure

    report = measure(load_text(args.reference), load_text(args.transcript),
                     max_wer=args.max_wer, max_cer=args.max_cer)
    if args.format == "json":
        print(safe_json_dumps(report, indent=2))
    else:
        print(f"Transcript accuracy ({report['label']})")
        for key in ("wer", "cer"):
            score = report[key]
            limit = report["max_" + key]
            gate = ""
            if limit is not None:
                status = "FAIL" if score["rate"] > limit else "PASS"
                gate = f"  {status} (max {limit})"
            print(f"{key.upper()} {score['rate']:.2%} ({score['errors']}/{score['reference_length']}; "
                  f"S={score['substitutions']} D={score['deletions']} I={score['insertions']}){gate}")
            for edit in score["differences"]:
                print(f"  {edit['op']} ref[{edit['ref_index']}]={edit['ref']!r} "
                      f"hyp[{edit['hyp_index']}]={edit['hyp']!r}")
    return report["exit_code"]


def configure(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="judge_command", required=True,
                                metavar="run|packs|calibrate|assert|assert-packs|accuracy")

    r = sub.add_parser("run", help="score rubrics against a transcript with a local model",
                       description="Evaluate rubrics against a transcript (and trace) with "
                                   "a local model. " + NOTE + ". Advisory unless --gate.")
    r.add_argument("--rubrics", default=None, metavar="FILE", help="a rubrics file")
    r.add_argument("--pack", action="append", default=None, metavar="NAME",
                   help="a bundled judge pack (repeatable; see `judge packs`)")
    r.add_argument("--knowledge", default=None, metavar="FILE",
                   help="facts the agent may state (policy, FAQ); the hallucination "
                        "pack judges the call against it")
    r.add_argument("--transcript", default=None, metavar="FILE", help="transcript JSON")
    r.add_argument("--trace", default=None, metavar="FILE",
                   help="voice trace JSONL (the agent tool calls)")
    r.add_argument("--gate", action="store_true",
                   help="exit 1 on a FAIL, 2 when the judge could not run; advisory by default")
    r.add_argument("--save", action="store_true",
                   help="record each result in the local results store (judgments)")
    r.add_argument("--out", default=None, metavar="FILE", help="also write the JSON here")
    r.add_argument("--metrics", action="append", default=None, metavar="PATH",
                   help="a custom metric plugin file or folder (repeatable)")
    _add_format(r)
    _add_judge_args(r)

    p = sub.add_parser("packs", help="list the bundled judge packs")
    _add_format(p)

    c = sub.add_parser("calibrate", help="measure the judge against human labels")
    src = c.add_mutually_exclusive_group(required=True)
    src.add_argument("--labeled", metavar="DIR", help="human-labelled calibration items")
    src.add_argument("--review-labels", metavar="DIR", help="review-queue label files")
    c.add_argument("--held-out-pct", type=int, default=30, metavar="PCT")
    c.add_argument("--out", default=None, metavar="FILE")
    _add_format(c)
    _add_judge_args(c)

    a = sub.add_parser("assert", help="deterministic assertions on a transcript, trace or timing",
                       description="Same input, same answer. Not model-judged.")
    a.add_argument("--assertions", default=None, metavar="FILE")
    a.add_argument("--pack", action="append", default=None, metavar="NAME",
                   help="a bundled assertion pack (see `judge assert-packs`)")
    a.add_argument("--transcript", default=None, metavar="FILE")
    a.add_argument("--trace", default=None, metavar="FILE")
    a.add_argument("--stereo", default=None, metavar="FILE",
                   help="a two-channel recording, for timing assertions")
    a.add_argument("--inconclusive-policy", default=None, metavar="POLICY")
    a.add_argument("--metrics", action="append", default=None, metavar="PATH")
    _add_format(a)

    ap = sub.add_parser("assert-packs", help="list the bundled assertion packs")
    _add_format(ap)

    accuracy = sub.add_parser(
        "accuracy", help="measure word and character error rates against reference text",
        description="WER and CER measured from text, offline. Both files can be plain UTF-8 "
                    "or .json transcripts. Differences include transcript text. "
                    "Exit 0 by default, 1 above either limit, 2 for unusable input.")
    accuracy.add_argument("--reference", required=True, metavar="FILE", help="correct transcript")
    accuracy.add_argument("--transcript", required=True, metavar="FILE", help="hypothesis to check")
    accuracy.add_argument("--max-wer", type=float, metavar="RATE",
                          help="maximum word error rate (0.1 means 10%%)")
    accuracy.add_argument("--max-cer", type=float, metavar="RATE",
                          help="maximum character error rate (0.1 means 10%%)")
    _add_format(accuracy)


_HANDLERS = {"run": _run, "packs": _packs, "calibrate": _calibrate,
             "assert": _assert, "assert-packs": _assert_packs, "accuracy": _accuracy}


def run(args) -> int:
    return _HANDLERS[args.judge_command](args)


COMMAND = Command(
    name="judge",
    exit_codes=((0, "completed (rubrics advisory by default)"),
                (1, "assertion failure, gated rubric failure or accuracy limit missed"),
                (2, "unusable input or judge unavailable")),
    help="score a transcript: measured WER/CER, deterministic assertions or model-judged rubrics",
    configure=configure,
    run=run,
    extra="judge",
    description=("Measure WER and CER from text, check deterministic assertions or run "
                 "model-judged rubrics on a transcript. Rubrics (task completion, hallucination "
                 "against a knowledge file, sentiment) are " + NOTE + "."),
    epilog=("Exit codes: 0 = ran (judged runs are advisory), 1 = with --gate a rubric FAIL, "
            "an assertion failed or an accuracy limit was exceeded, 2 = unusable input, "
            "no local model server, a judge host off this machine without --judge-egress-opt-in, "
            "or with --gate the judge could not run.\n\n"
            "Examples:\n"
            "  hotato judge accuracy --reference correct.txt --transcript heard.json --max-wer 0.1\n"
            "  hotato judge packs\n"
            "  hotato judge run --pack task-completion --transcript call.json\n"
            "  hotato judge run --pack hallucination --transcript call.json --knowledge policy.md\n"
            "  hotato judge assert --pack pii-leak --transcript call.json"),
)
