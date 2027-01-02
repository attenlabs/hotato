"""Create real links unless the Windows account lacks the required privilege."""

import pytest


def file_symlink(link, target):
    try:
        link.symlink_to(target)
    except OSError as exc:
        if getattr(exc, 'winerror', None) == 1314:
            pytest.skip('Windows account lacks symlink privilege')
        raise
