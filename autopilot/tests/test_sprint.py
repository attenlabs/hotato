"""Proof sprint path after payment: uploads, readiness, fulfilment, review and release."""
import io
import json
import os
import shutil
import sys
import time
import zipfile

import pytest

import common
import sprint_fulfil
from billing import blobs as blobs_mod
from billing import cli, fulfil, sprint, stripe_sig, webhook

SID = "cs_test_a1B2c3D4e5F6g7H8"
REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EXAMPLES = os.path.join(REPO, "examples", "audio")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "0")
    store = common.Store(local_dir=str(tmp_path / "state"))
    blobs = blobs_mod.LocalBlobs(str(tmp_path / "sprints"))
    os.makedirs(blobs.root)
    store.put_json(sprint.order_key(SID), {"session_id": SID, "offer": "sprint",
                                           "status": "awaiting_upload", "email": "b@example.com",
                                           "created": "2026-11-27T00:00:00+00:00"})
    return store, blobs


def put_file(blobs, name="call1.wav", data=b"RIFF....", age_s=0):
    p = os.path.join(blobs.root, sprint.uploads_prefix(SID) + name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    open(p, "wb").write(data)
    if age_s:
        t = time.time() - age_s
        os.utime(p, (t, t))


# ---- uploads ----------------------------------------------------------------------

def test_upload_url_signed_with_type_and_size_cap(env):
    store, blobs = env
    out = sprint.request_upload(store, blobs, SID, "../My Call (1).WAV", 1234)
    assert out["name"] == "My-Call-1.wav"
    assert out["url"] == f"local://orders/{SID}/uploads/My-Call-1.wav"
    assert out["headers"]["x-goog-resumable"] == "start"
    assert out["headers"]["content-type"] == "audio/wav"
    assert out["headers"]["x-goog-content-length-range"] == f"0,{blobs_mod.MAX_FILE_BYTES}"
    assert sprint.request_upload(store, blobs, SID, "b.mp3", 9)["headers"]["content-type"] == "audio/mpeg"


@pytest.mark.parametrize("name,size", [("notes.txt", 10), ("a.wav", 0),
                                       ("a.wav", blobs_mod.MAX_FILE_BYTES + 1), ("a.wav", "x")])
def test_upload_refused(env, name, size):
    store, blobs = env
    with pytest.raises(sprint.Refused):
        sprint.request_upload(store, blobs, SID, name, size)


def test_upload_unknown_or_closed_order(env):
    store, blobs = env
    with pytest.raises(sprint.NotFound):
        sprint.request_upload(store, blobs, "cs_test_nopenopenope1", "a.wav", 5)
    with pytest.raises(sprint.NotFound):
        sprint.request_upload(store, blobs, "../../etc", "a.wav", 5)
    put_file(blobs)
    sprint.mark_done(store, blobs, SID)
    with pytest.raises(sprint.Refused):
        sprint.request_upload(store, blobs, SID, "a.wav", 5)


def test_done_needs_a_file_and_an_https_repo(env):
    store, blobs = env
    with pytest.raises(sprint.Refused):
        sprint.mark_done(store, blobs, SID)
    put_file(blobs)
    with pytest.raises(sprint.Refused):
        sprint.mark_done(store, blobs, SID, repo="javascript:alert(1)")
    o = sprint.mark_done(store, blobs, SID, repo="https://github.com/acme/agent", stack="vapi")
    assert o["status"] == "uploaded" and o["stack"] == "vapi"
    with pytest.raises(sprint.Refused):
        sprint.mark_done(store, blobs, SID)


def test_ready_done_idle_and_stale(env):
    store, blobs = env
    assert sprint.ready(store, blobs, 3600) == []
    put_file(blobs)
    assert sprint.ready(store, blobs, 3600) == []          # still uploading
    put_file(blobs, age_s=7200)
    assert sprint.ready(store, blobs, 3600) == [(SID, "idle")]
    sprint.mark_done(store, blobs, SID)
    assert sprint.ready(store, blobs, 3600) == [(SID, "done")]
    sprint.transition(store, SID, ("uploaded",), status="scoring",
                      scoring_started="2020-01-01T00:00:00+00:00")
    assert sprint.ready(store, blobs, 3600) == [(SID, "stale")]


# ---- fulfilment job ---------------------------------------------------------------

def fake_build(blobs, order, wd):
    for f in ("report.html", "ranked.json", "bundle.zip", "summary.json"):
        p = os.path.join(wd, f)
        open(p, "w").write("x")
        blobs.upload(p, sprint.review_prefix(order["session_id"]) + f)
    return {"calls_scanned": 2, "moments": 5, "contracts": [{"id": "sprint-01"}]}


def run_job(store, blobs, capsys, build=fake_build, mode="live"):
    common._RUN["mode"] = mode
    try:
        res = sprint_fulfil.run(store, {}, blobs=blobs, build=build)
    finally:
        common._RUN["mode"] = None
    return res, [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]


def test_job_scores_ready_order_and_alerts(env, capsys):
    store, blobs = env
    put_file(blobs)
    sprint.mark_done(store, blobs, SID)
    res, logs = run_job(store, blobs, capsys)
    assert res["orders"] == [{"order": SID, "reason": "done", "status": "review"}]
    o = store.get_json(sprint.order_key(SID))
    assert o["status"] == "review" and o["summary"]["moments"] == 5
    alert = [x for x in logs if x.get("hotato_alert") == "sprint_ready_for_review"][0]
    assert f"sprint {SID} ready for review" in alert["detail"]
    assert "hotato-billing sprint release" in alert["detail"]


def test_job_dry_run_and_kill_switch_write_nothing(env, capsys, monkeypatch):
    store, blobs = env
    put_file(blobs)
    sprint.mark_done(store, blobs, SID)
    monkeypatch.setenv("DRY_RUN", "1")
    res, _ = run_job(store, blobs, capsys, mode="shadow")
    assert res == {"dry_run": True, "would_score": [(SID, "done")]}
    assert store.get_json(sprint.order_key(SID))["status"] == "uploaded"
    store.put_bytes("flags/billing-kill", b"stop")
    monkeypatch.setenv("DRY_RUN", "0")
    res, _ = run_job(store, blobs, capsys)
    assert res == {"skipped": "billing kill switch"}


def test_job_failure_needs_attention(env, capsys):
    store, blobs = env
    put_file(blobs)
    sprint.mark_done(store, blobs, SID)

    def boom(blobs, order, wd):
        raise RuntimeError("analyze crashed")
    res, logs = run_job(store, blobs, capsys, build=boom)
    assert res["orders"][0]["status"] == "needs_attention"
    assert store.get_json(sprint.order_key(SID))["attention"].startswith("RuntimeError")
    assert any(x.get("hotato_alert") == "sprint_fulfil_failed" for x in logs)


# ---- review and release -----------------------------------------------------------

def to_review(store, blobs, capsys):
    put_file(blobs)
    sprint.mark_done(store, blobs, SID)
    run_job(store, blobs, capsys)


def cli_run(store, blobs, *argv):
    out = io.StringIO()
    code = cli.main(list(argv), store=store, blobs=blobs, out=out)
    return code, out.getvalue()


def test_release_one_command_private_url(env, capsys):
    store, blobs = env
    code, text = cli_run(store, blobs, "sprint", "release", SID, "--reviewer", "David")
    assert code == 2 and "refused" in text          # not reviewed yet
    to_review(store, blobs, capsys)
    code, text = cli_run(store, blobs, "sprint", "list", "--status", "review")
    assert SID in text
    assert cli_run(store, blobs, "sprint", "release", SID, "--reviewer", "D", "--dry-run")[0] == 0
    assert store.get_json(sprint.order_key(SID))["status"] == "review"
    code, text = cli_run(store, blobs, "sprint", "release", SID, "--reviewer", "David")
    assert code == 0, text
    o = store.get_json(sprint.order_key(SID))
    assert o["status"] == "released" and o["reviewer"] == "David"
    v = sprint.view(store, blobs, SID, "https://billing.example")
    tok = o["release_token"]
    assert v["report_url"] == f"https://billing.example/r/{tok}/report.html"
    assert len(tok) >= 40 and sprint.resolve_release(store, tok) == SID
    assert sprint.resolve_release(store, "x" * 43) is None
    # releasing twice is refused, never a second token
    assert cli_run(store, blobs, "sprint", "release", SID, "--reviewer", "David")[0] == 2


def test_release_refused_under_kill_switch_and_reject(env, capsys):
    store, blobs = env
    to_review(store, blobs, capsys)
    store.put_bytes("flags/billing-kill", b"stop")
    assert cli_run(store, blobs, "sprint", "release", SID, "--reviewer", "D")[0] == 3
    os.remove(os.path.join(store.local, "flags/billing-kill"))
    assert cli_run(store, blobs, "sprint", "reject", SID, "--reason", "mono files")[0] == 0
    assert store.get_json(sprint.order_key(SID))["status"] == "needs_attention"


# ---- HTTP front end ---------------------------------------------------------------

def test_service_buyer_flow(env, capsys):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from billing import service
    store, blobs = env
    c = TestClient(service.create_app(store=store, blobs=blobs, secrets="whsec_x"),
                   base_url="https://billing.example")
    r = c.get(f"/orders/{SID}", headers={"Origin": "https://hotato.dev"})
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "https://hotato.dev"
    assert r.json()["status"] == "awaiting_upload" and r.json()["files"] == []
    r = c.get(f"/orders/{SID}", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers
    r = c.post(f"/orders/{SID}/uploads", json={"name": "a.wav", "size": 10})
    assert r.status_code == 200 and r.json()["headers"]["x-goog-resumable"] == "start"
    assert c.post(f"/orders/{SID}/uploads", json={"name": "a.exe", "size": 10}).status_code == 409
    assert c.post(f"/orders/{SID}/done", json={}).status_code == 409  # nothing uploaded
    put_file(blobs, "a.wav")
    assert c.post(f"/orders/{SID}/done", json={"repo": "https://github.com/a/b"}).json()["status"] == "uploaded"
    run_job(store, blobs, capsys)
    sprint.release(store, blobs, SID, "David")
    v = c.get(f"/orders/{SID}").json()
    assert v["status"] == "released" and v["bundle_url"].startswith("https://billing.example/r/")
    r = c.get(v["report_url"].replace("https://billing.example", ""), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"local://orders/{SID}/review/report.html"
    assert c.get("/r/" + "y" * 43 + "/report.html").status_code == 404
    assert c.get(v["report_url"].replace("report.html", "ranked.json")
                 .replace("https://billing.example", "")).status_code == 404
    store.put_bytes("flags/billing-kill", b"stop")
    assert c.post(f"/orders/{SID}/uploads", json={"name": "b.wav", "size": 1}).status_code == 503


def test_webhook_sprint_order_has_upload_location(env):
    store, _ = env
    sid = "cs_test_ZZZZZZZZZZZZ01"
    ev = {"id": "evt_z", "type": "checkout.session.completed", "created": 1, "data": {"object": {
        "id": sid, "mode": "payment", "payment_status": "paid", "customer_details": {}}}}
    body = json.dumps(ev).encode()
    assert webhook.Handler(store).handle_request(body, stripe_sig.sign(body, "w"), "w")[0] == 200
    assert store.get_json(sprint.order_key(sid))["upload_prefix"] == f"orders/{sid}/uploads/"


# ---- the real scoring path, on the repository's example recordings ---------------

def test_build_scores_examples_end_to_end(env, monkeypatch, tmp_path):
    store, blobs = env
    srcs = [f for f in sorted(os.listdir(EXAMPLES)) if f.endswith(".example.wav")][:2]
    if not srcs:
        pytest.skip("example recordings not rendered")
    for f in srcs:
        put_file(blobs, f, open(os.path.join(EXAMPLES, f), "rb").read())
    monkeypatch.setenv("PYTHONPATH", os.path.join(REPO, "src"))
    order = {"session_id": SID, "stack": "generic", "repo": "https://github.com/acme/agent"}
    summary = fulfil.build(blobs, order, str(tmp_path / "wd"))
    assert summary["calls_scanned"] == 2 and summary["moments"] >= 1
    assert summary["contracts"] and not summary["contracts_failed"], summary
    for f in ("report.html", "ranked.json", "bundle.zip", "summary.json"):
        assert blobs.exists(sprint.review_prefix(SID) + f)
    z = zipfile.ZipFile(os.path.join(blobs.root, sprint.review_prefix(SID), "bundle.zip"))
    names = z.namelist()
    assert ".github/workflows/hotato-contracts.yml" in names
    assert "tests/test_hotato_contracts.py" in names and "HOTATO-SPRINT.md" in names
    assert any(n.startswith("contracts/sprint-01") for n in names)
    assert "https://github.com/acme/agent" in z.read("HOTATO-SPRINT.md").decode()


def test_propose_only_talk_over_kinds_deduplicated():
    ranked = {"candidates": [
        {"source": "a.wav", "t_sec": 1.0, "kind": "long_response_gap"},
        {"source": "a.wav", "t_sec": 2.0, "kind": "overlap_while_agent_talking"},
        {"source": "a.wav", "t_sec": 2.04, "kind": "agent_start_during_caller"},
        {"source": "b.wav", "t_sec": 3.0, "kind": "agent_start_during_caller"}]}
    p = fulfil.propose(ranked)
    assert [(x["source"], x["t_sec"]) for x in p] == [("a.wav", 2.0), ("b.wav", 3.0)]
    assert all(x["expect"] == "yield" for x in p)


def test_local_blobs_refuse_escape(tmp_path):
    b = blobs_mod.LocalBlobs(str(tmp_path))
    with pytest.raises(ValueError):
        b.exists("../outside")
    assert shutil.which  # keep import used
    assert sys.executable


def test_job_claims_only_from_the_state_it_saw(env, capsys, monkeypatch):
    """Two overlapping runs: the second saw the order as ready, but the first already moved it."""
    store, blobs = env
    put_file(blobs)
    sprint.mark_done(store, blobs, SID)
    monkeypatch.setattr(sprint, "ready", lambda *a, **k: [(SID, "done")])
    sprint.transition(store, SID, ("uploaded",), status="scoring",
                      scoring_started="2026-11-27T00:00:00+00:00")
    res, _ = run_job(store, blobs, capsys)
    assert res == {"orders": []}
    assert store.get_json(sprint.order_key(SID))["status"] == "scoring"


def test_service_reads_webhook_secret_from_secret_manager(env, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from billing import service
    store, blobs = env
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    asked = []
    monkeypatch.setattr(common, "_secret_manager",
                        lambda name: asked.append(name) or "whsec_from_sm")
    c = TestClient(service.create_app(store=store, blobs=blobs))
    body = json.dumps({"id": "evt_sm", "type": "ping", "data": {"object": {}}}).encode()
    ok = c.post("/stripe/webhook", content=body,
                headers={"Stripe-Signature": stripe_sig.sign(body, "whsec_from_sm")})
    bad = c.post("/stripe/webhook", content=body,
                 headers={"Stripe-Signature": stripe_sig.sign(body, "whsec_other")})
    assert ok.status_code == 200 and bad.status_code == 400
    assert asked.count("stripe-webhook-secret") == 1  # cached between requests
