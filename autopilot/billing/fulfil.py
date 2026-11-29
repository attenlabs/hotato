"""Score one sprint order's recordings and stage the deliverable for review.

Everything here is the hotato CLI the buyer could run themselves:
  hotato analyze <recordings> (turn-taking scan)  -> report.html + ranked.json
  hotato init starter --stack S                    -> the GitHub Actions gate
  hotato contract create (worst moments)           -> contracts/ the gate verifies
plus a pytest example and HOTATO-SPRINT.md (how to open the pull request), zipped
as bundle.zip. The moments are measured; the expected behaviour on each contract is
proposed (yield where the agent talked over the caller) and confirmed by the
reviewer before release.
"""
import json
import os
import shutil
import subprocess
import sys
import zipfile

from billing import sprint
from billing.blobs import MAX_FILE_BYTES, Changed

TOP_CONTRACTS = 8
YIELD_KINDS = ("overlap_while_agent_talking", "agent_start_during_caller")
HOTATO = [sys.executable, "-m", "hotato"]
TIMEOUT_S = 2700

PYTEST_EXAMPLE = '''"""Run the sprint's contracts as a pytest test (pip install hotato pytest).

The GitHub Actions workflow in .github/workflows/hotato-contracts.yml runs the same check
on every push; this file is for teams whose CI runs pytest.
"""
import subprocess


def test_hotato_contracts_hold():
    r = subprocess.run(["hotato", "contract", "verify", "contracts", "--junit", "hotato.xml"])
    assert r.returncode == 0, "a pinned turn-taking contract regressed; see hotato.xml"


# Score any recording inline with the plugin's fixture:
# def test_call_yields(hotato_score):
#     env = hotato_score(stereo="call.wav", expect="yield")
#     assert all(e["verdict"]["passed"] for e in env["events"])
'''

GUIDE = """# Hotato proof sprint: your CI gate

1. Copy everything in this folder into the root of {repo}.
2. Commit on a new branch and open a pull request.
3. The workflow `.github/workflows/hotato-contracts.yml` runs `hotato contract verify
   contracts` on every push and pull request. A contract that regresses fails the check.
4. Teams on pytest: `tests/test_hotato_contracts.py` runs the same check.

What is pinned: {n} moments from your calls where the agent's turn-taking was measured
at its worst (see report.html). Each contract states the behaviour expected there
(`yield`: the agent should stop for the caller). Add your own with
`hotato contract create --stereo call.wav --onset <seconds> --expect yield --id <name> --out contracts`.
"""


def _run(args, cwd, run):
    r = run(args, cwd=cwd, capture_output=True, text=True, timeout=TIMEOUT_S)
    return r.returncode, (r.stdout or "")[-2000:], (r.stderr or "")[-2000:]


def sniff(path, ext):
    """True when the file's first bytes are the format its extension claims: RIFF....WAVE for
    .wav; an ID3 tag or an MPEG audio frame sync for .mp3. Anything else (a playlist, an
    ffconcat list, another container) is refused before any decoder sees it."""
    with open(path, "rb") as fh:
        h = fh.read(12)
    if ext == ".wav":
        return h[:4] == b"RIFF" and h[8:12] == b"WAVE"
    if ext == ".mp3":
        return h[:3] == b"ID3" or (len(h) >= 2 and h[0] == 0xFF and (h[1] & 0xE0) == 0xE0)
    return False


def _free(path):
    """path, or path with -2, -3 ... before the extension when taken."""
    stem, ext = os.path.splitext(path)
    n, out = 1, path
    while os.path.exists(out):
        n += 1
        out = f"{stem}-{n}{ext}"
    return out


def _to_wav(src, rec, run):
    """MP3 -> WAV in rec with ffmpeg, keeping every channel. The demuxer is fixed to mp3 and
    only local files may be opened, so the input cannot name other files or URLs. The output
    keeps the source extension (call.mp3 -> call.mp3.wav), so call.mp3 and call.wav in one
    order never overwrite each other. -> path or None."""
    if not shutil.which("ffmpeg"):
        return None
    dest = _free(os.path.join(rec, os.path.basename(src) + ".wav"))
    code, _, _ = _run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "mp3",
                       "-protocol_whitelist", "file", "-i", src, "-c:a", "pcm_s16le", dest],
                      os.path.dirname(src), run)
    if code == 0 and os.path.exists(dest):
        return dest
    if os.path.exists(dest):
        os.remove(dest)  # a partial output is never scored
    return None


def fetch(blobs, order, rec, raw, run):
    """Download exactly the recorded uploads into rec (MP3s are converted). Each one must
    still be the recorded generation, within the size cap by its stored size and by the bytes
    received, of the content type its extension needs, and start with that format's magic
    bytes. -> (paths, notes)."""
    files = order.get("files")
    if not files:
        raise RuntimeError("order has no upload manifest")
    now = {b["key"]: b for b in blobs.list(sprint.uploads_prefix(order["session_id"]))}
    got, notes = [], []
    for f in files:
        name = f["name"]
        ext = os.path.splitext(name)[1].lower()
        cur = now.get(f["key"])
        why = None
        if ext not in sprint.TYPES or not f["key"].startswith(sprint.uploads_prefix(order["session_id"])):
            why = "not a WAV or MP3 upload"
        elif cur is None or str(cur.get("generation")) != str(f.get("generation")):
            why = "changed or removed after Done; not scored"
        elif not 0 < int(cur["size"]) <= MAX_FILE_BYTES:
            why = f"size {cur['size']} bytes is over the {MAX_FILE_BYTES // (1024 * 1024)} MB cap"
        elif cur.get("content_type") != sprint.TYPES[ext]:
            why = f"content type {cur.get('content_type')!r} is not {sprint.TYPES[ext]}"
        if why is None:
            # names in rec are taken first come: an upload never replaces a converted file
            dest = os.path.join(raw, name) if ext == ".mp3" else _free(os.path.join(rec, name))
            try:
                blobs.download(f["key"], dest, generation=f.get("generation"))
            except Changed:
                why = "changed or removed after Done; not scored"
            else:
                size = os.path.getsize(dest)
                if size > MAX_FILE_BYTES or size != int(cur["size"]):
                    why = "received bytes do not match the recorded size"
                elif not sniff(dest, ext):
                    why = f"not a {ext[1:].upper()} file"
                elif ext == ".mp3":
                    wav = _to_wav(dest, rec, run)
                    if wav is None:
                        why = "could not convert MP3 to WAV"
                    else:
                        got.append(wav)
                else:
                    got.append(dest)
                if why and os.path.exists(dest) and os.path.dirname(dest) == rec:
                    os.remove(dest)
        if why:
            notes.append(f"{name}: {why}")
    return got, notes


def propose(ranked, top=TOP_CONTRACTS):
    out, seen = [], set()
    for c in ranked.get("candidates", []):
        if c.get("kind") not in YIELD_KINDS:
            continue
        k = (c["source"], round(float(c["t_sec"]), 1))
        if k in seen:
            continue
        seen.add(k)
        out.append({"source": c["source"], "t_sec": c["t_sec"], "kind": c["kind"],
                    "expect": "yield", "salience": c.get("salience")})
        if len(out) >= top:
            break
    return out


def build(blobs, order, workdir, run=subprocess.run, hotato=HOTATO):
    """-> summary dict. Uploads report.html, ranked.json, bundle.zip, summary.json."""
    sid = order["session_id"]
    stack = order.get("stack") or "generic"
    rec = os.path.join(workdir, "recordings")
    raw = os.path.join(workdir, "mp3")
    out = os.path.join(workdir, "out")
    bundle = os.path.join(workdir, "bundle")
    for d in (rec, raw, out):
        os.makedirs(d, exist_ok=True)
    got, notes = fetch(blobs, order, rec, raw, run)
    if not got:
        raise RuntimeError("no usable recordings: " + "; ".join(notes)[:300])
    ranked_p, report_p = os.path.join(out, "ranked.json"), os.path.join(out, "report.html")
    code, _, err = _run(hotato + ["analyze", rec, "--format", "json", "--out", ranked_p,
                                  "--top", "0", "--no-open"], workdir, run)
    if code != 0:
        raise RuntimeError(f"hotato analyze (json) exit {code}: {err[-300:]}")
    code, _, err = _run(hotato + ["analyze", rec, "--out", report_p, "--no-open"], workdir, run)
    if code != 0:
        raise RuntimeError(f"hotato analyze (html) exit {code}: {err[-300:]}")
    ranked = json.load(open(ranked_p, encoding="utf-8"))
    code, _, err = _run(hotato + ["init", "starter", "--stack", stack, "--out", bundle,
                                  "--force"], workdir, run)
    if code != 0:
        raise RuntimeError(f"hotato init starter exit {code}: {err[-300:]}")
    made, failed = [], []
    for i, p in enumerate(propose(ranked), 1):
        cid = f"sprint-{i:02d}"
        code, _, err = _run(hotato + [
            "contract", "create", "--stereo", os.path.join(rec, p["source"]),
            "--onset", str(p["t_sec"]), "--expect", p["expect"], "--id", cid,
            "--out", os.path.join(bundle, "contracts"), "--stack", stack, "--force",
            "--reviewer", "hotato proof sprint",
            "--rationale", f"{p['kind']} measured at {p['t_sec']}s; expected behaviour "
                           "confirmed at sprint review"], workdir, run)
        (made if code == 0 else failed).append({**p, "id": cid, **({"error": err[-200:]} if code else {})})
    os.makedirs(os.path.join(bundle, "tests"), exist_ok=True)
    with open(os.path.join(bundle, "tests", "test_hotato_contracts.py"), "w") as fh:
        fh.write(PYTEST_EXAMPLE)
    with open(os.path.join(bundle, "HOTATO-SPRINT.md"), "w") as fh:
        fh.write(GUIDE.format(repo=order.get("repo") or "your agent's repository", n=len(made)))
    zpath = os.path.join(out, "bundle.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for root, _, files in os.walk(bundle):
            for f in files:
                p = os.path.join(root, f)
                z.write(p, os.path.relpath(p, bundle))
    summary = {"calls_scanned": ranked.get("calls_scanned"),
               "calls_skipped": ranked.get("calls_skipped"),
               "skipped": ranked.get("skipped", [])[:50],
               "moments": ranked.get("total_candidates"), "contracts": made,
               "contracts_failed": failed, "notes": notes, "stack": stack,
               "repo": order.get("repo")}
    with open(os.path.join(out, "summary.json"), "w") as fh:
        json.dump(summary, fh, indent=2)
    for name, ctype in (("report.html", "text/html"), ("ranked.json", "application/json"),
                        ("bundle.zip", "application/zip"), ("summary.json", "application/json")):
        blobs.upload(os.path.join(out, name), sprint.review_prefix(sid) + name, ctype)
    return summary
