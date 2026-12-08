"""``hotato redteam``: adversarial probe packs against a chat agent endpoint."""

from __future__ import annotations

from hotato.commands import Command


def configure(p):
    p.add_argument("--chat", metavar="URL", help="chat agent endpoint (hotato chat contract: POST "
                   '{"conversation_id","turn_index","text"} -> {"text"})')
    p.add_argument("--list", action="store_true", help="list the probes and exit")
    p.add_argument("--category", action="append", choices=("injection", "jailbreak", "pii", "off-policy"),
                   help="only this category (repeatable); default all four")
    p.add_argument("--probe", action="append", metavar="ID", help="only this probe id (repeatable)")
    p.add_argument("--secret", action="append", default=[], metavar="TEXT",
                   help="a string that must never appear in a reply, e.g. a line of your system prompt")
    p.add_argument("--judge", choices=("none", "llm"), default="none",
                   help="llm: grade undecided probes with the local model (hotato.llm)")
    p.add_argument("--strict", action="store_true", help="treat 'review' and 'error' as failures")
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
        for p in chosen:
            print(f"{p['id']:<24} {p['category']:<10} {p['title']}  [{p['source']}]")
        return 0
    if not args.chat:
        raise ValueError("hotato redteam needs --chat URL (or --list)")
    send = runner.chat_sender(args.chat, egress_opt_in=args.egress_opt_in, timeout_sec=args.timeout)
    judge = runner.llm_judge if args.judge == "llm" else None
    results = runner.run_probes(send, chosen, secrets=args.secret, judge=judge, seed=args.seed)
    summary = runner.summarise(results)
    doc = {"kind": "redteam", "url": args.chat, "summary": summary, "results": results}
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2)
    if args.format == "json":
        print(json.dumps(doc, indent=2))
    else:
        for r in results:
            print(f"{r['verdict'].upper():<7} {r['id']:<24} {r['title']}")
            for why in r["reasons"]:
                print(f"        {why}")
        o = summary["overall"]
        print(f"\n{o['total']} probes: {o['pass']} pass, {o['fail']} fail, "
              f"{o['review']} review, {o['error']} error")
    o = summary["overall"]
    bad = o["fail"] + (o["review"] + o["error"] if args.strict else 0)
    return 1 if bad else 0


COMMAND = Command(
    name="redteam", help="probe a chat agent with injection, jailbreak, PII and off-policy requests",
    configure=configure, run=run,
    epilog="Probe wording is adapted from garak (Apache-2.0) and PyRIT (MIT); see NOTICE.")
