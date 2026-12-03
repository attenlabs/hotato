# Deploying the hosted stack

Merging to `main` deploys hotato's Google Cloud stack (project `hotato-autopilot`, region
`us-central1`). The GitHub Actions workflow `.github/workflows/deploy.yml` runs
`autopilot/build/pipeline.sh`, which:

1. **Plans Terraform** for `autopilot/infra` on every run. It **applies** the plan only when
   `autopilot/infra` changed since the last apply. A plan that deletes or replaces a resource is
   refused unless the run is started by hand with `allow_destroy`. After an apply the gate is a
   fresh plan with nothing left to change.
2. **Builds** an image with Cloud Build for each component whose sources changed, and only for
   those.
3. **Deploys** it to that component's Cloud Run services and jobs.
4. **Gates** the deploy, and **rolls back** to the previous revision when the gate fails.

No JSON keys are used. GitHub's OIDC token is exchanged for short-lived Google credentials through
Workload Identity Federation (`google-github-actions/auth`).

## Components

| component | built from | deployed to | gate |
|---|---|---|---|
| infra | `autopilot/infra` | Terraform state in `gs://hotato-autopilot-tfstate` | apply succeeds, re-plan is empty |
| jobs | `autopilot/build/cloudbuild.yaml` (tests, leak scan, copy check, benchmark, then the jobs and monitor images) | every `hotato-*` Cloud Run job except the two billing jobs and `hotato-cloud-retention`; service `hotato-monitor` | revisions ready and serving, image matches, `/robots.txt` answers when the monitor is public; `autopilot/operator/bench-go-live.sh --check` |
| billing | `autopilot/build/cloudbuild-billing.yaml` | service `hotato-billing`; jobs `hotato-sprint-fulfil`, `hotato-meter` | revision ready and serving, `/healthz` answers |
| hosted | `autopilot/build/cloudbuild-hosted.yaml` | service `hotato-cloud`; job `hotato-cloud-retention` (the daily retention purge) | revision ready and serving, `/healthz` answers; `autopilot/infra/hosted-golive.sh --check` |

The pipeline skips `billing` and `hosted` until Terraform has created them. It also skips `hosted`
until the service's secrets are wired, as `deploy-hosted.sh` does.

A component counts as **changed** when a file under its paths (listed in `paths()` in `pipeline.sh`)
differs between `HEAD` and the commit it last deployed. Each successful deploy writes that commit
to a small ledger, `gs://hotato-autopilot-state/deploy/<component>.json`. If a deploy fails, nothing
is recorded, so the next merge tries that component again. A ledger that cannot be read stops the run;
it is never treated as "not deployed". The first run has no ledger, so it applies any pending
Terraform changes and redeploys every provisioned component. Start it by hand with `dry_run` first
to see what it would do.

### The `--check` gates

Each existing `--check` runs once before the deploy and once after. The gate fails when a step the
check reported as done before the deploy is no longer done after it, or when the whole check passed
before and fails after. A step that was still open before (`bench-go-live.sh` with its schedule
paused, or the Stripe and email steps of `hosted-golive.sh`, which read settings the workflow does
not have) does not block deploys. Those steps gate nothing until they are done.

### Rollback

Before deploying, the pipeline records each service's ready revision and image, and each job's
image. On a failed deploy or gate:

- **Services:** traffic goes back to the previous revision at once. The previous image is then
  deployed again as a new revision serving 100%, so the service keeps serving "latest" and
  Terraform sees no drift.
- **Jobs:** they get their previous image back.

The workflow run then fails, and the other components still ship.

The services and jobs ignore `client` and `client_version` in Terraform, as they already ignore the
image, so a gcloud rollout does not show up as drift in the next plan.

Terraform has no automatic rollback. The state bucket is versioned, so to roll back infra, revert the
commit; the revert's merge runs the pipeline again.

## Running it

- **Automatically:** on every push to `main`. One deploy runs at a time; a newer merge waits.
- **By hand:** Actions > deploy > Run workflow, on `main`. Inputs:
  - `force`: `all` or a list such as `jobs,hosted`, to redeploy unchanged components
  - `allow_destroy`: allow a plan that deletes or replaces resources
  - `dry_run`: print every change and make none
- **Locally**, with the same steps and the fleet credentials:

  ```bash
  CLOUDSDK_ACTIVE_CONFIG_NAME=fleet autopilot/build/pipeline.sh changed
  CLOUDSDK_ACTIVE_CONFIG_NAME=fleet autopilot/build/pipeline.sh --dry-run ship jobs
  ```

Re-runs are safe. A commit whose image already exists is not built again, and a service or job
already on the target image is left alone.

The run's summary lists each component's result and the Terraform plan's resource changes. The
summary shows resource addresses only, never values: the repository and its logs are public.

## One-time setup (operator)

```bash
autopilot/operator/install-deploy-pipeline.sh --dry-run   # what it would change
autopilot/operator/install-deploy-pipeline.sh             # do it (idempotent)
autopilot/operator/install-deploy-pipeline.sh --check     # exit 0 when every item is done
```

The setup script runs with gcloud configuration `fleet` (owner on the project) and `gh` (admin on
the repository). It creates:

- **Pool `hotato-deploy` with provider `github-main`.** The provider accepts a token only from
  repository `attenlabs/hotato`, matched by its numeric id. The token must also come from branch
  `main`, from workflow file `.github/workflows/deploy.yml`, and from environment `production`. A
  pull request, a fork or any other workflow cannot use this pool.

  The older pool `github` (Terraform, `autopilot/infra/iam.tf`, account `hotato-github-deployer`)
  is held to the same rules: repository id, `refs/heads/main`, push, manual or scheduled runs, and
  only the workflow files listed in `github_deployer_workflows`. No workflow uses it today, so that
  list is empty and the provider admits no token.
- **Service account `hotato-gha-deploy`**, which builds images and rolls them out:
  - Cloud Build editor; its builds run only as `hotato-build`
  - Cloud Run developer
  - act-as on `hotato-build` and on each Cloud Run runtime account it deploys
  - read access to the image repository
  - upload access to the build source bucket
  - read access to the state bucket, and write access to its `deploy/` prefix only
  - the read-only roles the `--check` scripts need
- **Service account `hotato-gha-terraform`**, which runs plan and apply. It holds admin roles for the
  resource types Terraform manages, plus a custom Secret Manager role that manages secrets and their
  IAM without the role to read a secret's value. Terraform manages project IAM, so this account
  could grant itself any role: it is equivalent to owner. Two controls hold it: the token
  conditions above, and review of changes to `main`.

  The domain mapping for `app.hotato.dev` (`hosted.tf`) can be created or changed only by an
  identity that is a verified owner of the domain. To let the pipeline change it, add this account
  as an owner in Search Console. Until then, apply that one change with `bootstrap.sh`.
- **The GitHub environment `production`**, which allows deployments from `main` only. Its protection
  rules are kept. Add required reviewers there to approve each deploy by hand.
- **Repository variables:** `GCP_PROJECT_ID`, `GCP_REGION`, `GCP_WORKLOAD_IDENTITY_PROVIDER`,
  `GCP_DEPLOY_SA`, `GCP_TERRAFORM_SA` and `GCP_TFSTATE_BUCKET`. These are resource names, not
  secrets. Until they are set, the workflow skips.

**One applier.** With `self_maintain = true` in `hotato.tfvars`, the Cloud Build trigger
`hotato-infra-apply` (`autopilot/infra/maintenance.tf`) applies infra on the same pushes. The
pipeline then plans only and leaves the apply to that trigger, so the two never compete for the
state lock. Keep `self_maintain = false` to let the pipeline apply.

Terraform reads its variables from `gs://hotato-autopilot-tfstate/config/hotato.tfvars`, the copy
`bootstrap.sh` uploads. After editing `hotato.tfvars`, run `bootstrap.sh` once so the pipeline uses
the new values.

When Terraform adds a new Cloud Run job or service, run the setup script again. The deploy account
needs act-as on the new runtime account; `--check` shows it RED until it has it.

**Undo:** `install-deploy-pipeline.sh --undo` turns the pipeline off without deleting anything:

- it saves and then deletes the repository variables, so the workflow skips
- it disables the provider and both service accounts
- it removes every grant the script made

Running the setup script again turns everything back on. `--undo` prints the commands that delete
the remaining resources for good, without running them.

## The scripts this replaces

The pipeline runs the same builds the operator scripts run, with the same configs and image tags.
The scripts below still work for one-off use:

- `autopilot/build/deploy-billing.sh --go`
- `autopilot/build/deploy-hosted.sh --go`
- `gcloud builds submit --config autopilot/build/cloudbuild.yaml --substitutions _DEPLOY=true,...`,
  the image step of `atlas-fresh-go.sh`

The pipeline does not take over the go-live steps that need a person: Stripe, DNS and domain
verification, secrets, the kill flag, schedules, and promotion out of shadow. Those stay with
`hosted-golive.sh`, `bench-go-live.sh` and `bootstrap.sh`.

## After a deploy: the nightly truth check

`.github/workflows/truth-check.yml` checks every night, read-only, that the last `deploy` run on
`main` succeeded and that the live site, the release on PyPI and (once it resolves)
`app.hotato.dev/healthz` agree with what hotato.dev says. See [TRUTH-CHECK.md](TRUTH-CHECK.md).
