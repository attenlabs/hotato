"""hotato-billing: the operator's commands for proof sprint orders.

  hotato-billing sprint list [--status review]
  hotato-billing sprint show ORDER [--out DIR]       summary; --out downloads the review files
  hotato-billing sprint release ORDER --reviewer NAME [--dry-run]
  hotato-billing sprint reject ORDER --reason TEXT   back to needs_attention

Needs Google credentials that can read and write the state and sprint buckets
(STATE_BUCKET default hotato-autopilot-state, SPRINT_BUCKET default hotato-autopilot-sprints).
Sends nothing: the buyer sees the release on the page they paid from.
"""
import argparse
import json
import os
import sys

import common
from billing import blobs as blobs_mod
from billing import sprint, webhook


def main(argv=None, store=None, blobs=None, out=sys.stdout):
    p = argparse.ArgumentParser(prog="hotato-billing")
    sub = p.add_subparsers(dest="area", required=True)
    sp = sub.add_parser("sprint").add_subparsers(dest="cmd", required=True)
    ls = sp.add_parser("list")
    ls.add_argument("--status")
    sh = sp.add_parser("show")
    sh.add_argument("order")
    sh.add_argument("--out")
    rl = sp.add_parser("release")
    rl.add_argument("order")
    rl.add_argument("--reviewer", required=True)
    rl.add_argument("--dry-run", action="store_true")
    rj = sp.add_parser("reject")
    rj.add_argument("order")
    rj.add_argument("--reason", required=True)
    a = p.parse_args(argv)

    os.environ.setdefault("STATE_BUCKET", "hotato-autopilot-state")
    os.environ.setdefault("SPRINT_BUCKET", "hotato-autopilot-sprints")
    store = store or common.Store()
    blobs = blobs or blobs_mod.from_env()
    say = lambda s: print(s, file=out)  # noqa: E731

    try:
        if a.cmd == "list":
            for key in store.list_keys("billing/orders/"):
                o = store.get_json(key) or {}
                if o.get("offer") == "sprint" and (not a.status or o.get("status") == a.status):
                    say(f"{o['session_id']}  {o.get('status'):<16} {o.get('created', '')[:16]}  "
                        f"{o.get('email') or ''}")
            return 0
        o = sprint.get(store, a.order)
        if a.cmd == "show":
            say(json.dumps({k: o.get(k) for k in ("status", "email", "name", "repo", "stack",
                                                  "created", "done_at", "review_at", "summary",
                                                  "attention")}, indent=2))
            if a.out:
                os.makedirs(a.out, exist_ok=True)
                for b in blobs.list(sprint.review_prefix(a.order)):
                    dest = os.path.join(a.out, b["key"].rsplit("/", 1)[-1])
                    blobs.download(b["key"], dest)
                    say(f"downloaded {dest}")
            return 0
        if store.exists(webhook.KILL_KEY):
            say("refused: billing kill switch is set (flags/billing-kill)")
            return 3
        if a.cmd == "release":
            if a.dry_run:
                missing = [f for f in sprint.REVIEW_FILES
                           if not blobs.exists(sprint.review_prefix(a.order) + f)]
                say(f"dry run: status {o['status']} (needs review); missing files: {missing or 'none'}")
                return 0 if o["status"] == "review" and not missing else 2
            sprint.release(store, blobs, a.order, a.reviewer)
            say(f"released {a.order}: the buyer's page now links the report and the CI bundle")
            return 0
        if a.cmd == "reject":
            sprint.reject(store, a.order, a.reason)
            say(f"{a.order}: needs_attention")
            return 0
    except sprint.NotFound:
        say(f"no sprint order {a.order}")
        return 2
    except sprint.Refused as exc:
        say(f"refused: {exc}")
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
