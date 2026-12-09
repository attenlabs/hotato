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
``COMMANDS``). A plugin that fails to import, reuses a built-in name or whose
``configure`` raises is skipped with one stderr line; it never breaks the
built-in commands.

Rules a command module keeps (tests/test_commands_seam.py holds them):

* the module imports only the standard library and ``hotato.commands`` at its
  top, so ``hotato --help`` stays fast and works on a plain install;
* the name is new: it may not reuse a built-in command name (:func:`builtin_names`);
* ``run(args)`` returns the exit code (0 pass, 1 regression/fail, 2 refuse), and
  ``exit_codes`` says what each code means (``--help`` and ``hotato describe``
  print it); ``examples`` are runnable ``hotato NAME ...`` lines (tests parse them);
* a nested subcommand may ``set_defaults(func=...)``: the seam still runs the
  ``requires`` check first, then calls that function instead of ``run``;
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
from dataclasses import dataclass, replace
from typing import Callable, List, Optional, Tuple

ENTRY_POINT_GROUP = "hotato.commands"

__all__ = ["Command", "DEFAULT_EXIT_CODES", "ENTRY_POINT_GROUP", "MissingExtra",
           "builtin_names", "discover", "get", "registered_names", "register_into"]


try:  # the CLI's handled-error class, so a missing extra exits 2 with one line
    from .._engine.vad import BackendUnavailable as _Unavailable
except Exception:  # pragma: no cover - the engine always ships
    _Unavailable = RuntimeError


class MissingExtra(_Unavailable):
    """A registered command needs an optional extra that is not installed."""


#: What a command's exit codes mean unless it says otherwise.
DEFAULT_EXIT_CODES: Tuple[Tuple[int, str], ...] = (
    (0, "pass"), (1, "a check failed"), (2, "refused: bad input or a missing extra"))

#: Where nested subcommands' own ``func`` defaults are moved, so Command.invoke runs first.
SUB_FUNC = "_hotato_sub_func"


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
    epilog:      text after the arguments in ``hotato NAME --help`` (the exit codes follow it).
    listed:      False registers the command without listing it in ``hotato --help``.
    exit_codes:  ((code, meaning), ...) for ``--help`` and ``hotato describe``.
    examples:    runnable command lines, each starting ``hotato NAME``.
    origin:      set by :func:`discover`: ``package`` or ``entry-point:NAME``.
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
    exit_codes: Tuple[Tuple[int, str], ...] = DEFAULT_EXIT_CODES
    examples: Tuple[str, ...] = ()
    origin: str = "package"

    @property
    def third_party(self) -> bool:
        return self.origin != "package"

    def exit_codes_line(self) -> str:
        return "Exit codes: " + ", ".join(f"{c} = {m}" for c, m in self.exit_codes) + "."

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
        rc = (getattr(args, SUB_FUNC, None) or self.run)(args)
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
                c = replace(c, origin=f"entry-point:{ep.name}")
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


def _drop_parser(subparsers, name: str) -> None:
    """Take a half-registered parser back out (a plugin whose configure raised)."""
    action = getattr(subparsers, "_action", subparsers)
    action._name_parser_map.pop(name, None)
    action._choices_actions[:] = [a for a in action._choices_actions if a.dest != name]


def _hoist_nested_funcs(parser) -> None:
    """Move every nested subparser's ``func`` default to SUB_FUNC, so the
    top-level ``func`` (Command.invoke) is never clobbered."""
    for act in parser._actions:
        if isinstance(act, argparse._SubParsersAction):
            for sp in act.choices.values():
                if "func" in sp._defaults:
                    sp._defaults[SUB_FUNC] = sp._defaults.pop("func")
                _hoist_nested_funcs(sp)


def register_into(subparsers, commands=None) -> List[str]:
    """Add each command's parser to ``subparsers`` (cli.build_parser calls this).

    ``subparsers`` is the top-level subparsers action (or cli's router, which
    takes ``listed=``). A name already present is a built-in: for a module in
    this package that is a ValueError (a test catches it); a third-party
    plugin is skipped with one stderr line, as is one whose ``configure``
    raises. Returns the names registered."""
    commands = discover() if commands is None else commands
    taken = set(getattr(subparsers, "choices", {}) or {})
    names = []
    for c in commands:
        if c.name in taken:
            if c.third_party:
                _warn(f"skipped plugin command {c.name!r} ({c.origin}): the name is taken")
                continue
            raise ValueError(f"hotato.commands: {c.name!r} is a built-in command name; "
                             "pick another name")
        if c.epilog and "Exit codes:" in c.epilog:
            epilog = c.epilog.rstrip()  # the module wrote its own line: print one, not two
        else:
            epilog = (c.epilog.rstrip() + "\n\n" if c.epilog else "") + c.exit_codes_line()
        kwargs = dict(help=c.help, description=c.description or c.help, epilog=epilog,
                      formatter_class=argparse.RawDescriptionHelpFormatter)
        try:
            sp = subparsers.add_parser(c.name, listed=c.listed, **kwargs)
        except TypeError:  # a plain argparse subparsers action
            if not c.listed:
                kwargs.pop("help")
            sp = subparsers.add_parser(c.name, **kwargs)
        try:
            c.configure(sp)
        except Exception as exc:
            if not c.third_party:
                raise
            _drop_parser(subparsers, c.name)
            _warn(f"skipped plugin command {c.name!r} ({c.origin}): "
                  f"{type(exc).__name__}: {exc}")
            continue
        _hoist_nested_funcs(sp)
        sp.set_defaults(func=c.invoke, _hotato_command=c.name)
        taken.add(c.name)
        names.append(c.name)
    return names


def in_package() -> Tuple[Command, ...]:
    """The commands this package's own modules register (no third-party plugin)."""
    return tuple(c for c in discover() if not c.third_party)


def get(name: str) -> Optional[Command]:
    """The registered command of that name, or None."""
    return next((c for c in discover() if c.name == name), None)
