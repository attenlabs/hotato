"""The one "made with hotato" line on the HTML reports and the PR comment.

Every HTML report (``report``, ``autopsy``, ``investigate``/``explain``,
``verify``, ``contract``, ``trace``, ``scan``, ``analyze``, ``team``,
``trend``, ``fix-trial``, ``test``, ``observe``, ``ingest``, ``load`` and the
counterexample capsule page) closes with one small footer line linking to
hotato.dev and saying how to add hotato to another repo; the PR comment
(``pr_report``) ends with the same line. Plain anchors: no image, no script, no
remote asset, so the page still makes zero requests when opened. The Failure Record keeps its own
footer (``failure_render``), which by design carries no link.

Opt out with ``HOTATO_NO_ATTRIBUTION=1`` in the environment, or the global
``hotato --no-attribution <command>`` flag (which sets that variable for the
run). Terminal output never carries it.
"""

from __future__ import annotations

import html
import os

from .theme import MUTED

ENV_VAR = "HOTATO_NO_ATTRIBUTION"
URL = "https://hotato.dev/?utm_source=report&utm_medium=footer"
REPO_URL = "https://github.com/attenlabs/hotato"
ADD_COMMAND = "pip install hotato && hotato init"
MARKER = 'class="hotato-attribution"'

_FALSEY = ("", "0", "false", "no", "off")


def enabled() -> bool:
    """True unless ``HOTATO_NO_ATTRIBUTION`` is set to a truthy value."""
    return os.environ.get(ENV_VAR, "").strip().lower() in _FALSEY


def footer_html() -> str:
    """The footer line, or ``""`` when attribution is switched off."""
    if not enabled():
        return ""
    return (
        f'<p {MARKER} style="margin:28px auto 18px;text-align:center;'
        "font:12px/1.4 ui-sans-serif,system-ui,-apple-system,'Segoe UI',"
        f'sans-serif;color:{MUTED}">made with '
        f'<a href="{html.escape(URL)}" rel="noopener" style="color:inherit">hotato</a>'
        f" &#183; {_add_line_html()}</p>"
    )


def _add_line_html() -> str:
    return (f"add it to another repo: <code>{html.escape(ADD_COMMAND)}</code> &#183; "
            f'<a href="{REPO_URL}" rel="noopener" style="color:inherit">'
            f"{REPO_URL.split('//', 1)[1]}</a>")


def footer_markdown() -> str:
    """The same line for the PR comment, or ``""`` when switched off."""
    return f"<sub>{_add_line_html()}</sub>" if enabled() else ""
