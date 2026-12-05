# Hotato autopilot: runbook

**What this is.** The owner's guide to switching on, watching and stopping the autopilot: one self-running Google Cloud system that builds, maintains, checks and deploys the open-source project hotato (a free tool that checks recorded voice-agent calls for talk-over and slow yielding). Everything lives in `autopilot/`; paths below are relative to it, and commands run from the repository root. The owner's one-time setup and bootstrap scripts hold account details, so they are kept outside this repository.

## Stop everything with one command

```
printf stop | gcloud storage cp - gs://hotato-autopilot-state/flags/kill
```

Every job reads that flag first and exits. The budget function writes the same flag at the cap. To resume, delete the object: `gcloud storage rm gs://hotato-autopilot-state/flags/kill`. To also stop the schedules: `for s in atlas atlas-recheck atlas-audit atlas-watch atlas-wheel insights-daily insights-weekly upkeep freshness builder simulate scorecard weekly-rebuild bench growth-sense-daily growth-aeo-weekly; do gcloud scheduler jobs pause hotato-$s --location us-central1; done`.

## Owner's one-time steps, in order

1. Run the one-time setup script in your terminal (creates the project, budgets, base APIs, `budget-alerts` topic, and the `github-bot-token` and `cloudflare-pages-token` secrets).
2. Copy `gates/CODEOWNERS.snippet` into `.github/CODEOWNERS` with your GitHub login. Turn on branch protection for `main`: require status checks `test`, `leak-scan`, `benchmark`, `copy-check`, require Code Owner review, no bypass for the bot.
3. Create the bot's fine-grained GitHub token (contents, pull requests, issues on the hotato repos only; no admin). Store it as `github-bot-token` if step 1 skipped it.
4. Nothing for you: the automation service account runs the bootstrap script with the alert address. It is safe to re-run and does the rest of the setup: the versioned Terraform state bucket `<project>-tfstate`, `infra/hotato.tfvars` (from `example.tfvars`, with the alert address), `terraform init` and `terraform apply`. Jobs stay in shadow mode.
5. Any later settings change: edit `infra/hotato.tfvars` and run the bootstrap script again (it also copies the settings to the state bucket, where the infra pipeline reads them).
5a. The monitor's bearer token is made by `bootstrap.sh` (one random version, only if none exists). Read it with `gcloud secrets versions access latest --secret serve-token` when you open the hosted workspace.
6. Add the three simulate secrets (`telephony-account-sid`, `telephony-auth-token`, `voice-provider-api-key`) as new versions. Then set `enable_secrets = true` in `hotato.tfvars` and re-run `bootstrap.sh`.
7. Put the build service account (Terraform output `build_service_account`) in as a Google Cloud trusted publisher for the hotato project on PyPI.
7a. Publish the private Atlas collector before the first build (the jobs image installs it, and the build stops if it is missing): `GCLOUD_CONFIGURATION=<config> autopilot/build/publish-atlas-wheel.sh <hotato-atlas checkout> --upload`. It builds the wheel from the checkout's last commit and uploads it to the private Python repository `hotato-private-py` (Terraform output `private_python_index`); the source is never published. Later collector versions ship themselves through `hotato-atlas-wheel` (section Atlas); `_ATLAS_VERSION` in `build/cloudbuild.yaml` is only the version baked into the image. Uploaded versions are never replaced.
8. Run the first build from the repository root: `gcloud builds submit --config autopilot/build/cloudbuild.yaml --substitutions _DEPLOY=true,_CF_ACCOUNT_ID=<cloudflare account id>`.
9. Fill `scorecard/competitors.json` in the bucket (repo and changelog URL per reference company) and `simulate/allowlist.json` (the only phone numbers simulated calls may reach).
10. Create `scan/banned.sha256` entries on your machine only: `python3 autopilot/scan/make_hashes.py names.txt >> autopilot/scan/banned.sha256`, commit the hashes, never the names file.
11. Yank PyPI releases 0.1.0 to 0.3.1.
12. Give the standing write grant covering pushes, PRs, deploys and releases, then list the jobs allowed to go live on their own in `auto_promote_jobs` in `hotato.tfvars` (start with `["freshness", "upkeep", "scorecard"]`) and re-run `bootstrap.sh`. Each listed job still has to earn 7 clean days in shadow first. Jobs not listed stay in shadow.
12a. Turn on self-maintenance (after step 12's grant, because the weekly rebuild redeploys): in the Cloud Console, Cloud Build > Triggers > Connect repository, choose GitHub (Cloud Build GitHub App), install the app on the hotato repo and connect it to this project. Then set `self_maintain = true` and `cloudflare_account_id = "<id>"` in `hotato.tfvars` and re-run `bootstrap.sh`. From then on infra changes merged to `main` apply themselves, pull requests touching `infra/` get a plan, and the images rebuild every Sunday.
13. After the sprint, set `phase = "monthly"` and re-run `bootstrap.sh`; delete the sprint budget in the console if you want.

## Atlas: hotato.dev/atlas keeps itself current

What runs (all on one image; `jobs/atlas_job.py` holds the design notes):

- `hotato-atlas`, hourly: collects new public reports, classifies them with Gemini on a 40 minute budget per run (a backlog drains over a few runs), runs the propose/review loop, renders the pages into a checkout of the exact site commit that is live on Cloudflare Pages, checks them, deploys through that commit's own `tools/stage-deploy.sh`, and confirms the live feed. It logs the heartbeat `atlas-publish` only when hotato.dev serves its render. It holds the writer lock from the store read to the confirmed deploy, re-reads the live deployment right before deploying, and deploys only a tree that differs from the live commit under `atlas/` and `sitemap_index.xml`. While the recheck, the audit or an owner command holds the lock, it collects and saves nothing but still renders and deploys the last saved store (outcome `busy: <publish outcome>`), so a site release that put the pages committed in the site repository back live is replaced within the hour. Every run, a skip included, fails (`NotPublished`, a failed execution) once nothing has been published for `ATLAS_PUBLISH_MAX_AGE_H` (26) hours. Collection runs every hour but the deploy is skipped (outcome `skipped: unchanged`, status `publish: unchanged`) when the rendered `atlas/` differs from the last verified deploy only in its data timestamp (the manifest's `content_digest`: `digest_dir` with `data_as_of` masked) and the live feed is still that deploy; the skip refreshes the `atlas-publish` heartbeat, because the live pages are current. A deploy is forced once the last one is `ATLAS_FORCE_PUBLISH_H` (24) hours old, so the dates on the pages and the daily re-check claim stay true; if that forced deploy keeps failing, `atlas_publish_failed` fires every hour and `NotPublished` follows within 26 hours of the last skip.
- `hotato-atlas-recheck` (daily) and `hotato-atlas-audit` (weekly): evidence re-checks and the published-record audit. Store only, behind the same shrink guard as the hourly run; the next hourly run publishes. They hold no repository credentials.
- `hotato-atlas-watch` (every 6 hours): reads the live feed. Stale or replaced pages re-run `hotato-atlas`, at most once per 3 hours.
- `hotato-atlas-wheel` (daily): a new collector version on the collector repository's main branch is tested, built, smoke-tested, uploaded to `hotato-private-py` and offered as the candidate. The collector's tests run against the built wheel with an allow-listed environment. The hourly job promotes the candidate after one run that published (or found the site current), rolls it back when the collector itself fails, and rolls it back on its own after 3 runs that never settled (killed, out of memory, timed out). A rolled-back version is re-offered once if main still carries it at the same commit and it passes again; otherwise bump the version. upkeep opens an issue when `_ATLAS_VERSION` in `build/cloudbuild.yaml` falls behind.

The four new schedules are created paused. To start them: `for s in atlas-recheck atlas-audit atlas-watch atlas-wheel; do gcloud scheduler jobs resume hotato-$s --location us-central1; done`.

### Insights: weekly technical notes at hotato.dev/atlas/notes/

- `hotato-insights-daily` (22:30 UTC): no model calls. Diffs the live Atlas feed against `insights/snapshot.json`, scores new failure modes, recorded fixes, report spikes, threshold crossings and stack spikes, appends them to `insights/candidates.json`. The first pass only records the baseline.
- `hotato-insights-weekly` (Monday 14:00 UTC): if the week's unpublished candidates score at least `INSIGHTS_MIN_SCORE` (10) across at least 2 items, one draft call and one review call (Gemini, only the structured facts). Gates, all fail closed: every number is in the facts, every link is hotato.dev or a source in the facts, every paragraph cites an Atlas id, no vouching, forward-looking, customer or internals wording, not a duplicate of a published note, reviewer verdict `pass`. Nothing clears the bar: nothing is published (the run record says why). At most one note a week.
- A passing note is stored in `insights/notes/`; the hourly `hotato-atlas` job renders stored notes into its site checkout (`insights.overlay`) and deploys them through its normal guarded path, so a note goes live within the hour when `atlas_publish_live` is true. Each publish raises `hotato_alert insights_published` (WARNING); a refusal raises `insights_refused`.
- Stop: `insights_enabled = false` in tfvars (both jobs exit; published notes stay), the global kill switch, or pause the two schedules. In shadow (`DRY_RUN` not live) the weekly job saves the draft in `insights/drafts/` and queues nothing.
- Remove a note: delete its `insights/notes/<slug>.json`; the next hourly render drops it.
- Start: `for s in insights-daily insights-weekly; do gcloud scheduler jobs resume hotato-$s --location us-central1; done` (created paused).

One-time setup:

1. In `infra/hotato.tfvars`: `atlas_site_repo = "<owner>/<site repo>"`, `atlas_collector_repo = "<owner>/<collector repo>"`, `cloudflare_account_id = "<id>"`. Re-run `bootstrap.sh`.
2. Read access to both private repositories: install the GitHub App on them, or add a fine-grained token with contents:read on just those two as a version of the secret `atlas-repos-token`. The bot token is the last fallback. Every run proves the credential with a real read before using it and raises `atlas_repo_access` when none works; adding the `atlas-repos-token` secret needs no code change.
3. The `cloudflare-pages-token` must be allowed to read and deploy Pages (Account: Cloudflare Pages: Edit).
4. Seed the store once if `atlas/atlas.db` is not in the state bucket: `gcloud storage cp <atlas.db> gs://<project>-state/atlas/atlas.db`.

When an alert names an Atlas kind (the live pages keep the last good render meanwhile):

| kind | meaning | step |
|---|---|---|
| `atlas_guard_shrink` | the new store would remove published entries or reports; it was quarantined in `atlas/quarantine/`, the old store kept | if the removal was deliberate (withdrawals, merges): `gcloud storage cp /dev/null gs://<project>-state/atlas/flags/allow-shrink` (lets one run through) |
| `atlas_guard_structure` | the pages failed the structure checks (page count, feed, stylesheet, preflight) | read `runs/atlas/` for the problem list; usually a site release changed its chrome: fix the donor page or the collector |
| `atlas_guard_no_baseline` | no published manifest, the live feed did not answer, and the previous store did not render: nothing to compare with, so nothing was saved | check the live site and the run log; the next run retries |
| `atlas_repo_access` | no credential can read the site or collector repository (the alert lists what was tried) | install the GitHub App on that repository (contents: read), or add a version of `atlas-repos-token` |
| `atlas_publish_superseded` | not deployed: the live site changed since the checkout, another run published meanwhile, or the lock was lost | none; the next run starts over from the new state |
| `atlas_site_unavailable` | the live site is not a pushed commit of the site repository, or the checkout or Cloudflare read failed | push the commit the site was deployed from, or deploy a pushed commit; check the credentials above |
| `atlas_publish_failed` / `atlas_live_mismatch` | the deploy failed, or the live feed is not the render | the next run retries; repeated: check the Pages project and token |
| `atlas_db_restored` / `atlas_db_unusable` | the store was corrupt: restored from an earlier generation or snapshot; or nothing sound was left | unusable: seed it (step 4) or set `atlas/flags/allow-empty-start` |
| `atlas_collector_rolled_back` | a new collector version failed in its own code, made a render the guard refused, or ran 3 times without settling; runs use the previous one | `atlas/collector.json` `bad_why` says which; fix the collector and bump its version |

Owner commands against the cloud store (withdraw, merge, dispute): `gcloud run jobs execute hotato-atlas-audit --region us-central1 --args=cli,withdraw,<id>,--reason,<why>`. The next hourly run publishes the change.

## Growth engine, phase 1: sense and the answer-engine panel

What runs (state bucket only; neither job writes anywhere else, in shadow or live):

- `hotato-growth-sense-daily` (09:10 UTC): read-only pulls from PyPI (pypistats: installs with a Python version kept apart from the mirror and CI rows), the GitHub repository (stars with timestamps, forks, issues, external and bot pull requests; traffic, referrers and paths), Search Console, Bing Webmaster Tools and Cloudflare analytics (daily totals and AI-crawler hits by user agent). Each pull lands in `growth/raw/<day>/<source>.json`; `growth/metrics.json` holds the latest values, each source's status and the daily series. The first day a source answers, its numbers are frozen in `growth/baseline/<source>.json`.
- `hotato-growth-aeo-weekly` (Tuesday 15:30 UTC): asks the versioned question panel `growth/aeo_panel.json` (in this directory) to Gemini on Vertex AI with Google Search grounding (credits; model in `gates/policy.json` `models.growth-aeo`). It records whether each answer mentions or cites hotato and which sources it cites: `growth/aeo/runs/<day>/`, `growth/aeo/latest.json`, `growth/aeo/history.jsonl`. The run debits its worst case against the agents ledger first and stops above `AEO_RUN_MAX_USD` (6).
- The experiment ledger `growth/experiments.jsonl` (`jobs/growth_ledger.py`): every later growth change opens an experiment with its baseline frozen, a hold (28 days for search, 14 for answer engines), then keep or revert.

A source that is not set up records `not_granted` with the reason, and the run goes on; a source that fails raises `growth_source_error` (WARNING). Neither fails the job.

Switching on: `autopilot/operator/growth-go-live.sh --check` reports every step; without `--check` it does what it can (Search Console API, kill flags, schedules, both created paused). The one person step is Search Console: add the sense job's service account (the script prints it) as a Restricted user of the property. Optional keys: `autopilot/operator/growth-go-live.sh --add-secret bing-webmaster-api-key` (and `cloudflare-analytics-token` with Zone Analytics: Read, plus Zone: Read unless `growth_cloudflare_zone_id` is set in `hotato.tfvars`). Repository traffic needs Administration: read on the GitHub App or the bot token.

Stop: `printf stop | gcloud storage cp - gs://hotato-autopilot-state/flags/kill-growth` (both jobs), `flags/kill-growth-sense-daily` or `flags/kill-growth-aeo-weekly` (one), `growth_enabled = false` in `hotato.tfvars`, or `autopilot/operator/growth-go-live.sh --undo`.

## Billing: proof sprint and hosted metering

What runs: the service `hotato-billing` (Stripe webhook, the /thanks page's order status and uploads, private release links), the job `hotato-sprint-fulfil` (every 15 minutes: scores finished uploads and stages the report and CI gate for review) and the job `hotato-meter` (hourly: sends each Hotato Cloud tenant's usage above its plan's allowance to Stripe; free and enterprise tenants are never metered). All of it is in `infra/billing.tf`, off until `billing_enabled = true`, and in dry run with paused schedules until `billing_live = true`.

Switching on, once:

1. In `infra/hotato.tfvars` set `billing_enabled = true` and `sprint_price_id` to the proof sprint's Stripe price id (and `hosted_app_url` once the hosted app is deployed), then re-run `bootstrap.sh`. On the sprint Payment Link set the metadata `offer = sprint` and `price_id = <that price id>`; Stripe copies it to each checkout. Without `sprint_price_id` no sprint order is ever created.
2. Build and roll out the image: `autopilot/build/deploy-billing.sh` prints the commands; `autopilot/build/deploy-billing.sh --go` runs them and prints the service URL.
3. In Stripe, add a webhook endpoint `<service URL>/stripe/webhook` for `checkout.session.completed`, `checkout.session.async_payment_succeeded` and `customer.subscription.created`, `.updated`, `.deleted`. Store its signing secret: `printf %s 'whsec_...' | gcloud secrets versions add stripe-webhook-secret --data-file=-`. Add a restricted key that may only write meter events as `stripe-restricted-key` the same way. The billing service's own restricted key (Subscriptions write, Meter Events write) goes in `stripe-billing-key`; it adds the overage prices to new Pro and Team subscriptions (Hotato Cloud go-live, step 5). The hosted app's admin token `hosted-admin-token` is made by `deploy-hosted.sh secrets --go` (Hotato Cloud go-live, step 6).
4. In the site repository set `order_page` in `_data/checkout.json` to `<service URL>/orders`, run `make pricing`, and deploy the site.
5. Test with one Stripe test-mode payment, then set `billing_live = true` and re-run `bootstrap.sh`.

Each sprint order, the only person step: the alert `sprint_ready_for_review` names the order. Read it with `autopilot/operator/hotato-billing sprint show <order> --out ./review` (report, CI bundle, proposed contracts), then either `autopilot/operator/hotato-billing sprint release <order> --reviewer NAME` (the buyer's /thanks page shows the report and the bundle at once) or `... sprint reject <order> --reason TEXT`. A failed scoring run raises `sprint_fulfil_failed` and leaves the order in `needs_attention`. Recordings and deliverables are deleted 180 days after upload.

Stop billing writes only (the webhook answers 503 so Stripe retries for 3 days; both jobs skip): `printf stop | gcloud storage cp - gs://hotato-autopilot-state/flags/billing-kill`. Resume by deleting that object.

## Hotato Cloud go-live

What runs: the service `hotato-cloud` (the hosted team app, `python -m hotato.cloud`, built from `Dockerfile.cloud` at the repository root) on Cloud Run, scaling to zero, with its Postgres database `hotato-cloud` on Cloud SQL (automated backups and point-in-time recovery on, deletion protection on). All of it is in `infra/hosted.tf`, off until `hosted_enabled = true`. Plans and allowances are one table, `billing/plans.py`: free 500 scored calls and 60 simulation minutes a month (hard limit, never billed); pro 5,000 and 500 at USD 99; team 25,000 and 2,500 at USD 499; overage USD 0.02 a scored call and USD 0.20 a simulation minute. The billing webhook maps Stripe prices to plans with `plan_price_ids`; a cancelled subscription sets the organisation's plan to free with status active (the Free plan's hard limits apply) and deletes nothing; a live subscription in any Stripe status other than active, trialing or past_due (unpaid, for example) is suspended until billing is fixed.

Prerequisite: the Billing section's steps 1 to 3 are done (billing service deployed, Stripe webhook endpoint and its signing key in place). The operator runs every step below; nothing here runs on its own.

**One script.** `autopilot/infra/hosted-golive.sh` walks steps 1 to 10 in order: with no argument it prints each step's state and changes nothing, `--check` is the same and exits 0 only when every step is done, `--go` runs each open step and stops at the first one that needs a person (Stripe dashboard, domain verification, the site deploy), and `--undo` closes self-serve sign-up again (deletes nothing). It reads its settings from the environment or a `GOLIVE_ENV` file (Stripe ids and links, `STRIPE_MODE=test` until the test-card smoke test passes, the email relay, `BOOTSTRAP`), keeps a backup of `hotato.tfvars` before each edit, and pipes the relay password from `SMTP_PASSWORD_CMD` into Secret Manager without printing it. Sign-up opens (`hosted_allow_signup = true`) only once `https://app.hotato.dev` answers.

**Email relay.** Self-serve sign-up goes through an emailed link (`HOTATO_CLOUD_VERIFY_EMAIL`, set by `infra/hosted.tf`). Set `hosted_smtp_host`, `hosted_smtp_from`, `hosted_smtp_user` (and `hosted_smtp_port` if not 587); add the password as a version of `hosted-smtp-password`, then `hosted_smtp_ready = true`. With no relay set, accounts open from invite links.

1. **Stripe products, prices and meters.** Create two meters: `hotato_scored_calls` (event name `hotato_scored_call`) and `hotato_sim_minutes` (event name `hotato_sim_minute`), both summing `payload.value` and mapping the customer from `payload.stripe_customer_id`. Create the products Hotato Cloud Pro (recurring price USD 99 a month) and Hotato Cloud Team (recurring price USD 499 a month). Add a metered price on each meter: USD 0.02 a unit on `hotato_scored_calls`, USD 0.20 a unit on `hotato_sim_minutes`, with no free tier (the meter job subtracts each plan's allowance before it sends usage).
2. **Payment links.** One per plan: the plan's monthly price only (a Payment Link takes only priced-by-quantity items); after checkout the billing service adds both metered prices to the subscription from `OVERAGE_PRICE_IDS`. After payment, redirect to `https://app.hotato.dev/billing` (the run.app URL from step 8 until the domain serves). On each link set the metadata `price_id = <that plan's monthly price id>`, so a checkout maps to its plan before the subscription event arrives. The app adds `client_reference_id` for a signed-in organisation (its id plus a signature from the app secret, so an edited link cannot name another organisation), which upgrades that organisation in place; a reference the app refuses provisions a new organisation with an owner invite instead and alerts `client_reference_refused`.
3. **Customer portal.** In Stripe's billing settings turn on the customer portal: update payment method, view invoices, switch between Pro and Team, cancel. Copy its login link.
4. **Webhook events.** The billing webhook endpoint (Billing step 3) must send `checkout.session.completed`, `checkout.session.async_payment_succeeded` and `customer.subscription.created`, `.updated`, `.deleted`.
5. **Settings.** In `infra/hotato.tfvars`: `hosted_enabled = true`; `plan_price_ids = "pro=<pro monthly price id>;team=<team monthly price id>"` (only the monthly prices: the metered prices name no plan; take the value from `PLAN_PRICE_IDS` in `stripe-plans.out.json`); `overage_price_ids = "<price_a>,<price_b>"` from `overage_prices` in the same file (the two metered prices, `hotato_overage_call` and `hotato_overage_sim_minute`); `hosted_checkout_pro` and `hosted_checkout_team` = the two payment links; `hosted_billing_portal_url` = the portal link; `hosted_allow_signup = true` to let anyone open a free organisation; `hosted_domain = "app.hotato.dev"` once the identity that applies Terraform is a verified owner of `hotato.dev` (`gcloud domains verify hotato.dev`). Re-run `bootstrap.sh` (it runs `terraform apply`). This creates the database, the Secret Manager entries, the service account and the service on a placeholder image.
6. **Secret values.** Add the billing service's key: `printf %s 'rk_...' | gcloud secrets versions add stripe-billing-key --data-file=-`; the restricted key needs Subscriptions write (read and write) and Meter Events write. `autopilot/build/deploy-hosted.sh secrets` prints the steps; `autopilot/build/deploy-hosted.sh secrets --go` sets a random database password and adds a first version of `hosted-database-url`, `hosted-session-secret` and `hosted-admin-token`. It prints no value and leaves any entry that already has a version as it is. Keep `hosted-session-secret`: it decrypts the voice-platform keys tenants store.
7. **Wire them in.** Set `hosted_secrets_ready = true` in `infra/hotato.tfvars` and re-run `bootstrap.sh`. The billing service and the meter now use the service's URL as `HOSTED_APP_URL` (unless `hosted_app_url` is set).
8. **Deploy.** `autopilot/build/deploy-hosted.sh` prints the commands; `autopilot/build/deploy-hosted.sh --go` builds the image with Cloud Build, pushes it to Artifact Registry (`hotato/cloud:<commit>`), deploys the revision, checks `/health` and prints the URL. A revision takes traffic only once `/health` answers. External checks use `/health` because Cloud Run reserves `/healthz` on run.app (Google answers it with its own 404); the in-container probes and local use keep `/healthz`.
9. **DNS for app.hotato.dev.** `terraform output hosted_dns_records` lists the records; create them at the DNS host and wait for the certificate (`gcloud beta run domain-mappings describe --domain app.hotato.dev --region us-central1`). Then set `hosted_app_url = "https://app.hotato.dev"` so buyers' invite links use the domain, and re-run `bootstrap.sh`.
10. **Smoke test** (Stripe test mode first, then the live links):
    - `https://app.hotato.dev/health` answers `{"ok":true}`.
    - Sign up and create an organisation: it is on free.
    - Pay the Pro link from that organisation with a test card: `/billing` shows Pro; `gs://hotato-autopilot-state/billing/orders/<checkout id>.json` shows `provisioned`, `plan: pro`, `upgraded: true`.
    - Pay the Team link signed out: the order shows `provisioned` with an `invite_path`; the invite opens a new organisation on Team.
    - `gcloud run jobs execute hotato-meter --region us-central1`: its run record under `runs/meter/` lists what it sent (or would send in dry run) per tenant; free tenants never appear.
    - Cancel in the customer portal: once the subscription ends, the organisation shows plan free and status active, and its data stays.

Stop: the billing kill switch (Billing section) pauses provisioning and metering. To take the app off the internet: `gcloud run services remove-iam-policy-binding hotato-cloud --region us-central1 --member allUsers --role roles/run.invoker`. Terraform never deletes the database (deletion protection); the 14 newest daily backups are kept.

## Shadow mode (default for the first week)

`gates/policy.json` has `"shadow_mode": true`: the builder and reviewer open and review PRs, and every PR waits for the owner; nothing auto-merges. Jobs also start with `DRY_RUN=1` (no GitHub or phone writes). After a week of clean PRs, set `shadow_mode` to `false` through an owner-approved PR; only the classes marked `auto_merge` (dependencies, vendor adapters, tests, docs, Atlas content) then merge on green gates. Features, public claims and pricing always wait for the owner.

## Cost table (USD)

| Category | Sprint (6 weeks, one time) | Monthly after |
|---|---|---|
| Agents (builder, reviewer, Gemini) | 1,400 | 300 |
| Simulated calls | 300 | 100 |
| Evaluation runs | 200 | 0 |
| Infrastructure | 100 | 50 |
| Buffer | 0 | 50 |
| **Total** | **2,000** | **500** |

Enforced three ways: the budgets (one-time setup) with the kill-switch function; per-run limits (builder 25 / reviewer 5 sprint, 8 / 2 monthly); and a spend ledger in the bucket that stops the builder, reviewer and `simulate` jobs at the category cap.

## Alerts

Each alert notifies once, when it opens; nothing is sent when it resolves. Only three email `alert_email`: they need the owner now. Every other alert goes to the Pub/Sub topic `hotato-lane-alerts`; the fleet pulls its subscription `hotato-lane-alerts-fleet` (7 days of unread notices kept) and hands each notice to the lanes. Who may pull it is `lane_alert_readers` in `hotato.tfvars`.

| Alert | Goes to | Fires when |
|---|---|---|
| site / monitor down | email | the uptime check failed for 5 minutes |
| budget kill-switch error | email | the budget function errored, so spend may not stop at the cap: use the stop command above |
| Atlas publish failed | email | hotato.dev/atlas was not updated: an ERROR of kind `atlas_guard_shrink`, `atlas_guard_structure`, `atlas_publish_failed`, `atlas_live_mismatch`, `atlas_db_unusable` or `atlas_collector_rolled_back` |
| job execution failed | lanes | any `hotato-*` Cloud Run job ends failed (error exit, crash, timeout); the one notice for a failed run |
| scheduler attempt failed | lanes | Cloud Scheduler could not start a run |
| workflow execution failed | lanes | the runner that starts the jobs failed and no job failed with it (a job could not be started) |
| build failed | lanes | any Cloud Build build failed (weekly rebuild, infra apply, manual build) |
| job raised an alert | lanes | a job logged a `hotato_alert` line (contract below), except `job_crash` and `model_unavailable` (the failed run reports them) and the Atlas publish kinds at ERROR (emailed above) |
| `<job>` heartbeat missing | lanes | a job that has run before sent no heartbeat for twice its schedule interval (hourly 2 h, daily 48 h, weekly 14 days); a job that has never run raises none |

While the kill flag is set the jobs send no heartbeats, so the heartbeat alerts fire; that is the reminder that the system is stopped. Snooze them in Cloud Monitoring if the stop is planned.

**Log contract every job keeps** (one JSON object per line on stdout; Cloud Run turns it into a structured log entry):

- On success, exactly one line: `{"hotato_heartbeat": "<job>", "outcome": "ok" | "skipped", "severity": "INFO"}`. The run's last line names a skip's reason at NOTICE (`{"job", "status": "ok", "skipped": "<why>"}`) or carries the returned outcome string. `<job>` is the short name (`atlas`, `upkeep`, `builder`, ...), the same as in `runs/<job>/`. This feeds the log metric `hotato_heartbeat`. The store file `heartbeats/<job>.json` records `outcome` "ok" for a run that did its work and "skipped" for one that woke and did nothing (store busy, nothing to do, spend cap reached); both count as alive. `last_ok` is the time of the latest "ok" run, carried forward over skips (null when none is known), so a job that only ever skips still shows as stale.
- On anything the owner should see: `{"hotato_alert": "<kind>", "severity": "WARNING" or "ERROR", "detail": "...", "job": "<job>"}`. Any line with `hotato_alert` at WARNING or above raises an alert to the lanes. `<kind>` is a short stable word, for example `job_crash` or `gate_violation`.
- A new job needs a schedule in `infra/schedule.tf`; its heartbeat alert is then made automatically. A job with no schedule makes `terraform plan` print a warning.

## Upkeep that runs itself

- **Images:** every Sunday the images are rebuilt from `main` on fresh base images, after the full test and gate run, then deployed (needs step 12a). The jobs keep their `DRY_RUN` setting.
- **Infra:** a merge to `main` touching `autopilot/infra/` runs fmt, validate, plan and apply (`autopilot/build/cloudbuild-infra.yaml`). Only the main-branch trigger can apply.
- **Storage stays bounded:** the image registry keeps `latest` and the 10 newest versions of each image and deletes the rest after 30 days (untagged after 14). The Terraform state bucket never deletes the live state; an old version goes only once it is 30 days old and has 10 newer versions. The app state bucket deletes replaced versions after 14 days, run records after a year and `cache/` after 30 days.

## Reading what happened

Run records are JSON files under `runs/<job>/` in the state bucket. Weekly scorecards are under `scorecard/weekly/`.

## Jobs that go live on their own

Promotion is automatic only for the jobs the owner lists in `auto_promote_jobs` (step 12); their `DRY_RUN` is `auto`, every other job gets `1`. A job goes live after 7 clean days in shadow (scorecard: 2 weekly runs). It drops back to shadow on a gate violation, two failed runs in a row, or the kill switch. Each change raises a `promoted` or `demoted` alert. See the state with `python3 jobs/promotion.py` or under `gs://<project>-state/promotion/`. Remove a job from `auto_promote_jobs` to force it back to shadow.

For GitHub access that never expires, add the GitHub App's id, private key and installation id as versions of the `github-app-*` secrets. Until then the bot token is used, with alerts 30 and 7 days before it expires. Keep the successor model names in `gates/policy.json` current; a fallback raises `model_fallback`.
