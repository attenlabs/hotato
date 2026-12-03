"""hotato.importers._common: the YAML reader without PyYAML (block scalars,
multi-document streams), field accounting, CSV/XLSX readers, and the writer's
validation through hotato's own case / assertion / rubric validators. Offline."""

from __future__ import annotations

import json
import os
import sys
import zipfile

import pytest

from hotato.importers import _common as C


@pytest.fixture(params=["pyyaml", "fallback"])
def yaml_mode(request, monkeypatch):
    if request.param == "pyyaml":
        pytest.importorskip("yaml")
    else:
        monkeypatch.setitem(sys.modules, "yaml", None)
    return request.param


def test_yaml_block_scalars_and_documents(yaml_mode):
    text = (
        "name: Refund flow\n"
        "persona:\n"
        "  prompt: |\n"
        "    You are angry.\n"
        "    Order {{order}}.\n"
        "  accent: british\n"
        "metrics:\n"
        "  - name: resolved\n"
        "    description: >-\n"
        "      Did the agent\n"
        "      resolve it?\n"
        "---\n"
        "name: second\n"
    )
    docs = C.parse_yaml_text(text, "x.yaml")
    assert isinstance(docs, list) and len(docs) == 2
    first = docs[0]
    assert first["persona"]["prompt"] == "You are angry.\nOrder {{order}}.\n"
    assert first["persona"]["accent"] == "british"
    assert first["metrics"][0]["description"] == "Did the agent resolve it?"
    assert docs[1] == {"name": "second"}


def test_fields_records_mapped_and_leftover():
    f = C.Fields({"a": 1, "b": "x", "c": {"d": 2}, "e": None, "id": "7"}, "root")
    assert f.get("a", to="case.goal") == 1
    f.skip("id")
    mapped, unmapped = f.finish()
    assert mapped == [{"field": "root.a", "to": "case.goal"}]
    assert {u["field"] for u in unmapped} == {"root.b", "root.c"}
    assert all("value" in u and u["reason"] for u in unmapped)


def test_as_lines_splits_bullets_and_lists():
    assert C.as_lines("- one\n- two\n\n3. three") == ["one", "two", "three"]
    assert C.as_lines([{"description": "x"}, "y", ""]) == ["x", "y"]


def test_csv_reader_keeps_extra_columns(tmp_path):
    p = tmp_path / "t.csv"
    p.write_text("input,expected_behaviors\nhi,greets\nbye,ends,EXTRA\n", encoding="utf-8")
    rows = C.read_csv_rows(str(p))
    assert rows[0] == {"input": "hi", "expected_behaviors": "greets"}
    assert rows[1]["__extra_columns__"] == "EXTRA"


def _xlsx(path, rows):
    shared = sorted({c for r in rows for c in r})
    idx = {s: i for i, s in enumerate(shared)}
    sheet_rows = []
    for ri, r in enumerate(rows, start=1):
        cells = "".join(
            f'<c r="{chr(65 + ci)}{ri}" t="s"><v>{idx[c]}</v></c>' for ci, c in enumerate(r))
        sheet_rows.append(f'<row r="{ri}">{cells}</row>')
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rns = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/workbook.xml",
                    f'<workbook {ns} {rns}><sheets><sheet name="Tests" sheetId="1" '
                    'r:id="rId1"/></sheets></workbook>')
        zf.writestr("xl/_rels/workbook.xml.rels",
                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
                    'relationships"><Relationship Id="rId1" Target="worksheets/data.xml" '
                    'Type="x"/></Relationships>')
        zf.writestr("xl/worksheets/data.xml",
                    f'<worksheet {ns}><sheetData>{"".join(sheet_rows)}</sheetData></worksheet>')
        zf.writestr("xl/sharedStrings.xml",
                    f'<sst {ns}>' + "".join(f"<si><t>{s}</t></si>" for s in shared) + "</sst>")


def test_xlsx_reader_follows_workbook_rels(tmp_path):
    p = tmp_path / "t.xlsx"
    _xlsx(str(p), [["input", "expected_behaviors"], ["hello", "greets back"]])
    assert C.read_xlsx_rows(str(p)) == [{"input": "hello", "expected_behaviors": "greets back"}]


def test_xlsx_reader_refuses_non_zip(tmp_path):
    p = tmp_path / "t.xlsx"
    p.write_text("not a zip", encoding="utf-8")
    with pytest.raises(C.ImportInputError):
        C.read_xlsx_rows(str(p))


def test_writer_validates_and_splits_incomplete(tmp_path):
    r = C.Result("demo", "src.json")
    r.add_case(source_id="1", name="Has criterion", persona="A caller",
               goal="Book {{slot}}", success_criteria=["books it"])
    r.add_case(source_id="2", name="No criterion", persona="A caller", goal="Chat")
    r.add_assertion(C.phrase_assertion("no-swear", regex="damn", absent=True))
    r.add_rubric(C.judge_rubric("polite", "Was the agent polite?"), "m1")
    out = tmp_path / "out"
    rep = C.validate_and_write(r, str(out))
    assert rep["summary"]["cases_written"] == 1
    assert rep["summary"]["cases_incomplete"] == 1
    written = [c for c in rep["cases"] if c["status"] == "written"][0]
    assert os.path.isfile(written["file"])
    # the placeholder with no value got a visible value and a note
    from hotato import sim_test
    cases = sim_test.load_cases(str(out / "scenarios"))
    assert cases[0]["goal"] == "Book <slot>"
    assert any("slot" in n for n in written["notes"])
    inc = [c for c in rep["cases"] if c["status"] == "incomplete"][0]
    assert json.loads(open(inc["file"], encoding="utf-8").read())["draft_case"]["name"] == "No criterion"
    # the assertion and rubric files load through hotato's own loaders
    from hotato.assert_ import parse_assertions_yaml, validate_assertions_doc
    from hotato.rubric import load_rubrics_file
    validate_assertions_doc(parse_assertions_yaml((out / "assertions.json").read_text("utf-8")))
    assert load_rubrics_file(str(out / "rubrics.json"))[0]["id"] == "polite"
    # a second import into the same directory needs --force
    with pytest.raises(C.ImportInputError):
        C.validate_and_write(r, str(out))
    C.validate_and_write(r, str(out), force=True)


def test_api_key_message_names_the_variable():
    with pytest.raises(C.ImportInputError, match=r"\$VAPI_API_KEY"):
        C.api_key({}, ("VAPI_API_KEY",), "Vapi")
    assert C.api_key({"VAPI_API_KEY": " k "}, ("VAPI_API_KEY",), "Vapi") == "k"
