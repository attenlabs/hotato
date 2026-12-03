"""Shared machinery for ``hotato import <vendor>``.

Every importer reads a vendor's own export (a file on disk, the primary path)
or, where the vendor documents a read API, fetches the same objects with the
user's own key from an environment variable. It then maps each test into
hotato's EXISTING native formats -- nothing parallel is invented:

* a ``hotato test run`` case file per test (:func:`hotato.sim_test.parse_case`
  validates every one before it is written): ``persona``, ``goal``,
  ``success_criteria``, ``forbidden``, ``expected_tool_calls``, ``max_turns``,
  ``repeat``, ``variables``;
* deterministic checks (exact text, regex) as an ``assert.v1`` document
  (validated by :func:`hotato.assert_.validate_assertions_doc`);
* model-judged scoring rules as ``rubric.v1`` rubric objects (validated by
  :func:`hotato.rubric.validate_rubric_object`).

Nothing is dropped silently. A :class:`Fields` wrapper records every source
key an importer reads; whatever it never read lands in ``import-report.json``
with its value, next to what each mapped field became. A test with no success
condition at all cannot be a valid case, so it is written under
``incomplete/`` (the drafted case plus the reason) instead of ``scenarios/``.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from ..errors import open_regular as _open_regular
from ..errors import require_regular_file as _require_regular_file

REPORT_KIND = "hotato.import-report"
REPORT_VERSION = 1
MAX_INPUT_BYTES = 64 * 1024 * 1024
_PREVIEW = 300


class ImportInputError(ValueError):
    """Bad input for an importer: the CLI's exit-2 path."""


# =========================================================================
# Reading inputs
# =========================================================================

def read_input_text(path: str) -> str:
    with _open_regular(path, "rb") as fh:
        raw = fh.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ImportInputError(f"{path}: larger than {MAX_INPUT_BYTES} bytes")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ImportInputError(f"{path}: not UTF-8 text ({exc})") from exc
    return text


_BLOCK_HEAD = re.compile(r"^(\s*)((?:-\s+)?(?:[^#'\"\s][^#]*?|\"[^\"]*\"|'[^']*'):|-)\s+([|>])([+-]?)\s*(#.*)?$")


def _fold_block_scalars(text: str) -> Tuple[str, Dict[str, str]]:
    """Replace each ``key: |`` / ``key: >`` block scalar with a placeholder
    token, so the zero-dependency YAML subset parser (which has no block
    scalars) can read the rest. Returns the rewritten text and the token map."""
    lines = text.replace("\r\n", "\n").split("\n")
    out: List[str] = []
    blocks: Dict[str, str] = {}
    i = 0
    while i < len(lines):
        m = _BLOCK_HEAD.match(lines[i])
        if not m:
            out.append(lines[i])
            i += 1
            continue
        indent = len(m.group(1))
        body: List[str] = []
        j = i + 1
        while j < len(lines):
            ln = lines[j]
            if ln.strip() and (len(ln) - len(ln.lstrip(" "))) <= indent:
                break
            body.append(ln)
            j += 1
        nonblank = [b for b in body if b.strip()]
        strip = min((len(b) - len(b.lstrip(" ")) for b in nonblank), default=0)
        body_lines = [b[strip:] if b.strip() else "" for b in body]
        while body_lines and not body_lines[-1]:
            body_lines.pop()
        if m.group(3) == "|":
            value = "\n".join(body_lines)
        else:
            value = re.sub(r"(?<!\n)\n(?!\n)", " ", "\n".join(body_lines))
        if m.group(4) != "-" and value:
            value += "\n"
        token = f"__hotato_block_{len(blocks)}__"
        blocks[token] = value
        out.append(f"{m.group(1)}{m.group(2)} {token}")
        i = j
    return "\n".join(out), blocks


def _unfold(value: Any, blocks: Dict[str, str]) -> Any:
    if isinstance(value, str):
        return blocks.get(value, value)
    if isinstance(value, list):
        return [_unfold(v, blocks) for v in value]
    if isinstance(value, dict):
        return {k: _unfold(v, blocks) for k, v in value.items()}
    return value


def parse_yaml_text(text: str, path: str) -> Any:
    """YAML (or JSON) text to Python. PyYAML when it is importable; otherwise
    hotato's own zero-dependency subset reader, extended here with block
    scalars. Multi-document streams (``---``) return a list of documents."""
    stripped = text.lstrip()
    if stripped[:1] in ("{", "["):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    try:
        import yaml  # type: ignore
    except ImportError:
        yaml = None
    if yaml is not None:
        try:
            docs = [d for d in yaml.safe_load_all(text) if d is not None]
        except Exception as exc:  # yaml.YAMLError and friends
            raise ImportInputError(f"{path}: not valid YAML ({exc})") from exc
        return docs[0] if len(docs) == 1 else docs
    from ..assert_ import parse_assertions_yaml

    parts = re.split(r"(?m)^---\s*$", text)
    docs = []
    for part in parts:
        if not part.strip():
            continue
        folded, blocks = _fold_block_scalars(part)
        try:
            docs.append(_unfold(parse_assertions_yaml(folded), blocks))
        except Exception as exc:
            raise ImportInputError(
                f"{path}: could not read this YAML without PyYAML ({exc}); "
                "`pip install pyyaml` reads full YAML"
            ) from exc
    if not docs:
        raise ImportInputError(f"{path}: the file holds no document")
    return docs[0] if len(docs) == 1 else docs


def load_structured(path: str) -> Any:
    return parse_yaml_text(read_input_text(path), path)


def iter_files(path: str, exts: Tuple[str, ...]) -> List[str]:
    """One file, or every matching file under a directory (recursive, sorted,
    hidden directories and node_modules skipped)."""
    if os.path.isfile(path):
        return [path]
    if not os.path.isdir(path):
        raise ImportInputError(f"{path}: no such file or directory")
    found = []
    for root, dirs, files in os.walk(path):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "node_modules")
        for f in sorted(files):
            if f.lower().endswith(exts):
                found.append(os.path.join(root, f))
    if not found:
        raise ImportInputError(f"{path}: no {'/'.join(exts)} files found")
    return found


def read_csv_rows(path: str) -> List[Dict[str, str]]:
    text = read_input_text(path)
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ImportInputError(f"{path}: the CSV has no header row")
    rows = []
    for row in reader:
        clean = {(k or "").strip(): (v if v is not None else "") for k, v in row.items()
                 if k is not None}
        extra = row.get(None)
        if extra:
            clean["__extra_columns__"] = ",".join(extra)
        if any(str(v).strip() for v in clean.values()):
            rows.append(clean)
    return rows


def read_xlsx_rows(path: str) -> List[Dict[str, str]]:
    """The first worksheet of an .xlsx as header-keyed rows (stdlib zip + XML;
    shared strings and inline strings both read)."""
    import zipfile
    from xml.etree import ElementTree as ET

    _require_regular_file(path)
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
          "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}
    try:
        # open-ok: path passed require_regular_file on the line above
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        raise ImportInputError(f"{path}: not an .xlsx workbook ({exc})") from exc
    with zf:
        names = set(zf.namelist())
        shared: List[str] = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", ns):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{ns['m']}}}t")))
        sheet = "xl/worksheets/sheet1.xml"
        if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
            wb = ET.fromstring(zf.read("xl/workbook.xml"))
            first = wb.find("m:sheets/m:sheet", ns)
            rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            if first is not None:
                rid = first.get(f"{{{ns['r']}}}id")
                for rel in rels:
                    if rel.get("Id") == rid:
                        target = rel.get("Target", "")
                        sheet = (target.lstrip("/") if target.startswith("/")
                                 else "xl/" + target)
        if sheet not in names:
            raise ImportInputError(f"{path}: the workbook has no readable first sheet")
        root = ET.fromstring(zf.read(sheet))
    grid: List[Dict[int, str]] = []
    for row in root.iter(f"{{{ns['m']}}}row"):
        cells: Dict[int, str] = {}
        for c in row.findall("m:c", ns):
            ref = c.get("r", "")
            letters = re.match(r"[A-Z]+", ref)
            col = 0
            for ch in (letters.group(0) if letters else ""):
                col = col * 26 + (ord(ch) - 64)
            col = col - 1 if letters else len(cells)
            t = c.get("t")
            if t == "inlineStr":
                val = "".join(x.text or "" for x in c.iter(f"{{{ns['m']}}}t"))
            else:
                v = c.find("m:v", ns)
                val = v.text if v is not None and v.text is not None else ""
                if t == "s" and val.isdigit() and int(val) < len(shared):
                    val = shared[int(val)]
            cells[col] = val
        grid.append(cells)
    if not grid:
        raise ImportInputError(f"{path}: the first sheet is empty")
    header = grid[0]
    cols = sorted(header)
    rows = []
    for cells in grid[1:]:
        row = {header[c].strip(): cells.get(c, "") for c in cols if header[c].strip()}
        if any(str(v).strip() for v in row.values()):
            rows.append(row)
    return rows


# =========================================================================
# Field accounting
# =========================================================================

def _preview(value: Any) -> Any:
    if isinstance(value, str):
        return value if len(value) <= _PREVIEW else value[:_PREVIEW] + "..."
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        text = repr(value)
    if len(text) <= _PREVIEW:
        return value
    return text[:_PREVIEW] + "..."


class Fields:
    """A source mapping whose reads are recorded. ``get`` marks a key as
    consumed; :meth:`leftover` returns every key never read, so the report can
    carry it. ``mapped`` notes what a consumed field became."""

    def __init__(self, obj: Any, path: str = ""):
        self.obj = obj if isinstance(obj, dict) else {}
        self.path = path
        self.used: set = set()
        self.mapped: List[Dict[str, str]] = []
        self.unmapped: List[Dict[str, Any]] = []

    def _p(self, key: str) -> str:
        return f"{self.path}.{key}" if self.path else key

    def has(self, key: str) -> bool:
        return key in self.obj

    def get(self, key: str, default: Any = None, *, to: Optional[str] = None) -> Any:
        if key not in self.obj:
            return default
        self.used.add(key)
        val = self.obj[key]
        if to and _present(val):
            self.mapped.append({"field": self._p(key), "to": to})
        return val

    def first(self, keys: Iterable[str], *, to: Optional[str] = None) -> Any:
        for k in keys:
            if k in self.obj and _present(self.obj[k]):
                return self.get(k, to=to)
        for k in keys:  # mark empty aliases consumed too
            if k in self.obj:
                self.used.add(k)
        return None

    def skip(self, *keys: str) -> None:
        """Bookkeeping keys with no test meaning (ids, timestamps, owner ids):
        consumed, listed under ``ignored`` in the report."""
        for k in keys:
            if k in self.obj:
                self.used.add(k)

    def note_unmapped(self, key: str, value: Any, reason: str) -> None:
        self.used.add(key)
        self.unmapped.append({"field": self._p(key), "value": _preview(value),
                              "reason": reason})

    def child(self, key: str) -> "Fields":
        """A nested mapping tracked separately; its leftovers are folded back
        by :meth:`absorb`."""
        self.used.add(key)
        return Fields(self.obj.get(key), self._p(key))

    def absorb(self, other: "Fields") -> None:
        self.mapped.extend(other.mapped)
        self.unmapped.extend(other.unmapped)
        self.unmapped.extend(other.leftover())

    def leftover(self) -> List[Dict[str, Any]]:
        out = []
        for k, v in self.obj.items():
            if k in self.used or not _present(v):
                continue
            out.append({"field": self._p(k), "value": _preview(v),
                        "reason": "no hotato equivalent"})
        return out

    def finish(self) -> Tuple[List[Dict[str, str]], List[Dict[str, Any]]]:
        return self.mapped, self.unmapped + self.leftover()


def _present(value: Any) -> bool:
    return value not in (None, "", [], {})


# =========================================================================
# Building hotato objects
# =========================================================================

def slug(text: str, fallback: str = "test") -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return (s[:60].strip("-") or fallback)


def as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float, bool)):
        return str(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def as_lines(value: Any) -> List[str]:
    """A criterion field to a list of non-empty lines: a list, or a string
    split on newlines / bullet markers / semicolons-free single line."""
    if value is None:
        return []
    if isinstance(value, list):
        out = []
        for v in value:
            if isinstance(v, dict):
                text = next((as_text(v[k]) for k in ("text", "description", "criterion",
                                                     "behavior", "name", "value")
                             if _present(v.get(k))), as_text(v))
            else:
                text = as_text(v)
            if text:
                out.append(text)
        return out
    text = as_text(value)
    if not text:
        return []
    parts = [re.sub(r"^\s*(?:[-*•]|\d+[.)])\s+", "", p).strip()
             for p in text.split("\n")]
    return [p for p in parts if p]


def persona_text(name: Any, description: Any, traits: List[Tuple[str, Any]]) -> str:
    """One persona string from a name, a description and labelled traits
    (accent, pace, emotion, background noise, ...)."""
    head = as_text(name)
    desc = as_text(description)
    trait_bits = [f"{label}: {as_text(v)}" for label, v in traits if _present(v)]
    text = ""
    if head and desc:
        text = f"{head}. {desc}"
    else:
        text = head or desc
    if trait_bits:
        text = (text + (". " if text and not text.endswith(".") else " " if text else "")
                + "; ".join(trait_bits) + ".")
    return text.strip()


_VAR_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")


def close_variables(case: Dict[str, Any], notes: List[str]) -> None:
    """``hotato test run`` refuses a ``{{name}}`` with no value. A vendor
    template can carry placeholders filled at run time; give each a visible
    ``<name>`` value and say so in the report."""
    variables = case.setdefault("variables", {})
    for key in ("persona", "goal"):
        for name in _VAR_RE.findall(case.get(key) or ""):
            if name not in variables:
                variables[name] = f"<{name}>"
                notes.append(f"placeholder {{{{{name}}}}} has no value in the source; "
                             f"set variables.{name}")
    if not variables:
        case.pop("variables")


class Result:
    """Everything one import produced, before it is written."""

    def __init__(self, vendor: str, source: str):
        self.vendor = vendor
        self.source = source
        self.cases: List[Dict[str, Any]] = []
        self.assertions: List[Dict[str, Any]] = []
        self.rubrics: List[Dict[str, Any]] = []
        self.ignored: List[str] = []
        self.unmapped_top: List[Dict[str, Any]] = []
        self.warnings: List[str] = []

    def add_case(self, *, source_id: str, name: str, persona: str, goal: str,
                 success_criteria: Optional[List[str]] = None,
                 forbidden: Optional[List[str]] = None,
                 expected_tool_calls: Optional[List[Any]] = None,
                 max_turns: Optional[int] = None, repeat: Optional[int] = None,
                 variables: Optional[Dict[str, Any]] = None,
                 fields: Optional[Fields] = None,
                 extra_unmapped: Optional[List[Dict[str, Any]]] = None,
                 notes: Optional[List[str]] = None) -> None:
        notes = list(notes or [])
        case: Dict[str, Any] = {"name": name.strip() or source_id or "test"}
        if not persona.strip():
            persona = "A caller."
            notes.append("the source has no persona; a generic caller was written")
        if not goal.strip():
            goal = "Complete the call."
            notes.append("the source has no caller goal; a generic goal was written")
        case["persona"] = persona.strip()
        case["goal"] = goal.strip()
        if success_criteria:
            case["success_criteria"] = _dedupe(success_criteria)
        if forbidden:
            case["forbidden"] = _dedupe(forbidden)
        if expected_tool_calls:
            case["expected_tool_calls"] = expected_tool_calls
        if isinstance(max_turns, int) and not isinstance(max_turns, bool) and max_turns >= 1:
            case["max_turns"] = max_turns
        if isinstance(repeat, int) and not isinstance(repeat, bool) and repeat >= 1:
            case["repeat"] = repeat
        if variables:
            case["variables"] = {str(k): as_text(v) for k, v in variables.items()}
        close_variables(case, notes)
        mapped, unmapped = fields.finish() if fields is not None else ([], [])
        unmapped = unmapped + list(extra_unmapped or [])
        self.cases.append({"source_id": str(source_id), "case": case,
                           "mapped": mapped, "unmapped": unmapped, "notes": notes})

    def add_assertion(self, item: Dict[str, Any]) -> None:
        self.assertions.append(item)

    def add_rubric(self, item: Dict[str, Any], source_id: str,
                   mapped: Optional[List[Dict[str, str]]] = None,
                   unmapped: Optional[List[Dict[str, Any]]] = None) -> None:
        self.rubrics.append({"rubric": item, "source_id": source_id,
                             "mapped": mapped or [], "unmapped": unmapped or []})


def _dedupe(items: List[str]) -> List[str]:
    seen, out = set(), []
    for i in items:
        i = i.strip()
        if i and i not in seen:
            seen.add(i)
            out.append(i)
    return out


def unique_id(base: str, taken: set) -> str:
    cand, n = base, 2
    while cand in taken:
        cand = f"{base}-{n}"
        n += 1
    taken.add(cand)
    return cand


def phrase_assertion(aid: str, *, regex: str, role: str = "agent",
                     absent: bool = False, case_sensitive: Optional[bool] = None) -> Dict[str, Any]:
    item: Dict[str, Any] = {"id": aid, "kind": "phrase", "regex": regex, "role": role}
    if absent:
        item["absent"] = True
    if case_sensitive is not None:
        item["case_sensitive"] = case_sensitive
    return item


def judge_rubric(rid: str, criterion: str, *, dimension: Optional[str] = None,
                 examples: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    item: Dict[str, Any] = {"id": rid, "kind": "judge_rubric", "criterion": criterion.strip()}
    if dimension:
        item["dimension"] = dimension
    if examples:
        item["examples"] = examples
    return item


# =========================================================================
# Writing
# =========================================================================

_OWNED = re.compile(r"^\d{3}-[a-z0-9-]+\.(yaml|json)$")
_OWNED_TOP = ("assertions.json", "rubrics.json", "import-report.json")


def _prepare_out(out_dir: str, force: bool) -> None:
    if os.path.isdir(out_dir) and os.listdir(out_dir):
        if not force:
            raise ImportInputError(f"{out_dir} already holds files; pass --force to "
                               "overwrite, or pick another --out")
        for sub in ("scenarios", "incomplete"):
            d = os.path.join(out_dir, sub)
            if os.path.isdir(d):
                for name in os.listdir(d):
                    if _OWNED.match(name) and os.path.isfile(os.path.join(d, name)):
                        os.remove(os.path.join(d, name))
        for name in _OWNED_TOP:
            p = os.path.join(out_dir, name)
            if os.path.isfile(p):
                os.remove(p)
    os.makedirs(out_dir, exist_ok=True)


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _json_text(doc: Any) -> str:
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def validate_and_write(result: Result, out_dir: str, *, force: bool = False) -> Dict[str, Any]:
    """Validate every object with hotato's own validators, write the files,
    and return the report document (also written as import-report.json)."""
    from .. import sim_test
    from ..assert_ import validate_assertions_doc
    from ..rubric import validate_rubric_object

    _prepare_out(out_dir, force)
    report_cases = []
    written: List[str] = []
    names_taken: set = set()
    n_ok = n_incomplete = 0
    for idx, entry in enumerate(result.cases, start=1):
        case = entry["case"]
        base = slug(case["name"])
        fname = f"{idx:03d}-{unique_id(base, names_taken)}"
        row: Dict[str, Any] = {"source_id": entry["source_id"], "name": case["name"],
                               "mapped": entry["mapped"], "unmapped": entry["unmapped"],
                               "notes": entry["notes"]}
        try:
            sim_test.parse_case(json.loads(json.dumps(case)), fname, default_name=base)
        except ValueError as exc:
            path = os.path.join(out_dir, "incomplete", fname + ".json")
            _write(path, _json_text({"reason": str(exc).split(": ", 1)[-1],
                                     "draft_case": case}))
            row.update(status="incomplete", file=path, reason=str(exc).split(": ", 1)[-1])
            n_incomplete += 1
        else:
            path = os.path.join(out_dir, "scenarios", fname + ".yaml")
            text = ("# imported by hotato import " + result.vendor + " from "
                    + os.path.basename(result.source) + "\n"
                    + sim_test.dump_case(case, True))
            _write(path, text)
            row.update(status="written", file=path)
            n_ok += 1
        written.append(path)
        report_cases.append(row)

    assertions_path = None
    if result.assertions:
        doc = {"version": 1, "assertions": result.assertions}
        validate_assertions_doc(json.loads(json.dumps(doc)))
        assertions_path = os.path.join(out_dir, "assertions.json")
        _write(assertions_path, _json_text(doc))
        written.append(assertions_path)

    rubrics_path = None
    report_rubrics = []
    if result.rubrics:
        objs = []
        for r in result.rubrics:
            validate_rubric_object(json.loads(json.dumps(r["rubric"])))
            objs.append(r["rubric"])
            report_rubrics.append({"source_id": r["source_id"], "id": r["rubric"]["id"],
                                   "mapped": r["mapped"], "unmapped": r["unmapped"]})
        rubrics_path = os.path.join(out_dir, "rubrics.json")
        _write(rubrics_path, _json_text({"version": 1, "rubrics": objs}))
        written.append(rubrics_path)

    unmapped_fields: Dict[str, int] = {}
    for row in report_cases + report_rubrics:
        for u in row["unmapped"]:
            key = _norm_field(u["field"])
            unmapped_fields[key] = unmapped_fields.get(key, 0) + 1
    for u in result.unmapped_top:
        key = _norm_field(u["field"])
        unmapped_fields[key] = unmapped_fields.get(key, 0) + 1
    mapped_fields: Dict[str, str] = {}
    for row in report_cases + report_rubrics:
        for m in row["mapped"]:
            key = _norm_field(m["field"])
            mapped_fields.setdefault(key, m["to"])

    report = {
        "kind": REPORT_KIND, "version": REPORT_VERSION,
        "vendor": result.vendor, "source": result.source, "out": out_dir,
        "summary": {
            "tests": len(result.cases), "cases_written": n_ok,
            "cases_incomplete": n_incomplete,
            "assertions": len(result.assertions), "rubrics": len(result.rubrics),
            "fields_mapped": len(mapped_fields),
            "fields_unmapped": len(unmapped_fields),
        },
        "mapped_fields": dict(sorted(mapped_fields.items())),
        "unmapped_fields": dict(sorted(unmapped_fields.items())),
        "ignored_fields": sorted(set(result.ignored)),
        "cases": report_cases,
        "rubrics": report_rubrics,
        "unmapped": result.unmapped_top,
        "warnings": result.warnings,
        "files": {"scenarios": os.path.join(out_dir, "scenarios"),
                  "assertions": assertions_path, "rubrics": rubrics_path},
    }
    report_path = os.path.join(out_dir, "import-report.json")
    _write(report_path, _json_text(report))
    report["files"]["report"] = report_path
    return report


def _norm_field(path: str) -> str:
    """``flow[rebook].happyPath.persona`` -> ``flow[].happyPath.persona``: the
    summary counts a field once across every test that has it."""
    return re.sub(r"\[[^\]]*\]", "[]", path)


def render_summary(report: Dict[str, Any]) -> str:
    s = report["summary"]
    out = report["out"]
    lines = [
        f"imported {s['tests']} test(s) from {report['vendor']} ({report['source']})",
        f"  {s['cases_written']} case file(s) in {os.path.join(out, 'scenarios')}/",
    ]
    if s["cases_incomplete"]:
        lines.append(f"  {s['cases_incomplete']} incomplete (no success condition in the "
                     f"source): {os.path.join(out, 'incomplete')}/")
    if s["assertions"]:
        lines.append(f"  {s['assertions']} deterministic check(s) in "
                     f"{os.path.join(out, 'assertions.json')}")
    if s["rubrics"]:
        lines.append(f"  {s['rubrics']} judge rubric(s) in {os.path.join(out, 'rubrics.json')}")
    lines.append(f"mapped {s['fields_mapped']} source field(s):")
    for field, to in report["mapped_fields"].items():
        lines.append(f"  {field} -> {to}")
    if report["unmapped_fields"]:
        lines.append(f"NOT mapped ({s['fields_unmapped']} source field(s); values in "
                     "import-report.json):")
        for field, count in report["unmapped_fields"].items():
            lines.append(f"  {field} ({count}x)")
    else:
        lines.append("every source field was mapped or is bookkeeping (ids, timestamps)")
    for w in report["warnings"]:
        lines.append(f"note: {w}")
    lines.append(f"report: {os.path.join(out, 'import-report.json')}")
    if s["cases_written"]:
        lines.append(f"next: hotato test run {os.path.join(out, 'scenarios')} --agent chat:URL")
    return "\n".join(lines) + "\n"


# =========================================================================
# API fetching
# =========================================================================

HttpGet = Callable[[str, Dict[str, str]], Any]


def default_http_get_json(url: str, headers: Dict[str, str]) -> Any:
    from .. import capture as _cap
    return _cap._http_get_json(url, headers=headers)


def default_http_get_text(url: str, headers: Dict[str, str]) -> str:
    from .. import capture as _cap
    return _cap._http_get(url, headers=headers).decode("utf-8", "replace")


def api_key(env: Dict[str, str], names: Tuple[str, ...], vendor: str) -> str:
    for n in names:
        v = (env.get(n) or "").strip()
        if v:
            return v
    raise ImportInputError(f"--api needs your {vendor} key in ${names[0]}"
                       + (f" (or ${', $'.join(names[1:])})" if len(names) > 1 else "")
                       + "; or pass the exported file instead")


def list_items(data: Any, keys: Tuple[str, ...] = ("results", "data", "items")) -> List[Any]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in keys:
            if isinstance(data.get(k), list):
                return data[k]
    return []
