#!/usr/bin/env bash
# Backfill GitHub Releases for version tags that have none (for the owner to run).
#
# From 3 Dec 2026 the release workflow (.github/workflows/release.yml, job
# github-release) creates the Release on every tag push. Tags pushed before that
# (v1.23.0 and v1.24.0 at the time of writing) need this one-off backfill.
#
# Dry run by default: prints what it would do and changes nothing.
#
#   scripts/backfill_github_releases.sh                       # dry run, v1.23.x + v1.24.0
#   scripts/backfill_github_releases.sh --apply               # create them
#   scripts/backfill_github_releases.sh --apply --assets      # also attach the wheel and
#                                                             # sdist from PyPI (sha256-checked)
#   scripts/backfill_github_releases.sh --tags "v1.20.0 v1.19.1"
#   scripts/backfill_github_releases.sh --all-missing         # every v*.*.* tag with no Release
#
# Notes for each tag come from CHANGELOG.md as it was AT that tag
# (scripts/release_notes.py). Releases are created oldest first, and only the
# newest version tag in the repository is marked "Latest".
# Needs: git (with tags fetched), gh (authenticated with write access), python3.
set -euo pipefail
cd "$(dirname "$0")/.."

REPO="attenlabs/hotato"
APPLY=0
ASSETS=0
TAGS=""
ALL_MISSING=0
while [ $# -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1 ;;
    --assets) ASSETS=1 ;;
    --tags) [ $# -ge 2 ] || { echo "--tags needs a value" >&2; exit 2; }; TAGS="$2"; shift ;;
    --all-missing) ALL_MISSING=1 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

git fetch --tags --quiet origin
if [ "$ALL_MISSING" = 1 ]; then
  TAGS=$(git tag -l 'v[0-9]*.[0-9]*.[0-9]*')
elif [ -z "$TAGS" ]; then
  TAGS="$(git tag -l 'v1.23.*') v1.24.0"
fi
TAGS=$(printf '%s\n' $TAGS | sort -V | uniq)
NEWEST=$(git tag -l 'v[0-9]*.[0-9]*.[0-9]*' | sort -V | tail -1)

run() {
  if [ "$APPLY" = 1 ]; then "$@"; else printf 'would run:'; printf ' %q' "$@"; echo; fi
}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
made=0
for tag in $TAGS; do
  git rev-parse -q --verify "refs/tags/$tag" > /dev/null || { echo "$tag: no such tag, skipped" >&2; continue; }
  if gh release view "$tag" -R "$REPO" > /dev/null 2>&1; then
    echo "$tag: Release exists, skipped"
    continue
  fi
  ver="${tag#v}"
  notes="$work/$tag.md"
  if ! git show "$tag:CHANGELOG.md" | python3 scripts/release_notes.py "$ver" --changelog - > "$notes"; then
    echo "$tag: CHANGELOG.md at that tag has no [$ver] section, skipped" >&2
    continue
  fi
  latest="--latest=false"
  [ "$tag" = "$NEWEST" ] && latest="--latest"
  echo "$tag: notes ($(wc -l < "$notes") lines) from CHANGELOG.md at $tag"
  run gh release create "$tag" -R "$REPO" --verify-tag "$latest" \
    --title "hotato $ver" --notes-file "$notes"
  if [ "$ASSETS" = 1 ]; then
    # The PyPI files for this version, each checked against PyPI's own sha256.
    python3 - "$ver" "$work/$tag-dist" <<'PY'
import hashlib, json, os, sys, urllib.request
ver, out = sys.argv[1], sys.argv[2]
os.makedirs(out, exist_ok=True)
meta = json.load(urllib.request.urlopen(f"https://pypi.org/pypi/hotato/{ver}/json", timeout=30))
for f in meta["urls"]:
    data = urllib.request.urlopen(f["url"], timeout=120).read()
    if hashlib.sha256(data).hexdigest() != f["digests"]["sha256"]:
        raise SystemExit(f"sha256 mismatch for {f['filename']}")
    open(os.path.join(out, f["filename"]), "wb").write(data)
    print(f"  {f['filename']}: sha256 matches PyPI")
PY
    run gh release upload "$tag" -R "$REPO" "$work/$tag-dist"/*
  fi
  made=$((made + 1))
done

if [ "$APPLY" = 1 ]; then
  echo "created $made Release(s)."
else
  echo "dry run: $made Release(s) would be created. Re-run with --apply to create them."
fi
