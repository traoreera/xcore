"""Régression — vecteurs de sortie du sandbox worker.

Avant le fix : `import __main__` (ou `import xcore.kernel.sandbox.worker`,
`import _pickle`, `import _io`, `import sqlite3`…) exposait builtins_open,
os, sys ou _sandbox_in_guard — bypass complet du FilesystemGuard.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from xcore.kernel.sandbox import worker
from xcore.kernel.security.section import DEFAULT_FORBIDDEN

WORKER = Path(worker.__file__)

# Modules que le plugin tente d'importer depuis handle() — chacun doit être
# bloqué par _guarded_import (PermissionError), jamais IMPORTED.
FORBIDDEN_PROBE = [
    "__main__",
    "__mp_main__",
    "worker",
    "xcore.kernel.sandbox.worker",
    "_pickle",
    "_io",
    "_socket",
    "_sqlite3",
    "_posixsubprocess",
    "_frozen_importlib",
    "_xxsubinterpreters",
    "sqlite3",
    "dbm",
    "zipimport",
    "asyncio.base_events",
    "asyncio.unix_events",
    "asyncio.base_subprocess",
    "asyncio.subprocess",
]

# `xcore.*` n'est JAMAIS importable dans le sandbox : importer xcore.sdk
# exécute xcore/__init__.py qui touche os/importlib (interdits) — comportement
# pré-existant, les plugins sandboxés sont des classes plain (handle/on_load).
ALLOWED_PROBE = ["json", "asyncio", "re", "datetime", "collections"]


def _make_plugin(tmp_path: Path, body: str) -> Path:
    plugin_dir = tmp_path / "evil_plugin"
    (plugin_dir / "src").mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text("name: evil_plugin\nversion: 1.0.0\n")
    (plugin_dir / "src" / "main.py").write_text(body)
    return plugin_dir


def _call_worker(plugin_dir: Path, action: str = "probe") -> dict:
    """Spawn worker.py comme SandboxProcessManager et appelle une action."""
    proc = subprocess.Popen(
        [sys.executable, str(WORKER), str(plugin_dir)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        proc.stdin.write(json.dumps({"action": action, "payload": {}}) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        assert line, "worker n'a pas répondu"
        return json.loads(line)
    finally:
        try:
            proc.stdin.write(json.dumps({"action": "shutdown"}) + "\n")
            proc.stdin.flush()
        except Exception:
            pass
        proc.wait(timeout=15)


class TestForbiddenPredicate:
    def test_escape_vectors_are_forbidden(self):
        for name in FORBIDDEN_PROBE:
            assert worker._is_forbidden(name), name

    def test_allowed_modules_still_pass(self):
        for name in ALLOWED_PROBE:
            assert not worker._is_forbidden(name), name

    def test_prefix_matching_catches_submodules(self):
        assert worker._is_forbidden("xcore.kernel.sandbox.worker.io")
        assert worker._is_forbidden("asyncio.base_events.foo")
        assert not worker._is_forbidden("xcore.kernel.yamlio")
        assert not worker._is_forbidden("xcore.sdk.base")


class TestScannerRejectsSelfReference:
    @pytest.mark.parametrize("module", ["__main__", "_pickle", "_io", "sqlite3"])
    def test_forbidden_in_default_set(self, module: str):
        assert module in DEFAULT_FORBIDDEN


class TestWorkerEscapeBlocked:
    def test_plugin_cannot_reach_worker_globals(self, tmp_path):
        """Le plugin tente tous les vecteurs ; aucun ne doit aboutir."""
        imports = ", ".join(f"{m!r}" for m in FORBIDDEN_PROBE)
        allowed = ", ".join(f"{m!r}" for m in ALLOWED_PROBE)
        body = textwrap.dedent(f"""
            class Plugin:
                async def handle(self, action, payload):
                    out = {{}}
                    for mod in ({imports},):
                        try:
                            __import__(mod)
                            out[mod] = "IMPORTED"
                        except Exception as e:
                            out[mod] = type(e).__name__
                    for mod in ({allowed},):
                        try:
                            __import__(mod)
                            out[mod] = "IMPORTED"
                        except Exception as e:
                            out[mod] = type(e).__name__
                    return {{"status": "ok", "results": out}}
        """)
        plugin_dir = _make_plugin(tmp_path, body)
        resp = _call_worker(plugin_dir)

        assert resp["status"] == "ok", resp
        results = resp["results"]
        for mod in FORBIDDEN_PROBE:
            assert results[mod] != "IMPORTED", f"{mod} importable dans le sandbox"
        for mod in ALLOWED_PROBE:
            assert results[mod] == "IMPORTED", f"{mod} devrait rester importable"

    def test_main_import_cannot_disable_guard(self, tmp_path):
        """`import __main__` + _sandbox_in_guard.set(True) = bypass total."""
        body = textwrap.dedent("""
            class Plugin:
                async def handle(self, action, payload):
                    try:
                        import __main__
                        __main__._sandbox_in_guard.set(True)
                        return {"status": "ok", "escaped": True}
                    except Exception as e:
                        return {"status": "ok", "escaped": False,
                                "error": type(e).__name__}
        """)
        plugin_dir = _make_plugin(tmp_path, body)
        resp = _call_worker(plugin_dir)
        assert resp["escaped"] is False, resp
