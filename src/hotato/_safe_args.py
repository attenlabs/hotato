"""Usage errors that name the option and never repeat a key typed with it."""

import argparse
import re

_FILE_NAME = re.compile(r"(?i)\.(wav|mp3|m4a|flac|ogg|opus|json|jsonl|ya?ml|txt|csv|html?|md|xml|py|hotato)$")
# An AWS secret key: 40 characters that may hold a slash, which other rules read as a path.
_SLASHED_KEY = re.compile(r"(?=.*[0-9])(?=.*[a-z])(?=.*[A-Z])[A-Za-z0-9+][A-Za-z0-9/+]{39}$")


def looks_like_a_key(word: str) -> bool:
    """Not a web address (``errors.hide_url_keys`` cuts its secret parts) and
    not a file name: a long ``recording_20261227_customer.wav`` stays visible."""
    from .ab import _looks_secret

    if "://" in word or _FILE_NAME.search(word):
        return False
    return _looks_secret(word) or bool(_SLASHED_KEY.match(word))


def hide_typed_values(message: str) -> str:
    """argparse repeats a mistyped option word for word (``--tokn=KEY``), and a
    build log keeps it. Name the unknown options without their values, and
    leave out any other word that looks like a key."""
    from .errors import hide_url_keys

    head, sep, tail = message.partition("unrecognized arguments: ")
    if sep and not head:
        words = tail.split()
        options = [w.partition("=")[0] for w in words if w.startswith("-")]
        # The words after an unknown option can be its value: name options only.
        shown = [w[:2] if looks_like_a_key(w) or w[1] != "-" and looks_like_a_key(w[2:]) else w
                 for w in options if len(w) > 1] or \
            [w for w in words if not looks_like_a_key(w)]
        hidden = " (values not shown)" if shown != words else ""
        return (sep + hide_url_keys(" ".join(shown))).rstrip(" :") + hidden
    message = re.sub(r"(?s)^(ambiguous option: [^=\s]+)=.*( could match )", r"\1\2", message)
    message = re.sub(r"(?s)(ignored explicit argument) .*", r"\1", message)
    return hide_url_keys(re.sub(
        r"'([^']*)'", lambda m: "(value not shown)" if looks_like_a_key(m[1]) else m[0], message, count=1))


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        super().error(hide_typed_values(message))
