"""``hotato cloud``: the self-hosted team server (the console on Postgres), plus
``push`` to send artifacts to one. Registered through the command seam."""

from hotato.commands import Command

_EPILOG = ("Exit codes: 0 = done, the server ran and shut down cleanly, or every artifact was "
           "accepted; 1 = the server rejected at least one artifact, or check-accounts listed "
           "something; 2 = the [cloud] extra "
           "is missing, HOTATO_CLOUD_SECRET is missing or too short, nothing to push, an "
           "unreadable file, or the server was unreachable.\n\n"
           "Examples:\n"
           "  hotato cloud serve --host 0.0.0.0 --port 8080\n"
           "  hotato cloud push ./out --url https://hotato.example.com --project PROJECT_ID --token $T\n"
           "  hotato cloud admin create-user you@example.com --org 'My team'\n"
           "  hotato cloud admin check-accounts\n"
           "  hotato cloud admin reset-user you@example.com\n"
           "Self-hosting with Postgres: docs/SELF-HOST.md. The one-machine console is `hotato ui`.")


def configure(parser):
    sub = parser.add_subparsers(dest="cloud_command", required=True, metavar="serve|push|admin")
    sv = sub.add_parser("serve", help="run the team server",
                        description="Run the team server with uvicorn. Needs HOTATO_CLOUD_SECRET; "
                                    "DATABASE_URL picks the database (a SQLite file by default, "
                                    "Postgres for a team).")
    sv.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    sv.add_argument("--port", type=int, default=8080, help="port (default 8080)")
    ps = sub.add_parser("push", help="post test-run and monitor-event artifacts to a server",
                        description="Read one artifact file or a directory of .json/.jsonl files "
                                    "and post each hotato.testrun.v1 and hotato.monitorevent.v1 "
                                    "to the server. Other files are skipped and named. Needs no "
                                    "extra install.")
    ps.add_argument("path", metavar="FILE_OR_DIR")
    ps.add_argument("--url", default=None, help="server address (or HOTATO_CLOUD_URL)")
    ps.add_argument("--project", default=None, help="project id from Settings (or HOTATO_CLOUD_PROJECT)")
    ps.add_argument("--token", default=None, help="project API token (or HOTATO_CLOUD_TOKEN)")
    ps.add_argument("--format", choices=("text", "json"), default="text",
                    help="json prints one result object (default text)")
    ps.add_argument("--allow-insecure", action="store_true",
                    help="allow sending the token over plain http to a non-local host")
    ad = sub.add_parser("admin", help="server administration")
    asub = ad.add_subparsers(dest="admin_command", required=True,
                             metavar="create-user|reset-user|check-accounts")
    cu = asub.add_parser("create-user", help="create an account with its own organisation and "
                                             "first project",
                         description="Create an owner account directly in the database. The "
                                     "password is prompted for (or taken from "
                                     "HOTATO_CLOUD_NEW_PASSWORD in scripts).")
    cu.add_argument("email")
    cu.add_argument("--org", default="My organisation", help="organisation name")
    cu.add_argument("--format", choices=("text", "json"), default="text",
                    help="json prints one result object (default text)")
    ru = asub.add_parser("reset-user", help="take every way in off an account",
                         description="Remove an account's password, second factor, open sessions "
                                     "and linked sign-ons, and the API tokens and unused "
                                     "invitations made with it. The account stays in its "
                                     "workspaces. The person then signs in with an emailed link or "
                                     "single sign-on.")
    ru.add_argument("email")
    ru.add_argument("--set-password", action="store_true",
                    help="also set a new password, for a server without email or single sign-on "
                         "(prompted for, or taken from HOTATO_CLOUD_NEW_PASSWORD)")
    ca = asub.add_parser("check-accounts", help="list accounts and tokens to look at after an "
                                                "upgrade",
                         description="List accounts with a password that also came in by single "
                                     "sign-on, SCIM or an emailed link, and API and SCIM tokens "
                                     "whose maker left or is no longer an owner. It changes none "
                                     "of them. Exits 1 when it lists something.")
    for q in (ru, ca):
        q.add_argument("--format", choices=("text", "json"), default="text",
                       help="json prints one result object (default text)")


def run(args) -> int:
    from hotato import cloud_cli
    if args.cloud_command == "serve":
        return cloud_cli._cmd_serve(args)
    if args.cloud_command == "push":
        fn, name = cloud_cli._cmd_push, "cloud push"
    else:
        name = f"cloud admin {args.admin_command}"
        fn = {"create-user": cloud_cli._cmd_create_user,
              "reset-user": cloud_cli._cmd_reset_user,
              "check-accounts": cloud_cli._cmd_check_accounts}[args.admin_command]
    if getattr(args, "format", "text") == "json":
        return cloud_cli.json_envelope(name, lambda: fn(args))
    return fn(args)


COMMAND = Command(
    name="cloud",
    exit_codes=((0, "completed"),
                (1, "rejected upload or account check finding"),
                (2, "usage or operational error")),
    help="the self-hosted team server: serve it, push artifacts to it, create accounts",
    description="The team server is the console (hotato ui) on a shared database. It adds "
                "accounts, organisations, roles and single sign-on for a team. Needs pip install "
                "'hotato[cloud]'; push needs nothing.",
    epilog=_EPILOG,
    configure=configure,
    run=run,
)
