"""``hotato rubric run`` / ``hotato rubric calibrate`` -- CLI surface.

Deterministic + network-free: the CLI's judge is monkeypatched to an injected
FAKE judge (canned responses), except where a path is refused BEFORE any network
touch (egress opt-in). The live model path is proven in test_rubric.py's
``test_ollama_judge_live``.
"""
import json

import pytest

from hotato import cli
from tests.test_rubric import FakeJudge, _fail, _pass


def _run(argv):
    return cli.main(argv)


@pytest.fixture(autouse=True)
def _home(monkeypatch, tmp_path):
    # keep the default cache under a per-test tmp dir, never ~/.hotato
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))


def _write(tmp_path, name, obj):
    p = tmp_path / name
    p.write_text(json.dumps(obj), encoding="utf-8")
    return str(p)


def _rubrics_file(tmp_path):
    return _write(tmp_path, "rubrics.json", {"version": 1, "rubrics": [
        {"id": "polite", "kind": "judge_rubric", "dimension": "conversation",
         "criterion": "was the agent polite?", "evidence": ["transcript"],
         "evaluation": {"repetitions": 1, "confidence_required": 0.5}}]})


def _transcript(tmp_path):
    return _write(tmp_path, "t.json",
                  [{"role": "agent", "text": "thank you so much"}])


def _inject(monkeypatch, responses):
    judge = FakeJudge(responses)
    monkeypatch.setattr(cli, "_build_judge", lambda args: judge)
    return judge


def test_rubric_run_advisory_pass(tmp_path, capsys, monkeypatch):
    _inject(monkeypatch, [_pass("polite tone")])
    code = _run(["rubric", "run", "--rubrics", _rubrics_file(tmp_path),
                 "--transcript", _transcript(tmp_path), "--format", "json"])
    env = json.loads(capsys.readouterr().out)
    assert code == 0                       # advisory: never gates
    assert env["schema"] == "rubric.v1"
    assert env["advisory"] is True
    r = env["results"][0]
    assert r["status"] == "PASS" and r["deterministic"] is False
    assert r["judge"]["model"] == "fake-judge-1b"
    assert "overall_score" not in json.dumps(env)


def test_rubric_run_advisory_fail_does_not_gate(tmp_path, capsys, monkeypatch):
    _inject(monkeypatch, [_fail()])
    code = _run(["rubric", "run", "--rubrics", _rubrics_file(tmp_path),
                 "--transcript", _transcript(tmp_path), "--format", "json"])
    assert code == 0                       # a FAIL is advisory by default
    assert json.loads(capsys.readouterr().out)["results"][0]["status"] == "FAIL"


def test_rubric_run_gate_flips_exit_on_fail(tmp_path, capsys, monkeypatch):
    _inject(monkeypatch, [_fail()])
    code = _run(["rubric", "run", "--rubrics", _rubrics_file(tmp_path),
                 "--transcript", _transcript(tmp_path), "--gate", "--format", "json"])
    env = json.loads(capsys.readouterr().out)
    assert code == 1 and env["gated"] is True


def test_rubric_run_missing_transcript_is_inconclusive(tmp_path, capsys, monkeypatch):
    judge = _inject(monkeypatch, [_pass()])
    code = _run(["rubric", "run", "--rubrics", _rubrics_file(tmp_path),
                 "--format", "json"])   # no --transcript
    env = json.loads(capsys.readouterr().out)
    assert code == 0
    assert env["results"][0]["status"] == "INCONCLUSIVE"
    assert judge.calls == 0             # no model call on missing evidence


def test_rubric_run_cache_replay_is_cached(tmp_path, capsys, monkeypatch):
    rf, tf = _rubrics_file(tmp_path), _transcript(tmp_path)
    _inject(monkeypatch, [_pass("first")])
    _run(["rubric", "run", "--rubrics", rf, "--transcript", tf, "--format", "json"])
    capsys.readouterr()
    # a fresh (different) fake would answer FAIL, but the cache hit must win
    _inject(monkeypatch, [_fail("second")])
    _run(["rubric", "run", "--rubrics", rf, "--transcript", tf, "--format", "json"])
    env = json.loads(capsys.readouterr().out)
    r = env["results"][0]
    assert r["judge"]["cached"] is True and r["status"] == "PASS"


def test_rubric_run_no_cache_surfaces_drift(tmp_path, capsys, monkeypatch):
    rf, tf = _rubrics_file(tmp_path), _transcript(tmp_path)
    _inject(monkeypatch, [_pass()])
    _run(["rubric", "run", "--rubrics", rf, "--transcript", tf, "--format", "json"])
    capsys.readouterr()
    _inject(monkeypatch, [_fail("changed")])
    _run(["rubric", "run", "--rubrics", rf, "--transcript", tf, "--no-cache",
          "--format", "json"])
    r = json.loads(capsys.readouterr().out)["results"][0]
    assert r["judge"]["drift"]["cached_status"] == "PASS"
    assert r["judge"]["drift"]["fresh_status"] == "FAIL"


def test_rubric_run_hosted_egress_refused(tmp_path):
    # NO monkeypatch: this is refused BEFORE any network touch (exit 2).
    code = _run(["rubric", "run", "--rubrics", _rubrics_file(tmp_path),
                 "--transcript", _transcript(tmp_path),
                 "--judge-provider", "hosted",
                 "--judge-endpoint", "https://api.example.com/v1"])
    assert code == 2


def test_rubric_run_malformed_rubrics_is_usage_error(tmp_path):
    bad = _write(tmp_path, "bad.json", {"version": 1, "rubrics": [
        {"id": "x", "kind": "judge_rubric"}]})  # no criterion
    code = _run(["rubric", "run", "--rubrics", bad,
                 "--transcript", _transcript(tmp_path)])
    assert code == 2


def test_rubric_calibrate_writes_reproducible_artifact(tmp_path, monkeypatch):
    labeled = tmp_path / "labeled"
    labeled.mkdir()
    (labeled / "a.json").write_text(json.dumps({
        "rubric": {"id": "polite", "kind": "judge_rubric",
                   "criterion": "was the agent polite?", "evidence": ["transcript"],
                   "evaluation": {"repetitions": 1, "confidence_required": 0.5}},
        "transcript": [{"role": "agent", "text": "thank you"}],
        "label": "pass", "split": "held_out"}), encoding="utf-8")
    monkeypatch.setattr(cli, "_build_judge", lambda args: FakeJudge([_pass()]))
    out = str(tmp_path / "agreement.json")
    code = _run(["rubric", "calibrate", "--labeled", str(labeled), "--out", out])
    assert code == 0
    art = json.loads(open(out).read())
    assert art["schema"] == "hotato.rubric-calibration.v1"
    assert art["agreement"] == 1.0
    assert "overall_score" not in json.dumps(art)


def test_rubric_command_requires_subcommand():
    # a required subparser: argparse exits 2 (usage) when none is given, exactly
    # like `hotato scenario` / `hotato contract` with no subcommand.
    with pytest.raises(SystemExit) as exc:
        _run(["rubric"])
    assert exc.value.code == 2


# =========================================================================
# calibrate --review-labels: per-rubric agreement on review-queue labels
# =========================================================================

def _review_labels(tmp_path, spec):
    """Write review-queue label files: ``spec`` is a list of
    (rubric_id, human_label, count). The automated verdict of a console flag
    is 'fail', so a 'fail' label agrees and a 'pass' label disagrees."""
    from hotato import review_labels as RL

    d = tmp_path / "review-labels"
    i = 0
    for rubric_id, human, count in spec:
        for _ in range(count):
            i += 1
            rec = RL.make_label(
                workspace="default", subject=f"call-{i}", rubric_id=rubric_id,
                label=human, reviewer="Ana", automated_verdict="fail",
                automated_source="console-scorer:candidate-moments",
                candidate_count=1, evidence_sha256="e" * 64,
                scorer_version="t", config_sha256="sha256:x",
                now=1_700_000_000 + i)
            RL.write_label(str(d), rec)
    return str(d)


def _calibrate_json(capsys, labels_dir):
    code = _run(["rubric", "calibrate", "--review-labels", labels_dir,
                 "--format", "json"])
    assert code == 0
    return json.loads(capsys.readouterr().out)


def test_review_labels_report_per_rubric_agreement_with_wilson(tmp_path, capsys):
    from hotato.simulate import _wilson_ci

    d = _review_labels(tmp_path, [("overlap", "fail", 9), ("overlap", "pass", 3),
                                  ("gap", "fail", 4)])
    report = _calibrate_json(capsys, d)
    assert report["schema"] == "hotato.review-agreement.v1"
    by_id = {r["rubric_id"]: r for r in report["rubrics"]}
    overlap = by_id["overlap"]
    assert overlap["status"] == "MEASURED"
    assert (overlap["n"], overlap["agree"], overlap["disagree"]) == (12, 9, 3)
    assert overlap["agreement"] == 0.75
    assert overlap["wilson_95"] == _wilson_ci(9, 12)
    assert overlap["wilson_95"]["method"] == "wilson"
    assert overlap["wilson_95"]["low"] < 0.75 < overlap["wilson_95"]["high"]
    assert overlap["human_labels"] == {"pass": 3, "fail": 9}
    # never one pooled accuracy number across rubrics
    for key in ("agreement", "accuracy", "overall_score", "selective_accuracy"):
        assert key not in report
    assert "accuracy" not in json.dumps(report)


def test_review_labels_under_ten_read_inconclusive(tmp_path, capsys):
    d = _review_labels(tmp_path, [("gap", "fail", 9), ("overlap", "fail", 10)])
    report = _calibrate_json(capsys, d)
    by_id = {r["rubric_id"]: r for r in report["rubrics"]}
    gap = by_id["gap"]
    assert gap["status"] == "INCONCLUSIVE"
    assert gap["n"] == 9 and gap["agree"] == 9
    assert gap["agreement"] is None
    assert gap["wilson_95"] is None
    # the floor is n >= 10: exactly ten labels is measured
    assert by_id["overlap"]["status"] == "MEASURED"
    assert by_id["overlap"]["agreement"] == 1.0

    code = _run(["rubric", "calibrate", "--review-labels", d])
    assert code == 0
    out = capsys.readouterr().out
    gap_line = next(line for line in out.splitlines() if "gap:" in line)
    assert "n=9" in gap_line and "INCONCLUSIVE" in gap_line
    assert "agreement=" not in gap_line and "Wilson" not in gap_line
    overlap_line = next(line for line in out.splitlines() if "overlap:" in line)
    assert "n=10" in overlap_line and "Wilson 95%" in overlap_line
    assert "%" not in out.replace("Wilson 95%", "")


def test_review_labels_relabel_by_same_reviewer_counts_once(tmp_path, capsys):
    from hotato import review_labels as RL

    d = str(tmp_path / "labels")
    common = dict(workspace="default", subject="call-1", rubric_id="overlap",
                  reviewer="Ana", automated_verdict="fail",
                  automated_source="console-scorer:candidate-moments",
                  candidate_count=1, evidence_sha256="e" * 64,
                  scorer_version="t", config_sha256="sha256:x")
    RL.write_label(d, RL.make_label(label="pass", now=1_700_000_000, **common))
    RL.write_label(d, RL.make_label(label="fail", now=1_700_000_100, **common))
    other = dict(common, reviewer="Bo")
    RL.write_label(d, RL.make_label(label="pass", now=1_700_000_050, **other))
    report = _calibrate_json(capsys, d)
    assert report["source"] == {"review_labels": d, "label_files": 3,
                                "counted": 2, "superseded": 1}
    (rubric,) = report["rubrics"]
    assert rubric["n"] == 2
    assert rubric["agree"] == 1  # Ana's latest (fail) agrees; Bo's pass does not
    assert rubric["reviewers"] == ["Ana", "Bo"]


def test_review_labels_unusable_input_is_exit_2(tmp_path):
    assert _run(["rubric", "calibrate", "--review-labels",
                 str(tmp_path / "missing")]) == 2
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _run(["rubric", "calibrate", "--review-labels", str(empty)]) == 2
    # an edited label file no longer matches its content address
    d = _review_labels(tmp_path, [("overlap", "pass", 1)])
    (path,) = list((tmp_path / "review-labels").iterdir())
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["label"] = "fail"
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert _run(["rubric", "calibrate", "--review-labels", d]) == 2


def test_review_labels_and_labeled_are_mutually_exclusive(tmp_path):
    with pytest.raises(SystemExit) as exc:
        _run(["rubric", "calibrate", "--labeled", str(tmp_path),
              "--review-labels", str(tmp_path)])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        _run(["rubric", "calibrate"])
    assert exc.value.code == 2


def test_review_labels_run_no_judge_and_write_out(tmp_path, monkeypatch, capsys):
    def no_judge(args):
        raise AssertionError("the review-label path never builds a judge")

    monkeypatch.setattr(cli, "_build_judge", no_judge)
    d = _review_labels(tmp_path, [("overlap", "fail", 2)])
    out = str(tmp_path / "agreement.json")
    assert _run(["rubric", "calibrate", "--review-labels", d, "--out", out]) == 0
    with open(out, encoding="utf-8") as fh:
        report = json.load(fh)
    assert report["rubrics"][0]["status"] == "INCONCLUSIVE"
