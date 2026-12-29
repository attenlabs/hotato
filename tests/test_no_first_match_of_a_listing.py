"""Directory enumeration has no portable first element."""

import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parent
LISTINGS = {"glob", "iglob", "rglob", "iterdir", "listdir", "scandir"}
# Allow only operations that remove the dependency on enumeration order.
ALLOWED = {
    "sorted": "establishes an order before selection",
    "only": "checks that there is exactly one match",
    "min": "selects by value",
    "max": "selects by value",
}


def _name(call):
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _stops_early(body):
    """Look for direct or conditional exits, not breaks in nested loops."""
    for stmt in body:
        if isinstance(stmt, (ast.Return, ast.Break)):
            return True
        if isinstance(stmt, ast.If) and (_stops_early(stmt.body) or _stops_early(stmt.orelse)):
            return True
    return False


class _FirstMatch(ast.NodeVisitor):
    def __init__(self):
        self.lines = set()
        self.sources = LISTINGS.copy()
        self.listings = set()

    def visit_ImportFrom(self, node):
        if node.module in {"glob", "os"}:
            for alias in node.names:
                if alias.name in LISTINGS or alias.name == "walk":
                    self.sources.add(alias.asname or alias.name)

    def _unsorted(self, node):
        if isinstance(node, ast.Name):
            return node.id in self.listings
        if isinstance(node, ast.Call):
            name = _name(node)
            if name in ALLOWED:
                return False
            if name in self.sources:
                return True
            if name == "walk" and isinstance(node.func, ast.Attribute):
                return isinstance(node.func.value, ast.Name) and node.func.value.id == "os"
            if name in {"list", "tuple", "iter", "set", "filter", "map", "reversed", "join"}:
                return any(self._unsorted(arg) for arg in node.args)
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            return any(self._unsorted(gen.iter) for gen in node.generators)
        if isinstance(node, (ast.List, ast.Tuple)):
            return any(isinstance(item, ast.Starred) and self._unsorted(item.value)
                       for item in node.elts)
        return False

    def visit_FunctionDef(self, node):
        sources, listings = self.sources, self.listings
        self.sources, self.listings = sources.copy(), listings.copy()
        self.generic_visit(node)
        self.sources, self.listings = sources, listings

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Assign(self, node):
        # Also catch `files = list(d.glob(...)); ...; files[0]`.
        self.generic_visit(node)
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if isinstance(target, ast.Name):
                if self._unsorted(node.value):
                    self.listings.add(target.id)
                else:
                    self.listings.discard(target.id)

    visit_AnnAssign = visit_Assign

    def visit_For(self, node):
        # A loop that stops at the first match is another spelling of next().
        if self._unsorted(node.iter) and _stops_early(node.body):
            self.lines.add(node.lineno)
        self.generic_visit(node)

    def visit_Subscript(self, node):
        if isinstance(node.slice, ast.Constant) and node.slice.value == 0 and self._unsorted(node.value):
            self.lines.add(node.lineno)
        self.generic_visit(node)

    def visit_Call(self, node):
        if _name(node) == "next" and node.args and self._unsorted(node.args[0]):
            self.lines.add(node.lineno)
        # re.search(pattern, " ".join(os.listdir(...))) also takes the first match.
        if _name(node) == "search" and len(node.args) >= 2 and self._unsorted(node.args[1]):
            self.lines.add(node.lineno)
        self.generic_visit(node)


def test_no_first_match_of_a_listing():
    failures = []
    for path in sorted(TESTS.rglob("*.py")):
        check = _FirstMatch()
        check.visit(ast.parse(path.read_bytes(), filename=str(path)))
        failures.extend(f"tests/{path.relative_to(TESTS)}:{line}" for line in sorted(check.lines))
    assert not failures, "Name the file, use only(), or sort the listing first:\n" + "\n".join(failures)
