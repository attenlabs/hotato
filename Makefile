# One local gate. `make ready` runs the checks the CI fast lane runs, in the same
# order, and on success writes <git-dir>/hotato-ready = the HEAD sha it passed at.
# The ship queue takes a branch only when that stamp equals the branch tip.
#
#   make ready     lint + generated files + tests (parallel) + package smoke + mutcheck + stamp
#                  mutcheck (scripts/mutcheck_shadow.py): mutcheck on HEAD's changed lines,
#                  survivors in a listed guard file block (rule floor); the rest are advisory, with
#                  a local judge model's view logged as a note only. Shadow by default: never blocks, logs to
#                  ~/.local/state/hotato/mutcheck-ready-shadow.jsonl, adds one line to the stamp after
#                  the sha. Fails open ("mutcheck: not run (...)"). MUTCHECK=0 skips; live mode
#                  (HOTATO_MUTCHECK_MODE=live) refuses the stamp on a guard-file survivor unless
#                  HOTATO_MUTCHECK_OVERRIDE=<reason> (logged).
#   make gen       rebuild every generated file (after a merge, never hand-merge them)
#   make test      the full suite, parallel (pytest-xdist)
#   make smoke     build hotato's and hotato-mcp's sdist + wheel, leak-scan them, install both wheels
#                  in a fresh venv outside the repo, run the demo check and one MCP handshake
#   make release-sync   on a release PR, after setting the version in pyproject.toml: carry it to every
#                       lockstep site, smoke-test the packages, rebuild the generated files
#
# Python: .venv/bin/python when present, else python3. Setup once:
#   python3 -m venv .venv && .venv/bin/pip install -e ".[dev,sign,otel]" pyyaml -r ci/requirements-ci.txt

PY ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
export PYTHONPATH := src
export BROWSER := true
export HOTATO_NO_BROWSER := 1

# Order matters: llms-full.txt is built last from the files the others write.
GENERATORS := sync_core_loop sync_skills build_cli_doc build_retired_doc build_pypi_readme build_llms_full build_incident_actions_vectors

.PHONY: ready gen gen-check lint test smoke clean-stamp release-sync readme-media

ready: clean-stamp
	@test -z "$$(git status --porcelain --untracked-files=no)" || \
	  { echo "make ready: commit or stash tracked changes first (the stamp names a commit)"; exit 1; }
	@git rev-parse HEAD > "$$(git rev-parse --absolute-git-dir)/hotato-ready.pending"
	$(MAKE) lint gen-check test smoke
	@$(PY) scripts/mutcheck_shadow.py --python $(PY) --out "$$(git rev-parse --absolute-git-dir)/hotato-ready.mutcheck"
	@d="$$(git rev-parse --absolute-git-dir)"; \
	  test "$$(git rev-parse HEAD)" = "$$(cat "$$d/hotato-ready.pending")" && \
	  test -z "$$(git status --porcelain --untracked-files=no)" || \
	  { echo "make ready: HEAD moved or the run changed tracked files; not stamped"; exit 1; }; \
	  mv "$$d/hotato-ready.pending" "$$d/hotato-ready"; \
	  cat "$$d/hotato-ready.mutcheck" >> "$$d/hotato-ready" 2>/dev/null || true
	@echo "ready: $$(git rev-parse --short HEAD) stamped"

clean-stamp:
	@rm -f "$$(git rev-parse --absolute-git-dir)/hotato-ready" "$$(git rev-parse --absolute-git-dir)/hotato-ready.mutcheck"

gen:
	@for g in $(GENERATORS); do $(PY) scripts/$$g.py > /dev/null || exit 1; done
	@echo "generated files rebuilt; review with git diff"

gen-check:
	@for g in $(GENERATORS); do $(PY) scripts/$$g.py --check > /dev/null || \
	  { echo "stale generated file ($$g): run make gen and commit"; exit 1; }; done
	@echo "generated files up to date"

lint:
	$(PY) -m ruff check src tests
	$(PY) -m mypy

# XDIST=8 on a shared machine; CI uses auto (one worker per core). One retry, as CI: a test
# that passes only on its retry is printed as a flake (list it in tests/QUARANTINE.md).
XDIST ?= auto
FLAKES = $(shell git rev-parse --absolute-git-dir)/hotato-flakes
test:
	@rm -f "$(FLAKES)"
	HOTATO_FLAKE_LOG="$(FLAKES)" $(PY) -m pytest -q -n $(XDIST) --reruns 1 -p no:cacheprovider
	@$(PY) ci/report_flakes.py "$(FLAKES)"

# The venv lives in the git dir (outside the work tree, so nothing in the checkout is importable)
# and is recreated with --clear on every run.
SMOKE = $(shell git rev-parse --absolute-git-dir)/hotato-smoke
MCP_PKG = packages/hotato-mcp
MCP_INIT = {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}
smoke:
	@rm -rf dist $(MCP_PKG)/build && $(PY) -m build --sdist --wheel > /dev/null
	@$(PY) -m build --sdist --wheel --outdir dist/hotato-mcp $(MCP_PKG) > /dev/null && rm -rf $(MCP_PKG)/build
	$(PY) scripts/check_dist_no_leak.py dist/*.tar.gz dist/*.whl
	$(PY) scripts/check_dist_no_leak.py --root $(MCP_PKG) dist/hotato-mcp/*
	@unset PYTHONPATH; $(PY) -m venv --clear "$(SMOKE)" && \
	  "$(SMOKE)/bin/pip" install -q dist/*.whl dist/hotato-mcp/*.whl && \
	  cd "$(SMOKE)" && "$(SMOKE)/bin/hotato" --version && \
	  { "$(SMOKE)/bin/hotato" check --demo > demo.log 2>&1 || { cat demo.log; exit 1; }; } && \
	  echo '$(MCP_INIT)' | "$(SMOKE)/bin/hotato-mcp" > mcp.log && \
	  { grep -q '"serverInfo"' mcp.log || { cat mcp.log; exit 1; }; } && \
	  echo "clean install: ok (hotato, hotato-mcp)"

release-sync:
	$(PY) scripts/sync_version.py
	$(MAKE) smoke
	$(MAKE) gen

# Re-render the README animations from hotato's own output (needs vhs, node + playwright).
readme-media:
	scripts/render_readme_media.sh
