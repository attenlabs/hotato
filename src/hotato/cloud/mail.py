"""The one way the server sends an email: sign-in links, invites, scheduled
reports, issue digests.

:func:`send` writes the message to ``HOTATO_CLOUD_MAIL_OUTBOX`` as an .eml file
when that is set (local runs and tests), else hands it to the SMTP relay the
alert emails use (``HOTATO_SMTP_*``, always STARTTLS). It never raises: a
message that could not be handed over is False and one log line naming only
the relay host.
"""

from __future__ import annotations

import logging
import mimetypes
import os
import smtplib
import ssl
from email.message import EmailMessage
from typing import Iterable, Optional, Tuple

from .. import monitor as _mon
from . import db as m
from .security import sha256_hex

log = logging.getLogger("hotato.cloud.mail")

OUTBOX_FROM = "hotato <no-reply@localhost>"

# An attachment: (file name, bytes, MIME type; empty = guessed from the name).
Attachment = Tuple[str, bytes, str]


def build(sender: str, to: str, subject: str, text: str, html: Optional[str] = None,
          attachments: Iterable[Attachment] = ()) -> EmailMessage:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, to, _mon._one_line(subject)
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    for name, data, mime in attachments:
        mime = mime or mimetypes.guess_type(name)[0] or "application/octet-stream"
        main, _, sub = mime.partition("/")
        msg.add_attachment(bytes(data), maintype=main, subtype=sub or "octet-stream",
                           filename=os.path.basename(name))
    return msg


def send(settings, to: str, subject: str, text: str, html: Optional[str] = None,
         attachments: Iterable[Attachment] = ()) -> bool:
    """Deliver one message (plain text, an optional HTML version, optional
    attachments); False when it could not be handed over."""
    attachments = tuple(attachments)
    if settings.mail_outbox:
        os.makedirs(settings.mail_outbox, exist_ok=True)
        msg = build(OUTBOX_FROM, to, subject, text, html, attachments)
        stamp = m.utcnow().strftime("%Y%m%dT%H%M%S%f")
        path = os.path.join(settings.mail_outbox, f"{stamp}-{sha256_hex(to)[:12]}.eml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(msg.as_string())
        return True
    try:
        smtp = _mon.SmtpSettings.from_env()
    except ValueError:
        return False
    if not html and not attachments:
        return _mon.send_email(smtp, [to], subject, text)   # the alert emails' own path
    if not (smtp.configured and to):
        return False
    msg = build(_mon._one_line(smtp.sender, 320), to, subject, text, html, attachments)
    try:
        with smtplib.SMTP(smtp.host, smtp.port, timeout=smtp.timeout) as srv:
            srv.ehlo()
            srv.starttls(context=ssl.create_default_context())
            srv.ehlo()
            if smtp.user:
                srv.login(smtp.user, smtp.password)
            srv.send_message(msg)
        return True
    except Exception as exc:  # noqa: BLE001 - fail-open, like send_email
        log.warning("mail: smtp %s:%s delivery failed (%s)", _mon._one_line(smtp.host, 100),
                    smtp.port, type(exc).__name__)
        return False
