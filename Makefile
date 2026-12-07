# One local gate. `make ready` runs the checks the CI fast lane runs, in the same
# order, and on success writes <git-dir>/hotato-ready = the HEAD sha it passed at.
# The ship queue takes a branch only when that stamp equals the branch tip.
#
#   make ready     lint + generated files + tests (parallel) + package smoke + stamp
#   make gen       rebuild every generated file (after a merge, never hand-merge them)
#   make test      the full suite, parallel (pytest-xdist)
#   make smoke     build sdist + wheel, leak-scan, install the wheel in a fresh venv outside the repo
#   make release-sync   on release-please's release PR: carry the new version to every lockstep site,
#                       re-mint the Atlas records with the packaged wheel, rebuild the generated files
#
# Python: .venv/bin/python when present, else python3. Setup once:
#   python3 -m venv .venv && .venv/bin/pip install -e ".[dev,cloud,sso,mcp]" -r ci/requirements-ci.txt

PY ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
export PYTHONPATH := src
export BROWSER := true
export HOTATO_NO_BROWSER := 1

# Order matters: llms-full.txt is built last from the files the others write.
GENERATORS := sync_core_loop sync_skills build_cli_doc build_retired_doc build_metrics_doc \
              build_metric_pages build_cloud_api_doc build_pypi_readme build_llms_full

.PHONY: ready gen gen-check lint test smoke clean-stamp release-sync

ready: clean-stamp
	@test -z "$$(git status --porcelain --untracked-files=no)" || \
	  { echo "make ready: commit or stash tracked changes first (the stamp names a commit)"; exit 1; }
	@git rev-parse HEAD > "$$(git rev-parse --absolute-git-dir)/hotato-ready.pending"
	$(MAKE) lint gen-check test smoke
	@d="$$(git rev-parse --absolute-git-dir)"; \
	  test "$$(git rev-parse HEAD)" = "$$(cat "$$d/hotato-ready.pending")" && \
	  test -z "$$(git status --porcelain --untracked-files=no)" || \
	  { echo "make ready: HEAD moved or the run changed tracked files; not stamped"; exit 1; }; \
	  mv "$$d/hotato-ready.pending" "$$d/hotato-ready"
	@echo "ready: $$(git rev-parse --short HEAD) stamped"

clean-stamp:
	@rm -f "$$(git rev-parse --absolute-git-dir)/hotato-ready"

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
smoke:
	@rm -rf dist && $(PY) -m build --sdist --wheel > /dev/null
	$(PY) scripts/check_dist_no_leak.py dist/*.tar.gz
	@unset PYTHONPATH; $(PY) -m venv --clear "$(SMOKE)" && "$(SMOKE)/bin/pip" install -q dist/*.whl && \
	  cd "$(SMOKE)" && "$(SMOKE)/bin/hotato" --version && \
	  { "$(SMOKE)/bin/hotato" check --demo > demo.log 2>&1 || { cat demo.log; exit 1; }; } && \
	  echo "clean install: ok"

release-sync:
	$(PY) scripts/sync_version.py
	$(MAKE) smoke
	unset PYTHONPATH; PATH="$(SMOKE)/bin:$$PATH" "$(SMOKE)/bin/python" scripts/regen_atlas_records.py
	$(MAKE) gen
