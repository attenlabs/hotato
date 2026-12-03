"""GitHub -> Google Cloud federation stays narrow. Both providers (the Terraform pool `github` in
infra/iam.tf and the deploy pipeline's pool made by operator/install-deploy-pipeline.sh) must accept
a token only from this repository by numeric id, from refs/heads/main, from named workflow files,
and never from pull_request_target (which runs with ref = main for a pull request). Offline."""
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
AUTOPILOT = os.path.dirname(HERE)
REPO = os.path.dirname(AUTOPILOT)


def read(*parts):
    return open(os.path.join(*parts), encoding="utf-8").read()


IAM = read(AUTOPILOT, "infra", "iam.tf")
VARIABLES = read(AUTOPILOT, "infra", "variables.tf")
INSTALL = read(AUTOPILOT, "operator", "install-deploy-pipeline.sh")


def tf_condition():
    m = re.search(r"github_oidc_condition = join\(\" && \", \[(.*?)\n  \]\)", IAM, re.S)
    assert m, "iam.tf: local.github_oidc_condition not found"
    return m.group(1)


def provider_block():
    m = re.search(r'resource "google_iam_workload_identity_pool_provider" "github" \{(.*?)\n\}', IAM, re.S)
    assert m
    return m.group(1)


def test_terraform_provider_uses_the_narrow_condition():
    assert "attribute_condition = local.github_oidc_condition" in provider_block()


def test_terraform_condition_pins_repository_id_ref_event_and_workflows():
    c = tf_condition()
    assert 'assertion.repository_id == \\"${var.github_repo_id}\\"' in c
    assert 'assertion.ref == \\"refs/heads/main\\"' in c
    assert "assertion.job_workflow_ref in ${jsonencode(local.github_deployer_workflow_refs)}" in c
    events = re.search(r"assertion.event_name in \[(.*?)\]", c).group(1)
    assert "pull_request" not in events
    assert "repository ==" not in c.replace("repository_id ==", "")  # the name alone is never the key


def test_terraform_binding_is_by_repository_id():
    m = re.search(r'resource "google_service_account_iam_member" "github_deployer" \{(.*?)\n\}', IAM, re.S)
    assert "/attribute.repository_id/${var.github_repo_id}" in m.group(1)
    assert '"attribute.repository_id" = "assertion.repository_id"' in provider_block()


def test_deployer_workflows_are_main_only_and_exist():
    assert '"${var.github_repo}/${w}@refs/heads/main"' in IAM
    default = re.search(r'variable "github_deployer_workflows" \{.*?default\s*=\s*\[(.*?)\]', VARIABLES, re.S).group(1)
    for w in re.findall(r'"([^"]+)"', default):
        assert os.path.isfile(os.path.join(REPO, w)), w
    assert re.search(r'variable "github_repo_id" \{.*?default\s*=\s*"\d+"', VARIABLES, re.S)


def test_install_script_condition_pins_repository_id_ref_event_workflow_environment():
    line = next(x for x in INSTALL.splitlines() if x.startswith("CONDITION="))
    assert 'assertion.repository_id == \\"$REPO_ID\\"' in line
    assert 'assertion.ref == \\"refs/heads/main\\"' in line
    assert 'assertion.job_workflow_ref == \\"$REPO/$WORKFLOW@refs/heads/main\\"' in line
    assert 'assertion.environment == \\"$ENV_NAME\\"' in line
    events = re.search(r"assertion.event_name in \[(.*?)\]", line).group(1)
    assert "pull_request" not in events
    assert "attribute.repository_id/$REPO_ID" in INSTALL  # the binding is by id too


def test_only_deploy_yml_authenticates_to_google_cloud():
    # a new workflow that needs Google credentials must be added to a provider's condition on
    # purpose (and to this test); it never gets them by being in the repository
    wf = os.path.join(REPO, ".github", "workflows")
    users = sorted(f for f in os.listdir(wf) if "google-github-actions/auth" in read(wf, f))
    assert users == ["deploy.yml"]
