"""``hotato.catalog`` -- the metric catalog, built from the registries.

Pinned here:
  * every registry entry (envelope timing fields, latency stages, acoustic and
    speech-quality fields, assertion kinds, assertion packs, rubric packs,
    reliability keys, loaded plugins) is in the catalog, with a curated label;
  * no curated label outlives its registry entry;
  * a new registry entry shows up without touching the catalog code;
  * every entry is well-formed and the list is deterministic;
  * docs/metrics.md equals the generator output;
  * ``hotato metrics`` prints the table and the JSON payload.
"""
import json
import os
import subprocess
import sys

import pytest

from hotato import acoustic, cli, latency_stages, simulate
from hotato import assert_ as A
from hotato import assert_packs as AP
from hotato import catalog as C
from hotato import metrics as M
from hotato import rubric as R

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIELDS = ("id", "name", "family", "measured", "unit", "produced_by", "source",
          "description")


@pytest.fixture(autouse=True)
def _clean_registry():
    M.clear_registry()
    yield
    M.clear_registry()


def _ids():
    return {e["id"] for e in C.catalog()}


# --- every registry entry is in the catalog -----------------------------------

def test_no_registry_entry_lacks_a_label_and_no_label_is_stale():
    assert C.unlabelled() == []
    assert C.stale_labels() == []


def test_every_assertion_kind_is_listed():
    ids = _ids()
    missing = [k for k in A.ALL_KINDS if f"assert.{k}" not in ids]
    assert missing == []


def test_every_latency_stage_is_listed():
    ids = _ids()
    assert [k for k, _ in latency_stages.STAGES if f"latency.{k}" not in ids] == []


def test_every_envelope_timing_field_is_listed_or_excluded_with_a_reason():
    entries = C.catalog()
    sources = {e["source"] for e in entries if e["family"] == "Timing and turn-taking"}
    for path in C._envelope_timing_fields():
        listed = f"envelope.v1 events[].{path}" in sources
        assert listed or path in C._TIMING_EXCLUDED, path
        assert not (listed and path in C._TIMING_EXCLUDED), path


def test_every_acoustic_and_speech_quality_field_is_listed():
    ids = _ids()
    probe = acoustic.channel_acoustics([0.0] * 800 + [0.3] * 800, 16000, channel=0)
    for key in probe:
        assert f"audio.{key}" in ids or key in C._ACOUSTIC_EXCLUDED, key
    for key, _, _ in M.SPEECH_QUALITY_FIELDS:
        assert f"speech_quality.{key}" in ids


def test_every_assertion_pack_and_rubric_pack_rubric_is_listed():
    ids = _ids()
    assert [n for n in AP.names() if f"pack.{n}" not in ids] == []
    for e in R.rubric_pack_entries():
        for rid in e["rubric_ids"]:
            assert f"rubric.{rid}" in ids


def test_every_reliability_rate_is_listed():
    ids = _ids()
    for key in simulate.reliability([True]):
        if key in C._RELIABILITY_EXCLUDED:
            continue
        assert C._RELIABILITY_LABELS[key][0] in ids


def test_a_new_registry_entry_appears_without_a_catalog_change(monkeypatch):
    monkeypatch.setattr(latency_stages, "STAGES",
                        latency_stages.STAGES + (("vad", "VAD decision"),))
    ids = _ids()
    assert "latency.vad" in ids
    # ...and the drift check names it, so the suite fails until it is labelled.
    assert C.unlabelled() == ["stage:vad"]


def test_a_rubric_pack_with_an_unknown_family_is_refused(monkeypatch):
    rows = R.rubric_pack_entries()
    rows[0]["family"] = "Vibes"
    monkeypatch.setattr(R, "rubric_pack_entries", lambda: rows)
    with pytest.raises(ValueError, match="Vibes"):
        C.catalog()


def test_reliability_units_match_the_values():
    rows = {e["id"]: e for e in C.catalog()}
    assert rows["reliability.pass_at_1"]["unit"] == "rate 0-1"
    assert rows["reliability.pass_at_k"]["unit"] == "indicator 0/1"
    assert rows["reliability.pass_caret_k"]["unit"] == "indicator 0/1"


def test_loaded_custom_metric_plugins_are_listed_only_on_request(tmp_path):
    plugin = tmp_path / "team_metrics.py"
    plugin.write_text(
        "from hotato.metrics import metric, passed\n\n"
        "@metric(needs=['transcript'], description='greets the caller')\n"
        "def metric_greets(call):\n"
        "    return passed([call.cite_turn(0)])\n",
        encoding="utf-8",
    )
    M.load_plugins([str(plugin)], default_dir=False, entry_points=False)
    assert "custom.greets" not in _ids()
    entries = {e["id"]: e for e in C.catalog(include_plugins=True)}
    row = entries["custom.greets"]
    assert row["family"] == "Custom" and row["measured"] == "assertion"
    assert row["description"] == "greets the caller"


# --- shape -------------------------------------------------------------------

def test_every_entry_is_well_formed():
    entries = C.catalog()
    ids = [e["id"] for e in entries]
    assert len(ids) == len(set(ids))
    for e in entries:
        assert tuple(e) == FIELDS, e["id"]
        assert e["family"] in C.FAMILIES, e["id"]
        assert e["measured"] in C.METHODS, e["id"]
        for f in ("name", "unit", "produced_by", "description"):
            assert e[f], (e["id"], f)
        assert e["produced_by"].startswith("hotato "), e["id"]


def test_catalog_is_in_family_order_and_deterministic():
    first = C.catalog()
    assert first == C.catalog()
    order = [C.FAMILIES.index(e["family"]) for e in first]
    assert order == sorted(order)


def test_every_family_but_custom_plugins_has_metrics():
    counts = C.family_counts(C.catalog())
    assert set(counts) == set(C.FAMILIES)
    assert all(n > 0 for n in counts.values()), counts


def test_rubric_pack_entries_name_the_knowledge_flag_where_needed():
    rows = {e["id"]: e for e in C.catalog()}
    assert "--knowledge FILE" in rows["rubric.hallucination"]["produced_by"]
    assert "--knowledge" not in rows["rubric.empathy"]["produced_by"]
    assert rows["rubric.compliance-disclosure-read"]["family"] == "Safety and compliance"


# --- docs/metrics.md ------------------------------------------------------------

def test_committed_metrics_doc_matches_the_generator():
    with open(os.path.join(ROOT, "docs", "metrics.md"), encoding="utf-8") as fh:
        committed = fh.read()
    assert committed == C.render_markdown(C.catalog()), (
        "docs/metrics.md is stale; regenerate with python3 scripts/build_metrics_doc.py")


def test_build_metrics_doc_check_flag_passes_on_the_committed_file():
    proc = subprocess.run(
        [sys.executable, os.path.join(ROOT, "scripts", "build_metrics_doc.py"), "--check"],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert proc.returncode == 0, proc.stderr


def test_build_metrics_doc_check_flag_fails_on_a_stale_file(tmp_path):
    stale = tmp_path / "metrics.md"
    stale.write_text("# old\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, os.path.join(ROOT, "scripts", "build_metrics_doc.py"),
         "--check", "--out", str(stale)],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert proc.returncode == 1


def test_metrics_doc_lists_the_count_for_every_family():
    md = C.render_markdown(C.catalog())
    counts = C.family_counts(C.catalog())
    for fam, n in counts.items():
        assert f"| {fam} | {n} |" in md


# --- CLI ------------------------------------------------------------------------

def test_cli_metrics_prints_a_table_grouped_by_family(capsys):
    assert cli.main(["metrics"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"{len(C.catalog())} metric(s)")
    for fam in C.FAMILIES:
        assert fam in out
    assert "latency.llm_ttft" in out and "rubric.empathy" in out


def test_cli_metrics_json_and_format_json_are_the_same_payload(capsys):
    assert cli.main(["metrics", "--json"]) == 0
    a = json.loads(capsys.readouterr().out)
    assert cli.main(["metrics", "--format", "json"]) == 0
    b = json.loads(capsys.readouterr().out)
    assert a == b
    assert a["kind"] == "metric-catalog"
    assert a["total"] == len(a["metrics"]) == sum(a["counts"].values())
    assert a["metrics"] == C.catalog()


def test_cli_metrics_family_filter(capsys):
    assert cli.main(["metrics", "--family", "Latency by stage", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert {m["family"] for m in payload["metrics"]} == {"Latency by stage"}


def test_cli_metrics_unknown_family_is_exit_2(capsys):
    assert cli.main(["metrics", "--family", "Vibes"]) == 2
    assert "--family" in capsys.readouterr().err


def test_cli_metrics_with_plugins_lists_them(tmp_path, capsys):
    plugin = tmp_path / "p.py"
    plugin.write_text(
        "from hotato.metrics import passed\n\n"
        "def metric_says_bye(call):\n"
        "    '''the agent says goodbye'''\n"
        "    return passed([call.cite_turn(0)])\n",
        encoding="utf-8",
    )
    assert cli.main(["metrics", "--metrics", str(plugin), "--json"]) == 0
    ids = {m["id"] for m in json.loads(capsys.readouterr().out)["metrics"]}
    assert "custom.says_bye" in ids
