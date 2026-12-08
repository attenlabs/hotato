# Flaky tests

A test that fails and then passes on CI's one automatic rerun is a flake. CI names it in the
run's annotations and in the `flakes` artifact; it is listed here with an owner the same day
and fixed within 48 hours. A flaky test is never deleted or skipped to get a green run.
`python3 scripts/flakes.py` lists the flakes CI recorded in recent runs that are not yet here.

| test | first seen | owner | evidence and status |
|---|---|---|---|
| `tests/test_cloud_scenarios_web.py::test_run_selected_scenarios` | 2026-12-07 | cloud app maintainers | 500 from a SQLite FOREIGN KEY failure on `POST /p/{id}/scenarios/run` in the parallel cloud job on a main push; open |
| `tests/test_cloud_runs.py::test_execute_run_records_results_minutes_and_status` | 2026-12-07 | cloud app maintainers | run status read `running` where `done` was expected, parallel cloud job; open |
| `tests/test_cloud_evidence.py::test_webhooked_vapi_call_keeps_recording_timeline_and_transcript` | 2026-12-07 | cloud app maintainers | call page without the call id, parallel cloud job; passed on the next run; open |
| `tests/test_cloud_reliability.py::test_api_gets_429_with_retry_after_per_token` | 2026-12-07 | cloud app maintainers | rate-limit bucket refilled between requests on a slow runner; the bucket now refills once a minute (#166); watch |
