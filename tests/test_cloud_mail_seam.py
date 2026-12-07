"""mail.send: the server's one sender. Plain text, an HTML version and
attachments into the outbox; plain text over the alert emails' SMTP path;
sign-in links go through it."""

from __future__ import annotations

import email
import email.policy
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy", minversion="2.0")

from hotato import monitor as _mon  # noqa: E402
from hotato.cloud import emailauth, mail  # noqa: E402

SMTP_ENV = ("HOTATO_SMTP_HOST", "HOTATO_SMTP_PORT", "HOTATO_SMTP_USER",
            "HOTATO_SMTP_PASSWORD", "HOTATO_SMTP_FROM")


@pytest.fixture(autouse=True)
def _no_smtp(monkeypatch):
    for k in SMTP_ENV:
        monkeypatch.delenv(k, raising=False)


def _read(outbox):
    (f,) = list(outbox.iterdir())
    return email.message_from_bytes(f.read_bytes(), policy=email.policy.default)


def test_outbox_keeps_text_html_and_attachments(tmp_path):
    s = SimpleNamespace(mail_outbox=str(tmp_path))
    assert mail.send(s, "a@example.com", "Weekly report", "plain body",
                     html="<p>html body</p>",
                     attachments=[("report.csv", b"a,b\n1,2\n", ""), ("x.bin", b"\x00", "")])
    msg = _read(tmp_path)
    assert msg["To"] == "a@example.com" and msg["Subject"] == "Weekly report"
    assert msg.get_body(("plain",)).get_content().strip() == "plain body"
    assert "html body" in msg.get_body(("html",)).get_content()
    names = {p.get_filename(): p.get_content_type() for p in msg.iter_attachments()}
    assert names == {"report.csv": "text/csv", "x.bin": "application/octet-stream"}


def test_a_subject_with_a_line_break_stays_one_header(tmp_path):
    s = SimpleNamespace(mail_outbox=str(tmp_path))
    mail.send(s, "a@example.com", "Hi\nBcc: x@example.com", "b")
    msg = _read(tmp_path)
    assert msg["Bcc"] is None and "\n" not in msg["Subject"]


def test_plain_text_uses_the_alert_smtp_path(monkeypatch):
    sent = []
    monkeypatch.setenv("HOTATO_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("HOTATO_SMTP_FROM", "alerts@example.com")
    monkeypatch.setattr(_mon, "send_email", lambda smtp, to, subj, body: sent.append(
        (smtp.host, to, subj, body)) or True)
    s = SimpleNamespace(mail_outbox="")
    assert mail.send(s, "a@example.com", "S", "B")
    assert sent == [("smtp.example.com", ["a@example.com"], "S", "B")]


def test_no_relay_configured_is_false():
    s = SimpleNamespace(mail_outbox="")
    assert mail.send(s, "a@example.com", "S", "B") is False
    assert mail.send(s, "a@example.com", "S", "B", html="<p>x</p>") is False


def test_sign_in_links_go_through_mail_send(monkeypatch):
    calls = []
    monkeypatch.setattr(mail, "send", lambda *a, **k: calls.append(a) or True)
    s = SimpleNamespace(mail_outbox="")
    assert emailauth.send(s, "a@example.com", "Sign in", "link")
    assert calls == [(s, "a@example.com", "Sign in", "link")]
