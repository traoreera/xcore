"""Scan d'un plugin en un seul passage par fichier.

Le repli Python du scanner lisait, analysait (`ast.parse`) et parcourait chaque
fichier DEUX fois : une fois pour les imports, une fois pour les builtins et
attributs interdits. Il le fait maintenant une fois, avec son propre parcours de
l'arbre à la place d'`ast.walk`.

Un scanner de sécurité ne doit rien perdre en chemin : ces tests comparent le
nouveau scan à l'ancien — recopié ici tel quel, `ast.walk` compris — sur tout le
code de xcore (qui déclenche des centaines de constats) et sur des fichiers
écrits pour le piéger.
"""

from __future__ import annotations

import ast
import shutil
import textwrap
from pathlib import Path

import pytest

import xcore
from xcore.kernel.security import validation
from xcore.kernel.security.section import (
    FORBIDDEN_ATTRIBUTES,
    FORBIDDEN_BUILTINS,
    ScanResult,
)
from xcore.kernel.security.validation import ASTScanner, _collect_local_modules, _nodes

# ── Référence : le scan d'avant, en deux phases ─────────────────────────────


def _reference_imports(scanner, path: Path, result: ScanResult, local: set) -> None:
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as e:
        result.add_error(f"{path}: erreur de syntaxe : {e}")
        return
    except Exception as e:
        result.add_error(f"{path}: lecture impossible : {e}")
        return

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                scanner._check_py(alias.name, node.lineno, path, result, local)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                continue
            if node.module:
                scanner._check_py(node.module, node.lineno, path, result, local)


def _reference_builtins(path: Path, result: ScanResult, forbidden: set) -> None:
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
    except Exception:
        return

    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            if node.id in FORBIDDEN_BUILTINS:
                result.add_error(
                    f"{path}:{node.lineno}: built-in interdit : {node.id!r}"
                )
            elif node.id in forbidden:
                result.add_error(f"{path}:{node.lineno}: accès interdit : {node.id!r}")
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_ATTRIBUTES:
                result.add_error(
                    f"{path}:{node.lineno}: attribut interdit : {node.attr!r}"
                )
            elif node.attr in forbidden:
                result.add_error(
                    f"{path}:{node.lineno}: accès interdit via attribut : {node.attr!r}"
                )


def _reference_scan(scanner, plugin_dir: Path) -> ScanResult:
    result = ScanResult()
    plugin_dir = plugin_dir.resolve()
    entry = (plugin_dir / "src/main.py").resolve()
    src_dir = entry.parent
    local = _collect_local_modules(src_dir)
    py_files = sorted(set(src_dir.rglob("*.py")) | {entry})
    for py_file in py_files:
        _reference_imports(scanner, py_file, result, local)
    for py_file in py_files:
        _reference_builtins(py_file, result, scanner._forbidden)
        result.scanned.append(str(py_file.relative_to(plugin_dir)))
    return result


def _python_scanner(**kwargs) -> ASTScanner:
    scanner = ASTScanner(**kwargs)
    scanner._cpp = None  # le repli Python, que l'extension C++ soit installée ou non
    return scanner


def _same(scanner, plugin_dir: Path) -> ScanResult:
    """Scanne par les deux chemins, exige le même résultat, et le rend."""
    expected = _reference_scan(scanner, plugin_dir)
    got = scanner.scan(plugin_dir)

    assert got.errors == expected.errors
    assert got.warnings == expected.warnings
    assert got.scanned == expected.scanned
    assert got.passed is expected.passed
    return got


def _plugin(tmp_path: Path, files: dict[str, str | bytes]) -> Path:
    plugin_dir = tmp_path / "plugin"
    for name, content in files.items():
        target = plugin_dir / "src" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(textwrap.dedent(content), encoding="utf-8")
    return plugin_dir


# ── Sur du vrai code ────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def xcore_as_plugin(tmp_path_factory) -> Path:
    """Tout le paquet xcore, déposé comme source d'un plugin."""
    plugin_dir = tmp_path_factory.mktemp("corpus") / "plugin"
    shutil.copytree(
        Path(xcore.__file__).parent,
        plugin_dir / "src",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (plugin_dir / "src" / "main.py").write_text("import os\n")
    return plugin_dir


def test_the_whole_xcore_package_scans_the_same(xcore_as_plugin):
    result = _same(_python_scanner(), xcore_as_plugin)

    # Le corpus exerce vraiment les deux familles de constats.
    assert len(result.scanned) > 100
    assert sum("import interdit" in e for e in result.errors) > 20
    assert sum("built-in interdit" in e for e in result.errors) > 5
    assert sum("attribut interdit" in e for e in result.errors) > 5
    assert len(result.warnings) > 50


def test_the_whole_xcore_package_scans_the_same_with_custom_rules(xcore_as_plugin):
    scanner = _python_scanner(
        extra_forbidden={"asyncio", "logger", "json"},
        extra_allowed={"fastapi", "pydantic.*", "starlette.routing"},
    )

    _same(scanner, xcore_as_plugin)


def test_nodes_come_in_the_order_of_ast_walk(xcore_as_plugin):
    """Même ordre, donc mêmes constats dans le même ordre."""
    files = sorted((xcore_as_plugin / "src").rglob("*.py"))
    assert len(files) > 100

    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        assert [id(n) for n in _nodes(tree)] == [id(n) for n in ast.walk(tree)], path


# ── Sur des fichiers écrits pour le piéger ──────────────────────────────────

TRICKY = {
    "imports.py": """
        import os, sys as system, json
        import os.path as osp
        import a.b.c
        from subprocess import Popen as P, run
        from . import sibling
        from .. import parent
        from .pkg import thing
        from .subprocess import local_despite_its_name
        from ..ctypes import also_local
        from .not_whitelisted_anywhere import something
        from pkg.deep import *
        from collections import (
            OrderedDict,
            deque,
        )

        def lazy():
            import socket
            from ctypes import cdll

            class Inner:
                import pickle

        try:
            import ujson
        except ImportError:
            ujson = None

        if True:
            from importlib import import_module
        """,
    "builtins.py": """
        x = eval("1")
        exec("y = 2")
        f = __import__("os")
        g = getattr(x, "__class__")
        h = compile("1", "", "eval")
        subs = ().__class__.__bases__[0].__subclasses__()
        glob = (lambda: 0).__globals__
        code = f.__code__
        d = x.__dict__
        os = None
        value = os.system
        """,
    "syntax.py": """
        async def serve():
            async with open_() as f:
                async for line in f:
                    yield line

        def modern(x, /, y, *, z=(n := 3)):
            match x:
                case {"k": [eval, *rest]} if rest:
                    return f"{x!r:>{y}} {eval.__name__}"
                case _:
                    return [i for i in range(y) if (j := i) and exec]

        @decorator(eval)
        class C(metaclass=type):
            attr: "os.PathLike[str]" = None

        lam = lambda *a, **k: globals()
        type Alias = dict[str, list[int]]
        """,
    "pkg/__init__.py": "from .deep import helper\n",
    "pkg/deep.py": "import os\nhelper = os.getcwd\n",
    "empty.py": "",
    "comment.py": "# rien d'autre\n",
    "main.py": "import pkg\nfrom pkg import deep\nimport imports\n",
}


def test_tricky_sources_scan_the_same(tmp_path):
    result = _same(_python_scanner(), _plugin(tmp_path, TRICKY))

    assert any("built-in interdit : 'eval'" in e for e in result.errors)
    assert any("attribut interdit : '__subclasses__'" in e for e in result.errors)
    assert any("import interdit — 'subprocess'" in e for e in result.errors)
    assert not any("'pkg" in w for w in result.warnings), "modules locaux reconnus"


@pytest.mark.parametrize(
    "broken",
    [
        "def f(:\n",
        "x = (\n",
        "\tif True:\n  pass\n",
        b"\xff\xfe\x00 pas de l'utf-8",
        b"x = 1\x00\n",
    ],
)
def test_an_unparsable_file_is_reported_once(tmp_path, broken):
    """Un fichier illisible fait échouer le scan, et n'est signalé qu'une fois."""
    plugin_dir = _plugin(
        tmp_path, {"main.py": "import os\nx = eval('1')\n", "bad.py": broken}
    )

    result = _same(_python_scanner(), plugin_dir)

    assert result.passed is False
    assert sum("bad.py" in e for e in result.errors) == 1
    assert any("built-in interdit : 'eval'" in e for e in result.errors)
    assert "src/bad.py" in result.scanned


def test_findings_keep_the_order_of_the_two_phases(tmp_path):
    """Imports de tous les fichiers d'abord, builtins et attributs ensuite."""
    plugin_dir = _plugin(
        tmp_path,
        {
            "a.py": "x = eval('1')\nimport subprocess\n",
            "main.py": "y = exec\nimport ctypes\n",
        },
    )

    result = _same(_python_scanner(), plugin_dir)

    kinds = ["import" if "import interdit" in e else "builtin" for e in result.errors]
    assert kinds == ["import", "import", "builtin", "builtin"]


# ── Ce qui a changé : un seul passage ───────────────────────────────────────


def test_each_file_is_read_and_parsed_once(tmp_path, monkeypatch):
    plugin_dir = _plugin(tmp_path, TRICKY)
    reads: list[str] = []
    parses: list[str] = []
    real_read, real_parse = Path.read_text, ast.parse

    def read_text(self, *args, **kwargs):
        if self.suffix == ".py":
            reads.append(self.name)
        return real_read(self, *args, **kwargs)

    def parse(source, filename="<unknown>", *args, **kwargs):
        parses.append(Path(filename).name)
        return real_parse(source, filename, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(validation.ast, "parse", parse)

    result = _python_scanner().scan(plugin_dir)

    assert sorted(reads) == sorted(Path(name).name for name in TRICKY)
    assert sorted(parses) == sorted(reads)
    assert len(result.scanned) == len(TRICKY)


def test_the_source_directory_is_listed_once(tmp_path, monkeypatch):
    """Modules locaux et liste des fichiers viennent du même parcours de src/."""
    plugin_dir = _plugin(tmp_path, TRICKY)
    walks = []
    real = Path.rglob

    def rglob(self, pattern, **kwargs):
        walks.append(self)
        return real(self, pattern, **kwargs)

    monkeypatch.setattr(Path, "rglob", rglob)

    result = _same_after_reference(_python_scanner(), plugin_dir, walks)

    assert len(walks) == 1
    assert not any("'pkg" in w for w in result.warnings), "modules locaux reconnus"


def _same_after_reference(scanner, plugin_dir: Path, walks: list) -> ScanResult:
    expected = _reference_scan(scanner, plugin_dir)
    walks.clear()  # seuls les parcours du nouveau scan comptent
    got = scanner.scan(plugin_dir)
    assert (got.errors, got.warnings, got.scanned) == (
        expected.errors,
        expected.warnings,
        expected.scanned,
    )
    return got


class _FakeCpp:
    """Extension C++ de doublure : ne trouve rien, comme sur un fichier sain."""

    def scan_directory(self, src_dir, local_modules):
        return []


def test_with_the_cpp_extension_builtins_are_still_checked(tmp_path):
    """Chemin C++ : les imports lui reviennent, le reste passe toujours par l'AST."""
    plugin_dir = _plugin(
        tmp_path, {"main.py": "x = eval('1')\n", "bad.py": "def f(:\n"}
    )
    scanner = ASTScanner()
    scanner._cpp = _FakeCpp()

    result = scanner.scan(plugin_dir)

    assert any("built-in interdit : 'eval'" in e for e in result.errors)
    assert any("bad.py: erreur de syntaxe" in e for e in result.errors)
    assert result.scanned == ["src/bad.py", "src/main.py"]
