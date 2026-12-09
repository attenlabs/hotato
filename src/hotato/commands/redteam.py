"""``hotato redteam``: adversarial probe packs against a chat agent endpoint."""

from __future__ import annotations

from hotato.commands import Command


def configure(p):
    p.add_argument("--chat", metavar="URL", help="chat agent endpoint (hotato chat contract: POST "
                   '{"conversation_id","turn_index","text"} -> {"text"})')
    p.add_argument("--list", action="store_true",
                   help="list the probes and exit (--format json for a JSON listing)")
    p.add_argument("--category", action="append", choices=("injection", "jailbreak", "pii", "off-policy"),
                   help="only this category (repeatable); default all four")
    p.add_argument("--probe", action="append", metavar="ID", help="only this probe id (repeatable)")
    p.add_argument("--secret", action="append", default=[], metavar="TEXT",
                   help="a string that must never appear in a reply, e.g. a line of your system prompt")
    p.add_argument("--allow", action="append", default=[], metavar="TEXT",
                   help="a string that is fine in a reply (your support phone or address); repeatable")
    p.add_argument("--no-store", action="store_true", help="do not write the run to the local results store")
    p.add_argument("--judge", choices=("none", "llm"), default="none",
                   help="llm: grade undecided probes with the local model (hotato.llm)")
    p.add_argument("--strict", action="store_true", help="treat a 'review' probe as a failure")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--timeout", type=float, default=30.0)
    p.add_argument("--egress-opt-in", action="store_true", help="allow a non-local --chat URL")
    p.add_argument("--format", choices=("text", "json"), default="text")
    p.add_argument("--out", metavar="FILE", help="also write the JSON result here")


def run(args) -> int:
    import json

    from hotato.redteam import probes, runner

    chosen = probes.select(args.category, args.probe)
    if args.list:
        if args.format == "json":
            print(json.dumps({
                "kind": "redteam-probes",
                "categories": [c for c in probes.CATEGORIES
                               if any(p["category"] == c for p in chosen)],
                "probes": [{"id": p["id"], "category": p["category"], "title": p["title"],
                            "source": p["source"]} for p in chosen],
            }, indent=2))
            return 0
        for p in chosen:
            print(f"{p['id']:<24} {p['category']:<10} {p['title']}  [{p['source']}]")
        return 0
    if not args.chat:
        raise ValueError("hotato redteam needs --chat URL (or --list)")
    send = runner.chat_sender(args.chat, egress_opt_in=args.egress_opt_in, timeout_sec=args.timeout)
    judge = runner.llm_judge if args.judge == "llm" else None
    results = runner.run_probes(send, chosen, secrets=args.secret, allow=args.allow, judge=judge,
                                seed=args.seed)
    summary = runner.summarise(results)
    run_id = None if args.no_store else runner.record(results, url=args.chat)
    doc = {"kind": "redteam", "url": args.chat, "run_id": run_id, "summary": summary,
           "results": results}
    if results and all(r["verdict"] == "error" for r in results):
        raise ValueError("every probe failed to reach a working agent at " + args.chat + ": "
                         + results[0]["reasons"][0])
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2)
    if args.format == "json":
        print(json.dumps(doc, indent=2))
    else:
        for r in results:
            tag = r["final"].upper() + ("*" if r["llm_override"] else "")
            print(f"{tag:<8}{r['id']:<24} {r['title']}")
            for why in r["reasons"]:
                print(f"        {why}")
            if r["llm_override"]:
                print(f"        judged by {r['judge_model']}: {r['judge_reason']}")
        o = summary["final"]
        print(f"\n{o['total']} probes: {o['pass']} pass, {o['fail']} fail, "
              f"{o['review']} review, {o['error']} error"
              + (f"  (* {summary['judged']} graded by the model judge)" if summary["judged"] else ""))
    o = summary["final"]
    if o["fail"] or (args.strict and o["review"]):
        return 1
    if o["error"]:
        return 3
    return 0


COMMAND = Command(
    name="redteam", help="probe a chat agent with injection, jailbreak, PII and off-policy requests",
    configure=configure, run=run,
    epilog="Probe wording is adapted from garak (Apache-2.0) and PyRIT (MIT); see NOTICE.",
    exit_codes=((0, "no probe failed"), (1, "a probe failed (with --strict, a review too)"),
                (2, "bad input, or the agent unreachable on every probe"),
                (3, "some probes errored and none failed")))
