# Gallery

Every image and worked example Hotato ships, in one place, each one
reproducible with the command shown beside it.

## The bundled demo, rendered

`hotato check --demo --all` writes `hotato-output/local/hotato-demo-report.html`, a
self-contained dashboard with embedded audio and a
hear-the-bug playhead. The report and the terminal walkthrough that produced
it:

- Report: [`assets/hotato-demo-report.png`](assets/hotato-demo-report.png) ·
  [`assets/hotato-demo-report.html`](assets/hotato-demo-report.html)
- Terminal walkthrough: [`assets/hotato-demo.gif`](assets/hotato-demo.gif)

## The README animations

One look for all of them: the report's dark ground, one window frame, one width.
`make readme-media` (scripts/render_readme_media.sh) re-records every one from
hotato's own output on the bundled call.

- The core loop, check to pin to prove: [`media/hotato-check-demo.gif`](media/hotato-check-demo.gif)
- The HTML report and its call drawer: [`media/hotato-report-drawer.gif`](media/hotato-report-drawer.gif)
- Red-team probes against a deliberately leaky stand-in agent: [`media/hotato-toolbox-demo.gif`](media/hotato-toolbox-demo.gif)
- The loop diagram, one dark panel in both themes: [`media/flow.svg`](media/flow.svg).
  Rendered by `python3 scripts/render_brand_art.py --fonts DIR`.

## Trust gallery: eight input conditions, eight verdicts

The full worked set, with verbatim CLI output for every row of the
[trust matrix](TRUST-MATRIX.md), lives in [TRUST-GALLERY.md](TRUST-GALLERY.md).
Summary:

| # | Condition | Verdict |
|---|---|---|
| 1 | Clean dual-channel | Scores, full confidence |
| 2 | Silent caller channel | `NOT SCORABLE`, exit 2 |
| 3 | Silent agent channel | `NOT SCORABLE`, exit 2 |
| 4 | Swapped channels | Scores, with a swap warning |
| 5 | Crosstalk / echo bleed | Scores, at lower confidence |
| 6 | Mono (mixed channel) | `NOT SCORABLE` by default, exit 2; two opt-in escapes, both indicative only |
| 7 | Backchannel candidate | Surfaced as a candidate; you label it |
| 8 | Noisy false-positive candidate | Surfaced, with the reason it is likely spurious |

## Case studies

Recorded-audio write-ups, each following
[case-study-TEMPLATE.md](evidence/case-study-TEMPLATE.md), each carrying a
mandatory "What Hotato did not prove" scope section:

- [`case-studies/vapi-01-hard-interruption.md`](case-studies/vapi-01-hard-interruption.md)

The full index and the launch target (3 external or semi-external studies, 5
consented fixtures, 1 before/after, 1 public PR) is in
[`case-studies/README.md`](case-studies/README.md), tracked against the gap in
[evidence/validation-plan.md](evidence/validation-plan.md).

## Where this fits

This page is the visual survey. For what counts as evidence and how it's
ranked, see [EVIDENCE-PACK.md](EVIDENCE-PACK.md) and
[evidence/README.md](evidence/README.md).
