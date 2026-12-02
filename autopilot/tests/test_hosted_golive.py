"""infra/hosted-golive.sh, offline: gcloud and curl on PATH record their calls and fail (the
billing service lookup answers when a test says so); bootstrap.sh is a stub that records it ran.
Plan and --check change nothing; --go writes tfvars with a backup and applies; --undo closes
sign-up; a Payment Link that does not match STRIPE_MODE is refused."""
import os
import shutil
import stat
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "infra", "hosted-golive.sh")
MUTATING = ("versions add", "deploy", "services update", "add-iam", "remove-iam",
            "domains verify", "builds submit")


@pytest.fixture
def box(tmp_path):
    if shutil.which("bash") is None:
        pytest.skip("needs bash")
    bindir, log = tmp_path / "bin", tmp_path / "calls.log"
    bindir.mkdir()
    gcloud = ('#!/bin/sh\necho "gcloud $*" >> "%s"\n'
              'case "$*" in *"services describe hotato-billing"*) '
              '[ -f "%s" ] && { echo https://billing.run.app; exit 0; } ;; esac\nexit 97\n'
              % (log, tmp_path / "billing-up"))
    (bindir / "gcloud").write_text(gcloud)
    (bindir / "curl").write_text('#!/bin/sh\necho "curl $*" >> "%s"\nexit 97\n' % log)
    boot = tmp_path / "bootstrap.sh"
    boot.write_text('#!/bin/sh\necho "bootstrap HOTATO_CHECKOUT=$HOTATO_CHECKOUT" >> "%s"\n' % log)
    for p in (bindir / "gcloud", bindir / "curl", boot):
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
    tfvars = tmp_path / "hotato.tfvars"
    tfvars.write_text('project_id  = "proj-x"\nhosted_enabled = false\n')
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
           "PROJECT_ID": "proj-x", "TFVARS": str(tfvars), "BOOTSTRAP": str(boot),
           "DOMAIN": "app.example.invalid"}
    for k in ("PLAN_PRICE_IDS", "OVERAGE_PRICE_IDS", "CHECKOUT_PRO", "CHECKOUT_TEAM",
              "PORTAL_URL", "SMTP_HOST", "SMTP_FROM", "SMTP_USER", "STRIPE_MODE", "GOLIVE_ENV"):
        env.pop(k, None)
    return tmp_path, env, log, tfvars


def run(env, *args):
    return subprocess.run(["bash", SCRIPT, *args], env=env, capture_output=True, text=True,
                          timeout=60)


def calls(log):
    return log.read_text() if log.exists() else ""


def backups(tmp):
    return [p for p in os.listdir(tmp) if p.startswith("hotato.tfvars.bak.")]


STRIPE = {"PLAN_PRICE_IDS": "pro=price_p;team=price_t", "OVERAGE_PRICE_IDS": "price_a,price_b",
          "CHECKOUT_PRO": "https://buy.stripe.com/test_pro",
          "CHECKOUT_TEAM": "https://buy.stripe.com/test_team",
          "PORTAL_URL": "https://billing.stripe.com/p/login/test_x",
          "SMTP_HOST": "smtp.example.test", "SMTP_FROM": "hotato <no-reply@example.test>"}


def test_script_parses():
    if shutil.which("bash") is None:
        pytest.skip("needs bash")
    assert subprocess.run(["bash", "-n", SCRIPT]).returncode == 0


def test_plan_and_check_change_nothing(box):
    tmp, env, log, tfvars = box
    before = tfvars.read_text()
    r = run(env)
    assert r.returncode == 0, r.stderr
    assert "step(s) open" in r.stdout and "[you]" in r.stdout
    assert run(env, "--check").returncode == 1
    assert tfvars.read_text() == before and backups(tmp) == []
    assert "bootstrap" not in calls(log)
    assert not [c for c in MUTATING if c in calls(log)]


def test_go_stops_at_the_first_person_step(box):
    tmp, env, log, tfvars = box
    before = tfvars.read_text()
    r = run(env, "--go")
    assert r.returncode == 3 and "billing service not deployed" in r.stdout
    assert tfvars.read_text() == before and "bootstrap" not in calls(log)
    (tmp / "billing-up").write_text("")
    r = run(env, "--go")  # now the Stripe values are what is missing
    assert r.returncode == 3 and "Stripe dashboard" in r.stdout
    assert tfvars.read_text() == before


def test_go_writes_tfvars_with_a_backup_and_applies(box):
    tmp, env, log, tfvars = box
    (tmp / "billing-up").write_text("")
    r = run({**env, **STRIPE}, "--go")
    # the secret step's gcloud fails here, which stops the script after the first apply
    assert r.returncode != 0
    tf = tfvars.read_text()
    assert "hosted_enabled = true" in tf and "hosted_allow_signup = false" in tf
    assert 'hosted_checkout_pro = "https://buy.stripe.com/test_pro"' in tf
    assert 'plan_price_ids = "pro=price_p;team=price_t"' in tf
    assert 'hosted_smtp_host = "smtp.example.test"' in tf
    assert tf.count("hosted_enabled") == 1  # replaced in place, not appended twice
    assert len(backups(tmp)) == 1
    assert "bootstrap HOTATO_CHECKOUT=" in calls(log)
    assert "hosted_allow_signup = true" not in tf  # sign-up opens only once the domain serves


def test_payment_link_must_match_the_stripe_mode(box):
    tmp, env, log, tfvars = box
    live = {**STRIPE, "CHECKOUT_PRO": "https://buy.stripe.com/live_pro"}
    r = run({**env, **live})
    assert r.returncode == 2 and "STRIPE_MODE=test" in r.stderr
    r = run({**env, **STRIPE, "STRIPE_MODE": "live"})
    assert r.returncode == 2


def test_undo_closes_signup_and_deletes_nothing(box):
    tmp, env, log, tfvars = box
    tfvars.write_text(tfvars.read_text() + "hosted_allow_signup = true\n")
    r = run(env, "--undo")
    assert r.returncode == 0, r.stderr
    assert "hosted_allow_signup = false" in tfvars.read_text()
    assert len(backups(tmp)) == 1 and "bootstrap" in calls(log)
    assert not [c for c in MUTATING if c in calls(log)]
    assert "remove-iam-policy-binding" in r.stdout  # printed for the owner, not run


def test_settings_file_takes_key_value_lines_only(box):
    tmp, env, log, tfvars = box
    good = tmp / "golive.env"
    good.write_text("# settings\nSMTP_HOST=smtp.example.test\n")
    assert run({**env, "GOLIVE_ENV": str(good)}).returncode == 0
    bad = tmp / "bad.env"
    bad.write_text("rm -rf /tmp/x\n")
    r = run({**env, "GOLIVE_ENV": str(bad)})
    assert r.returncode == 2 and "not KEY=value" in r.stderr
