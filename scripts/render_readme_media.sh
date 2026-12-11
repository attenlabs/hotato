#!/usr/bin/env bash
#
# Re-render every animation the README shows, from hotato's own output, in one
# look (docs/media/src/theme.tape + docs/media/src/frame.py):
#
#   docs/media/hotato-check-demo.gif    check -> pin -> prove (red) -> prove (green)
#   docs/media/hotato-toolbox-demo.gif  redteam against a deliberately leaky stand-in
#   docs/media/hotato-report-drawer.gif the HTML report check --demo writes, dark theme
#
# The file names are kept from earlier releases: PyPI pages link them on main.
#
# The recordings run hotato from a throwaway install of this checkout under
# $HOTATO_DEMO (default /tmp/hotato-demo), so the paths on screen are the ones
# a pip user sees. A guard runs the hero battery first and refuses to record if
# any step prints an `error:` line or the last step does not pass.
#
# Needs: vhs (go install github.com/charmbracelet/vhs@latest) with ttyd and ffmpeg,
# Pillow, the Spline Sans Mono font (hotato.dev's mono face), and for the report
# GIF node with the playwright package (NODE_PATH) and a Chromium (CHROME=path
# when playwright's own is not installed). Run from anywhere: make readme-media
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export HOTATO_DEMO="${HOTATO_DEMO:-/tmp/hotato-demo}"
export HOTATO_NO_BROWSER=1 BROWSER=true
unset NO_COLOR PYTHONPATH

for tool in vhs ffmpeg node; do
  command -v "$tool" >/dev/null 2>&1 || { echo "render_readme_media: $tool not found" >&2; exit 1; }
done

# 1) A throwaway install of this checkout (hotato's core is stdlib-only).
rm -rf "$HOTATO_DEMO"
python3 -m venv --without-pip "$HOTATO_DEMO/.venv"
SITE="$("$HOTATO_DEMO/.venv/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
cp -r src/hotato "$SITE/hotato"
find "$SITE/hotato" -name __pycache__ -prune -exec rm -rf {} +
cat > "$HOTATO_DEMO/.venv/bin/hotato" <<EOF
#!$HOTATO_DEMO/.venv/bin/python
import sys
from hotato.cli import main
sys.exit(main())
EOF
chmod +x "$HOTATO_DEMO/.venv/bin/hotato"
mkdir -p "$HOTATO_DEMO/work"

# 2) Guard: the hero battery, headless, must end on PASS with no error line.
GUARD="$(mktemp -d)"
trap 'rm -rf "$GUARD"; [ -n "${AGENT_PID:-}" ] && kill "$AGENT_PID" 2>/dev/null || true' EXIT
(
  cd "$GUARD"
  export PATH="$HOTATO_DEMO/.venv/bin:$PATH"
  hotato check --demo --platform vapi
  hotato pin apx-6b6440627a76
  hotato prove --contracts contracts && { echo "guard: frozen prove should fail" >&2; exit 1; }
  hotato prove --contracts contracts --replay-agent 'cmd:python -m hotato.demo_agent --fixed'
) > "$GUARD/log" 2>&1 || { cat "$GUARD/log" >&2; echo "GUARD FAILED: the hero battery did not run clean" >&2; exit 1; }
if grep -nE '^[[:space:]]*error:' "$GUARD/log"; then
  echo "GUARD FAILED: a step printed an error line" >&2; exit 1
fi
grep -q '^PASS' "$GUARD/log" || { echo "GUARD FAILED: the last prove did not pass" >&2; exit 1; }

# 3) Hero.
mkdir -p build; rm -rf build/hero.gif build/toolbox.gif build/report "$HOTATO_DEMO/work"/{contracts,hotato-output,.hotato}
env -u SHELLOPTS -u BASHOPTS vhs docs/media/src/hero.tape  # snap Chromium fails under an exported set -u
python3 docs/media/src/frame.py --gif build/hero.gif --label terminal --poster-last 3500 --out docs/media/hotato-check-demo.gif

# 4) Red team, against the deliberately leaky stand-in.
python3 docs/media/src/leaky_chat_agent.py 8853 & AGENT_PID=$!
sleep 0.5
env -u SHELLOPTS -u BASHOPTS vhs docs/media/src/toolbox.tape  # snap Chromium fails under an exported set -u
kill "$AGENT_PID"; AGENT_PID=
python3 docs/media/src/frame.py --gif build/toolbox.gif --label terminal --poster-last 3500 --out docs/media/hotato-toolbox-demo.gif

# 5) The report check --demo wrote in step 3, in its dark theme.
REPORT="$HOTATO_DEMO/work/hotato-output/autopsy-apx-6b6440627a76.html"
[ -f "$REPORT" ] || { echo "missing report: $REPORT" >&2; exit 1; }
node docs/media/src/capture_report.cjs "$REPORT" build/report 1152 540
python3 docs/media/src/frame.py --frames build/report \
  --label "hotato-output/autopsy-apx-6b6440627a76.html" --out docs/media/hotato-report-drawer.gif

ls -l docs/media/*.gif
