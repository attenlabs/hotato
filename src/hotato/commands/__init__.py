"""The command registration seam: add a ``hotato`` subcommand without editing cli.py.

A package adds a command by dropping one module into this package
(``src/hotato/commands/<name>.py``) that defines ``COMMAND`` (one
:class:`Command`) or ``COMMANDS`` (a list of them)::

    # src/hotato/commands/simulate.py
    from hotato.commands import Command

    def configure(parser):
        parser.add_argument("scenario")
        parser.add_argument("--format", choices=("text", "json"), default="text")

    def run(args) -> int:
        from hotato import simulate          # heavy imports inside run(), never at module top
        ...
        return 0

    COMMAND = Command(name="simulate", help="place simulated calls against your agent",
                      configure=configure, run=run, extra="sim", requires=("kokoro",))

``cli.build_parser()`` registers every discovered command after the built-in
ones, lists it in ``hotato --help`` (unless ``listed=False``), and a command
of the same name in ``retire.REMOVED`` stops printing its removal line: the
registered command runs instead.

Third-party packages can register the same way through the ``hotato.commands``
entry-point group (``name = "pkg.module"``; the module defines ``COMMAND`` or
``COMMANDS``). A plugin that fails to import is skipped with one stderr line;
it never breaks the built-in commands.

Rules a command module keeps (tests/test_commands_seam.py holds them):

* the module imports only the standard library and ``hotato.commands`` at its
  top, so ``hotato --help`` stays fast and works on a plain install;
* the name is new: it may not reuse a built-in command name (:func:`builtin_names`);
* ``run(args)`` returns the exit code (0 pass, 1 regression/fail, 2 refuse);
  raise ``ValueError``/``OSError`` for bad input and the CLI prints the one
  error shape and exits 2;
* when ``requires`` names modules that an extra provides and one is missing,
  the CLI exits 2 with the install line instead of a traceback.

Standard library only.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import pkgutil
import sys
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

ENTRY_POINT_GROUP = "hotato.commands"

__all__ = ["Command", "ENTRY_POINT_GROUP", "MissingExtra", "builtin_names", "discover",
           "registered_names", "register_into"]


try:  # the CLI's handled-error class, so a missing extra exits 2 with one line
    from .._engine.vad import BackendUnavailable as _Unavailable
except Exception:  # pragma: no cover - the engine always ships
    _Unavailable = RuntimeError


class MissingExtra(_Unavailable):
    """A registered command needs an optional extra that is not installed."""


@dataclass(frozen=True)
class Command:
    """One ``hotato`` subcommand a package registers.

    name:        the word typed after ``hotato`` (lowercase, may contain ``-``).
    help:        one line for ``hotato --help``.
    configure:   ``configure(parser)`` adds the arguments (and any sub-subparsers).
    run:         ``run(args) -> int`` executes it; ``args`` is the argparse Namespace.
    extra:       the pip extra the command needs (``hotato[extra]``), if any.
    requires:    importable module names the extra provides; checked before ``run``.
    description: the longer text for ``hotato NAME --help`` (defaults to ``help``).
    epilog:      text after the arguments in ``hotato NAME --help``.
    listed:      False registers the command without listing it in ``hotato --help``.
    """

    name: str
    help: str
    configure: Callable[[argparse.ArgumentParser], None]
    run: Callable[[argparse.Namespace], int]
    extra: Optional[str] = None
    requires: Tuple[str, ...] = ()
    description: Optional[str] = None
    epilog: Optional[str] = None
    listed: bool = True

    def missing(self) -> List[str]:
        """The ``requires`` modules that cannot be imported here."""
        out = []
        for mod in self.requires:
            try:
                found = importlib.util.find_spec(mod) is not None
            except (ImportError, ValueError):
                found = False
            if not found:
                out.append(mod)
        return out

    def invoke(self, args: argparse.Namespace) -> int:
        gone = self.missing()
        if gone:
            how = (f"pip install 'hotato[{self.extra}]'" if self.extra
                   else "pip install " + " ".join(gone))
            raise MissingExtra(f"hotato {self.name} needs {', '.join(gone)}: {how}")
        rc = self.run(args)
        return 0 if rc is None else int(rc)


def _module_commands(mod) -> List[Command]:
    found = getattr(mod, "COMMANDS", None)
    if found is None:
        one = getattr(mod, "COMMAND", None)
        found = [] if one is None else [one]
    out = []
    for c in found:
        if not isinstance(c, Command):
            raise TypeError(f"{mod.__name__}: COMMAND(S) must be hotato.commands.Command, "
                            f"got {type(c).__name__}")
        out.append(c)
    return out


def _entry_points():
    try:
        from importlib import metadata
    except ImportError:  # pragma: no cover - 3.8 and older
        return []
    try:
        eps = metadata.entry_points()
    except Exception:  # pragma: no cover - a broken install
        return []
    if hasattr(eps, "select"):  # 3.10+
        return list(eps.select(group=ENTRY_POINT_GROUP))
    return list(eps.get(ENTRY_POINT_GROUP, []))  # 3.9


def _warn(msg: str) -> None:
    print(f"hotato: {msg}", file=sys.stderr)


_CACHE: Optional[Tuple[Command, ...]] = None


def discover(*, refresh: bool = False, entry_points: bool = True) -> Tuple[Command, ...]:
    """Every registered command, sorted by name: the modules in this package,
    then the ``hotato.commands`` entry points. Cached per process.

    A module in this package that fails to import raises (it is our own code
    and a test must catch it). A third-party entry point that fails is skipped
    with one stderr line. The first registration of a name wins; a duplicate
    is skipped with one stderr line."""
    global _CACHE
    if _CACHE is not None and not refresh:
        return _CACHE
    found: dict = {}
    for info in sorted(pkgutil.iter_modules(__path__), key=lambda i: i.name):
        if info.name.startswith("_"):
            continue
        mod = importlib.import_module(f"{__name__}.{info.name}")
        for c in _module_commands(mod):
            if c.name in found:
                _warn(f"command {c.name!r} registered twice; keeping the first")
                continue
            found[c.name] = c
    if entry_points:
        for ep in _entry_points():
            try:
                mod = importlib.import_module(ep.value.split(":")[0])
                cmds = _module_commands(mod)
            except Exception as exc:  # a third-party plugin must not break the CLI
                _warn(f"skipped plugin {ep.name!r}: {type(exc).__name__}: {exc}")
                continue
            for c in cmds:
                if c.name in found:
                    _warn(f"plugin {ep.name!r}: command {c.name!r} already registered; skipped")
                    continue
                found[c.name] = c
    _CACHE = tuple(found[k] for k in sorted(found))
    return _CACHE


def registered_names() -> frozenset:
    """The names of every registered command (no parser is built)."""
    try:
        return frozenset(c.name for c in discover())
    except Exception:  # never let a broken module hide the removal lines
        return frozenset()


_BUILTIN: Optional[frozenset] = None


def builtin_names() -> frozenset:
    """Top-level names cli.py registers itself (a package may not reuse one)."""
    global _BUILTIN
    if _BUILTIN is None:
        from .. import cli
        p = cli.build_parser(include_registered=False)
        sub = next(a for a in p._actions if isinstance(a, argparse._SubParsersAction))
        _BUILTIN = frozenset(sub.choices)
    return _BUILTIN


def register_into(subparsers, commands=None) -> List[str]:
    """Add each command's parser to ``subparsers`` (cli.build_parser calls this).

    ``subparsers`` is the top-level subparsers action (or cli's router, which
    takes ``listed=``). A name already present is a built-in: refused with
    ValueError, because the two would shadow each other. Returns the names
    registered."""
    commands = discover() if commands is None else commands
    taken = set(getattr(subparsers, "choices", {}) or {})
    names = []
    for c in commands:
        if c.name in taken:
            raise ValueError(f"hotato.commands: {c.name!r} is a built-in command name; "
                             "pick another name")
        kwargs = dict(help=c.help, description=c.description or c.help,
                      formatter_class=argparse.RawDescriptionHelpFormatter)
        if c.epilog:
            kwargs["epilog"] = c.epilog
        try:
            sp = subparsers.add_parser(c.name, listed=c.listed, **kwargs)
        except TypeError:  # a plain argparse subparsers action
            if not c.listed:
                kwargs.pop("help")
            sp = subparsers.add_parser(c.name, **kwargs)
        c.configure(sp)
        sp.set_defaults(func=c.invoke, _hotato_command=c.name)
        taken.add(c.name)
        names.append(c.name)
    return names
