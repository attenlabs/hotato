"""Words in copyable terminal commands (not replay's cmd: protocol)."""

import os
import shlex


def quote_word(word: str) -> str:
    quoted = shlex.quote(word)
    if os.name == 'nt' and quoted != word:
        # cmd.exe needs double quotes. Double trailing backslashes before
        # the closing quote for the Windows argument decoder.
        tail = word[len(word.rstrip('\\')):]
        return '"' + word + tail + '"'
    return quoted


def quote_path(path: str) -> str:
    path = os.fspath(path)
    # Shell quoting alone still leaves argparse looking at an option.
    return quote_word(os.path.join('.', path) if path.startswith('-') else path)


def onset_text(seconds: float) -> str:
    """Keep the usual two decimals without moving a finer-grained onset."""
    short = f'{seconds:.2f}'
    return short if float(short) == seconds else str(seconds)
