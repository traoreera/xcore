"""
worker.py — Subprocess sandboxed : point d'entrée isolé.

Lancé par SandboxProcessManager comme subprocess séparé.
Lit des commandes JSON sur stdin, répond sur stdout.
Limite mémoire appliquée au démarrage via RLIMIT_AS.
Filesystem policy appliquée via FilesystemGuard.
"""

from __future__ import annotations

import asyncio
import builtins as _builtins_module
import contextlib
import importlib.machinery
import importlib.util
import json
import logging
import os
import sys
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path


def _leaf(dotted: str):
    """
    Charge un module FEUILLE de xcore par son fichier, sans exécuter les `__init__`.

    Importer `xcore.kernel.observability.logging` exécute d'abord `xcore/__init__.py`,
    puis celui de chaque package traversé : le worker payait fastapi, pydantic et
    OpenTelemetry (~295 ms et ~48 Mo de RSS par worker, à chaque démarrage ET à chaque
    recyclage) pour un logger, un formateur et un code de sortie (#316). Les modules
    dont il a besoin sont des feuilles — bibliothèque standard uniquement — et sont
    donc chargés directement depuis leur fichier, sous un nom privé.

    Quand xcore est déjà importé (tests, import du worker comme module), on prend
    simplement le module normal : un seul objet module, des patchs qui portent.
    """
    if "xcore" in sys.modules:
        return importlib.import_module(dotted)
    name = "_xcore_leaf_" + dotted.replace(".", "_")
    if name in sys.modules:
        return sys.modules[name]
    # worker.py vit dans xcore/kernel/sandbox/ : la racine du dépôt est 3 crans plus haut.
    path = Path(__file__).resolve().parents[3].joinpath(*dotted.split("."))
    spec = importlib.util.spec_from_file_location(name, path.with_suffix(".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_logging_leaf = _leaf("xcore.kernel.observability.logging")
get_logger = _logging_leaf.get_logger
_TextFormatter = _logging_leaf._TextFormatter
RECYCLE_EXIT_CODE = _leaf("xcore.kernel.sandbox.codes").RECYCLE_EXIT_CODE

# ContextVar par tâche asyncio — évite les race conditions entre coroutines
# qui partageraient le même FilesystemGuard (requis pour la sécurité sandbox).
_sandbox_in_guard: ContextVar[bool] = ContextVar("sandbox_in_guard", default=False)

# Modules qu'un plugin sandboxé ne peut PAS importer — ni directement, ni via
# importlib, ni comme sous-module d'un package autorisé (matching par
# préfixe de chemin, pas par root seul : `xcore.kernel.sandbox.worker` et
# `asyncio.base_events` passaient tous les deux avec un check par root).
#
# Deux familles :
#  - auto-référence : `__main__` / `xcore.kernel.sandbox.*` exposent ce module
#    worker lui-même — builtins_open, os, sys, _sandbox_in_guard (le
#    ContextVar qui désactive TOUT le guard d'un `.set(True)`).
#  - accélérateurs C / modules internes : chaque module Python interdit a son
#    équivalent `_xxx` importable qui contournerait les patchs
#    (`_pickle.loads`, `_socket.socket`, `_sqlite3.connect`,
#    `_posixsubprocess.fork_exec`, `_io.open`, `_frozen_importlib.__import__`…).
#  - asyncio.* autorisé pour le plugin, mais ses sous-modules internes
#    exposent os/socket/subprocess en attributs de module.
_FORBIDDEN_MODULES = frozenset(
    {
        "__main__",
        "__mp_main__",
        "worker",
        # worker.py SEUL est interdit : c'est le seul module du package qui
        # détient les secrets (os, sys, _sandbox_in_guard, open original).
        # Les autres (process_manager, ipc…) sont déjà importés par
        # xcore/__init__ — les bloquer casserait `import xcore.sdk` sans rien
        # protéger (leurs attributs restent accessibles de toute façon).
        "xcore.kernel.sandbox.worker",
        "sqlite3",
        "dbm",
        "_pickle",
        "_socket",
        "_sqlite3",
        "_posixsubprocess",
        "_resource",
        "_ssl",
        "_thread",
        "_imp",
        "_io",
        "_frozen_importlib",
        "_xxsubinterpreters",
        "_interpreters",
        "_testcapi",
        "_testinternalcapi",
        "_dbm",
        "_gdbm",
        "zipimport",
        "nt",
        "msvcrt",
        "winreg",
        "asyncio.base_events",
        "asyncio.unix_events",
        "asyncio.windows_events",
        "asyncio.base_subprocess",
        "asyncio.subprocess",
        "asyncio.selector_events",
        "os",
        "posix",  # module bas niveau sous os sur Unix — accès quasi équivalent
        "pwd",
        "grp",
        "sys",
        "subprocess",
        "shutil",
        "signal",
        "ctypes",
        "cffi",
        "mmap",
        "socket",
        "ssl",
        "http",
        "urllib",
        "httpx",
        "requests",
        "aiohttp",
        "websockets",
        "importlib",
        "imp",
        "builtins",
        "inspect",
        "gc",
        "tracemalloc",
        "dis",
        "tempfile",
        "glob",
        "pickle",
        "shelve",
        "marshal",
        "multiprocessing",
        "threading",
        "concurrent",
        "pty",
        "termios",
        "tty",
        "fcntl",
        "resource",
    }
)


def _is_forbidden(name: str) -> bool:
    """Vrai si `name` ou un de ses packages parents est dans _FORBIDDEN_MODULES."""
    parts = name.lstrip(".").split(".")
    return any(
        ".".join(parts[:i]) in _FORBIDDEN_MODULES for i in range(1, len(parts) + 1)
    )


# _TextFormatter (le même que le process principal, xcore/kernel/observability/
# logging.py) et non un simple format="..." : un basicConfig(format=...) plein
# texte ignore les champs structurés passés en kwargs (logger.info(msg, plugin=...))
# — ils sont attachés via extra={"xcore_ctx": ...} et seuls _TextFormatter/
# _JsonFormatter savent les rendre. Sans ça, ces champs étaient silencieusement
# perdus même une fois le niveau et le drainage stderr corrigés côté kernel.
_worker_handler = logging.StreamHandler(sys.stderr)
_worker_handler.setFormatter(_TextFormatter())
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "WARNING"),
    handlers=[_worker_handler],
)
logger = get_logger("xcore.worker")


# ─────────────────────────────────────────────────────────────────────────────
#  Limite mémoire
# ─────────────────────────────────────────────────────────────────────────────
def _apply_resource_limits() -> None:
    if sys.platform == "win32":
        return
    try:
        import resource

        # ── Mémoire ───────────────────────────────────────────────────────
        max_mb = int(os.environ.get("_SANDBOX_MAX_MEM_MB", "0"))
        if max_mb > 0:
            limit = max_mb * 1024 * 1024
            with contextlib.suppress(Exception):
                resource.setrlimit(resource.RLIMIT_DATA, (limit, limit))
            with contextlib.suppress(Exception):
                resource.setrlimit(resource.RLIMIT_RSS, (limit, limit))
            logger.debug("memory limit applied", max_mb=max_mb, resource="DATA+RSS")

        # ── CPU ───────────────────────────────────────────────────────────
        # RLIMIT_CPU compte le temps CPU CUMULÉ du processus depuis son
        # démarrage : posée une fois à 10 s, elle tuait (SIGXCPU — action par
        # défaut : terminer) tout worker sain après 10 s de CPU au total sur sa
        # vie, soit quelques minutes de requêtes ordinaires, puis le plugin
        # finissait FAILED après `max_restarts`. Deux niveaux à la place :
        #   - limite SOUPLE = budget PAR REQUÊTE, réarmée avant chaque appel à
        #     « CPU déjà consommé + budget » (_arm_cpu_budget) ;
        #   - limite DURE = plafond de CPU cumulé de la vie du worker (+ grace).
        #     Une limite dure ne peut jamais être relevée sans privilège, donc
        #     elle reste un filet côté noyau qu'un plugin ne peut pas contourner.
        #     Avant de l'atteindre le worker se recycle proprement
        #     (_needs_recycle → RECYCLE_EXIT_CODE) au lieu d'être tué.
        global _cpu_budget_s, _cpu_lifetime_s
        max_cpu_s = int(os.environ.get("_SANDBOX_MAX_CPU_SEC", "0"))
        if max_cpu_s > 0:
            _cpu_budget_s = max_cpu_s
            _cpu_lifetime_s = int(os.environ.get("_SANDBOX_MAX_CPU_LIFETIME_SEC", "0"))
            hard = _cpu_lifetime_s + 5 if _cpu_lifetime_s > 0 else None
            _arm_cpu_budget(hard)
            logger.debug(
                "cpu limits applied",
                per_request_s=_cpu_budget_s,
                lifetime_s=_cpu_lifetime_s,
            )

    except Exception as e:
        logger.warning("failed to apply resource limits", error=str(e))


# Budget CPU par requête et plafond cumulé du worker (secondes), 0 = illimité —
# voir _apply_resource_limits.
_cpu_budget_s: int = 0
_cpu_lifetime_s: int = 0

# Importé ici, AVANT l'installation des gardes d'import : `resource` est interdit
# au code du plugin, mais le worker en a besoin à chaque requête.
try:
    import resource as _resource
except ImportError:  # Windows
    _resource = None

# Référence capturée à l'import : un plugin qui remplacerait `time.process_time`
# ne change pas l'horloge que lit le worker.
from time import process_time as _process_time  # noqa: E402

# Limites RLIMIT_CPU actuellement en place (souple, dure), telles que posées par
# `_arm_cpu_budget`. None tant que rien n'a été armé.
_cpu_armed: tuple[int, int] | None = None


def _cpu_consumed() -> float:
    """
    CPU (utilisateur + système) consommé par le processus, en secondes.

    `process_time()` et non `getrusage()` : même grandeur — celle que compte
    RLIMIT_CPU — sans construire la structure `rusage` et ses 16 champs. Lu deux
    fois par requête (armement, puis test de recyclage).
    """
    return _process_time()


def _arm_cpu_budget(hard: int | None = None) -> None:
    """
    Réarme la limite SOUPLE de RLIMIT_CPU à « CPU déjà consommé + budget ».

    `hard` n'est passé qu'au premier appel (il fixe la limite dure, irréversible) ;
    ensuite on garde celle déjà en place. Au dépassement de la limite souple le
    noyau envoie SIGXCPU ; sans handler (`signal` est interdit au plugin) c'est la
    fin du processus, que SandboxProcessManager détecte et relance.

    La limite se compte en secondes entières : deux requêtes qui démarrent dans
    la même seconde de CPU obtiennent la même valeur. L'appel système n'est donc
    fait que lorsqu'elle change — une fois par seconde de CPU consommée, pas une
    fois par requête (avant : `getrusage` + `getrlimit` + `setrlimit` à chaque
    appel).
    """
    global _cpu_armed
    if not _cpu_budget_s or _resource is None:
        return
    try:
        soft = int(_cpu_consumed()) + _cpu_budget_s + 1  # +1 : granularité 1 s
        if hard is None:
            if _cpu_armed is not None:
                hard = _cpu_armed[1]
            else:
                _, hard = _resource.getrlimit(_resource.RLIMIT_CPU)
        if hard != _resource.RLIM_INFINITY:
            soft = min(soft, hard)
        limits = (soft, hard)
        if limits == _cpu_armed:
            return
        _resource.setrlimit(_resource.RLIMIT_CPU, limits)
        _cpu_armed = limits
    except Exception as e:
        logger.debug("cannot re-arm cpu budget", error=str(e))


def _needs_recycle() -> bool:
    """
    Vrai quand la prochaine requête ne pourrait plus avoir son budget complet
    sous le plafond cumulé : mieux vaut se recycler (proprement, entre deux
    requêtes) que d'être tué en plein milieu de la suivante.
    """
    if not _cpu_lifetime_s or not _cpu_budget_s or _resource is None:
        return False
    try:
        return _cpu_consumed() + _cpu_budget_s + 1 >= _cpu_lifetime_s
    except Exception:
        return False


# Capturé par FilesystemGuard.__init__ AVANT install() — ne pas garder de
# référence globale : `__main__.builtins_open` serait un open() non patché
# accessible à tout import de __main__ / xcore.kernel.sandbox.worker.
def _original_builtins_open():
    return _builtins_module.open


def _install_subprocess_guard(block) -> None:
    """
    Bloque la création de subprocess quel que soit le chemin emprunté pour
    y accéder — pas seulement via `import` (couche 5 du sandbox).

    Patche directement les objets déjà en mémoire (`subprocess.Popen`,
    `os.fork`/`exec*`/`spawn*`, `asyncio.create_subprocess_*`) plutôt que de
    ne filtrer que les imports par nom : une classe déjà chargée par
    l'interpréteur (ex. `subprocess.Popen`, atteignable sans jamais exécuter
    `import subprocess` via `().__class__.__bases__[0].__subclasses__()`)
    resterait sinon exploitable même avec `subprocess` dans la liste des
    modules interdits. `block(label, *args)` est le callback `_block` de
    `FilesystemGuard._install_impl()` (log + lève `PermissionError`).
    """
    import asyncio as _asyncio
    import subprocess as _subprocess

    def _blocked_spawn(label):
        def _inner(*args, **kwargs):
            block(f"{label}()", args)

        return _inner

    def _blocked_popen_init(self, *args, **kwargs):
        block("subprocess.Popen()", args)

    _subprocess.Popen.__init__ = _blocked_popen_init
    _subprocess.call = _blocked_spawn("subprocess.call")
    _subprocess.run = _blocked_spawn("subprocess.run")
    _subprocess.check_call = _blocked_spawn("subprocess.check_call")
    _subprocess.check_output = _blocked_spawn("subprocess.check_output")

    for _name in (
        "fork",
        "forkpty",
        "system",
        "popen",
        "posix_spawn",
        "posix_spawnp",
        "execl",
        "execle",
        "execlp",
        "execlpe",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "spawnl",
        "spawnle",
        "spawnlp",
        "spawnlpe",
        "spawnv",
        "spawnve",
        "spawnvp",
        "spawnvpe",
    ):
        if hasattr(os, _name):
            setattr(os, _name, _blocked_spawn(f"os.{_name}"))

    async def _blocked_create_subprocess(*args, **kwargs):
        block("asyncio.create_subprocess_exec/_shell()", args)

    _asyncio.create_subprocess_exec = _blocked_create_subprocess
    _asyncio.create_subprocess_shell = _blocked_create_subprocess
    _asyncio.subprocess.create_subprocess_exec = _blocked_create_subprocess
    _asyncio.subprocess.create_subprocess_shell = _blocked_create_subprocess

    # Réseau : `import socket` est interdit, mais le module est DÉJÀ chargé
    # par asyncio — `asyncio.open_connection` / `loop.create_connection`
    # Aboutiraient à un vrai socket. On patche la classe et les helpers DNS
    # sur le module déjà en mémoire (asyncio garde la même référence).
    try:
        import socket as _socket

        def _blocked_socket_init(self, *args, **kwargs):
            block("socket.socket()", args)

        _socket.socket.__init__ = _blocked_socket_init
        for _fname in (
            "create_connection",
            "socketpair",
            "fromfd",
            "fromshare",
            "getaddrinfo",
            "gethostbyname",
            "gethostbyname_ex",
            "gethostbyaddr",
            "getnameinfo",
        ):
            if hasattr(_socket, _fname):
                setattr(_socket, _fname, _blocked_spawn(f"socket.{_fname}"))
    except ImportError:
        pass


class FilesystemGuard:
    """
    Applique la politique filesystem déclarée dans le manifeste.

    allowed_paths : seuls ces chemins (relatifs au plugin_dir) sont accessibles.
    denied_paths  : ces chemins sont explicitement bloqués, même si dans allowed.

    Fonctionne en monkey-patching les builtins open() et pathlib.Path dans
    le sous-processus, de façon à intercepter tout accès fichier du plugin.

    Logique d'évaluation (premier match gagne) :
        1. Si le chemin est dans denied_paths  → BLOQUÉ
        2. Si le chemin est dans allowed_paths → AUTORISÉ
        3. Sinon                               → BLOQUÉ (fail-closed)
    """

    def __init__(
        self,
        plugin_dir: Path,
        allowed_paths: list[str],
        denied_paths: list[str],
    ) -> None:
        self._plugin_dir = plugin_dir.resolve()

        def _resolve_safe(paths, default):
            results = []
            for p in paths or default:
                try:
                    resolved = (self._plugin_dir / p).resolve()
                    if resolved.is_relative_to(self._plugin_dir):
                        results.append(resolved)
                    else:
                        logger.warning(
                            "sandbox path traversal attempt via manifest", path=repr(p)
                        )
                except Exception as e:
                    logger.warning(
                        "sandbox manifest path resolution error",
                        path=repr(p),
                        error=str(e),
                    )
            return results

        self._allowed = _resolve_safe(allowed_paths, ["data/"])
        self._denied = _resolve_safe(denied_paths, ["src/"])
        self._original_open = _original_builtins_open()

    @property
    def _in_guard(self) -> bool:
        return _sandbox_in_guard.get()

    @_in_guard.setter
    def _in_guard(self, value: bool) -> None:
        _sandbox_in_guard.set(value)

    def _resolve(self, path_arg) -> Path:
        """Résout un chemin en absolu depuis le cwd (plugin_dir)."""
        p = Path(path_arg)
        if not p.is_absolute():
            p = Path.cwd() / p
        return p.resolve()

    def is_allowed(self, path_arg) -> bool:
        """Retourne True si le chemin est autorisé selon la policy."""
        try:
            target = self._resolve(path_arg)
        except Exception:
            return False

        for denied in self._denied:
            with contextlib.suppress(ValueError):
                target.relative_to(denied)
                return False
        for allowed in self._allowed:
            with contextlib.suppress(ValueError):
                target.relative_to(allowed)
                return True
        return False

    def install(self) -> None:
        """
        Installe le guard de sécurité sandbox (4 couches).

        FIX : _in_guard=True pendant toute la durée de install() pour que les
        imports internes du framework (importlib, io, inspect…) ne soient pas
        bloqués par le _guarded_import qu'on vient de poser.
        La méthode repasse à False à la fin — à partir de ce moment le code
        plugin s'exécute sous le guard complet.
        """
        self._in_guard = True
        try:
            self._install_impl()
        finally:
            self._in_guard = False

        logger.debug(
            "sandbox filesystem guard installed",
            layers=4,
            allowed=[str(p) for p in self._allowed],
            denied=[str(p) for p in self._denied],
        )

    def _install_impl(self) -> None:
        """
        Corps réel de install() — tous les imports sont faits ICI, avant que
        _guarded_import ne soit posé, pour éviter l'auto-blocage.
        Exécuté avec _in_guard=True (via install()).
        """
        import builtins
        import ctypes as _ctypes
        import importlib as _importlib
        import importlib.util as _importlib_util
        import inspect
        import io
        import traceback as _traceback
        from pathlib import Path as _Path

        guard = self

        # ── Helpers internes ─────────────────────────────────────────────────

        def _block(label: str, *args) -> None:
            """Log + lève PermissionError avec stack trace pour audit."""
            was = guard._in_guard
            guard._in_guard = True
            try:
                stack = "".join(_traceback.format_stack()[:-1])
                logger.warning(
                    f"[sandbox:BLOCKED] {label}\n  args={args!r}\n  stack:\n{stack}"
                )
            finally:
                guard._in_guard = was
            raise PermissionError(f"[sandbox] {label} interdit dans le sandbox")

        # ── Couche 1 : Filesystem ─────────────────────────────────────────────

        def _guarded_op(func, label):
            try:
                sig = inspect.signature(func)
                pnames = {"path", "file", "src", "dst", "target", "name", "self"}
            except (ValueError, TypeError):
                # Builtin C sans signature introspectable (ex: os.chmod, os.stat…)
                # Fallback : on considère le 1er argument positionnel comme le chemin
                sig = None
                pnames = None

            def wrapper(*args, **kwargs):
                if guard._in_guard:
                    return func(*args, **kwargs)

                if sig is not None:
                    try:
                        bound = sig.bind_partial(*args, **kwargs)
                        # apply_defaults() : sans ça, un appel qui compte sur
                        # une valeur par défaut (ex: os.listdir() -> cwd) a un
                        # bound.arguments vide et passait le guard sans aucune
                        # vérification.
                        bound.apply_defaults()
                        paths = [
                            v
                            for k, v in bound.arguments.items()
                            if k in pnames and isinstance(v, (str, os.PathLike))
                        ]
                    except Exception:
                        paths = []
                else:
                    # Fallback builtin : 1er arg positionnel = le chemin
                    paths = (
                        [args[0]]
                        if args and isinstance(args[0], (str, os.PathLike))
                        else []
                    )

                guard._in_guard = True
                try:
                    for p in paths:
                        if not guard.is_allowed(p):
                            _block(f"{label}({p!r})")
                    return func(*args, **kwargs)
                finally:
                    guard._in_guard = False

            return wrapper

        builtins.open = io.open = _guarded_op(builtins.open, "open")
        os.fdopen = lambda *a, **k: _block("os.fdopen()")

        class _GuardedFileIO(io.FileIO):
            def __init__(self, file, *args, **kwargs):
                if not guard._in_guard and isinstance(file, (str, os.PathLike)):
                    if not guard.is_allowed(file):
                        _block(f"io.FileIO('{file}')")
                super().__init__(file, *args, **kwargs)

        io.FileIO = _GuardedFileIO

        for op in [
            "open",
            "remove",
            "unlink",
            "rmdir",
            "mkdir",
            "makedirs",
            "rename",
            "replace",
            "listdir",
            "scandir",
            "stat",
            "lstat",
            "chmod",
            "symlink",
            "link",
        ]:
            if hasattr(os, op):
                setattr(os, op, _guarded_op(getattr(os, op), f"os.{op}"))

        for op in [
            "open",
            "unlink",
            "rmdir",
            "mkdir",
            "rename",
            "replace",
            "stat",
            "lstat",
            "chmod",
            "touch",
            "exists",
            "is_file",
            "is_dir",
            "symlink_to",
            "hardlink_to",
        ]:
            if hasattr(_Path, op):
                setattr(_Path, op, _guarded_op(getattr(_Path, op), f"Path.{op}"))

        # ── Couche 2 : Exécution dynamique ────────────────────────────────────

        _real_import = builtins.__import__
        _real_exec = builtins.exec  # capture BEFORE patching
        _real_eval = builtins.eval
        _real_compile = builtins.compile

        def _guarded_import(name, *args, **kwargs):
            if guard._in_guard:
                return _real_import(name, *args, **kwargs)
            if _is_forbidden(name):
                _block(f"__import__('{name}')", name)
            return _real_import(name, *args, **kwargs)

        def _blocked_exec(code, *args, **kwargs):
            if guard._in_guard:
                return _real_exec(code, *args, **kwargs)
            _block("exec()", type(code).__name__)

        def _blocked_eval(expr, *args, **kwargs):
            if guard._in_guard:
                return _real_eval(expr, *args, **kwargs)
            _block("eval()", type(expr).__name__)

        def _blocked_compile(source, *args, **kwargs):
            if guard._in_guard:
                return _real_compile(source, *args, **kwargs)
            _block("compile()", type(source).__name__)

        def _blocked_input(prompt=None):
            _block("input()")

        builtins.__import__ = _guarded_import
        builtins.exec = _blocked_exec
        builtins.eval = _blocked_eval
        builtins.compile = _blocked_compile
        builtins.input = _blocked_input

        # ── Couche 3 : importlib post-chargement ──────────────────────────────

        _real_import_module = _importlib.import_module
        _real_spec_from_file = _importlib_util.spec_from_file_location
        _real_find_spec = _importlib_util.find_spec

        def _guarded_import_module(name, package=None):
            if guard._in_guard:
                return _real_import_module(name, package)
            if _is_forbidden(name):
                _block(f"importlib.import_module('{name}')", name)
            return _real_import_module(name, package)

        def _guarded_spec_from_file(name, location=None, *args, **kwargs):
            if guard._in_guard:
                return _real_spec_from_file(name, location, *args, **kwargs)
            _block(f"importlib.util.spec_from_file_location('{name}', '{location}')")

        def _guarded_find_spec(name, *args, **kwargs):
            if guard._in_guard:
                return _real_find_spec(name, *args, **kwargs)
            if _is_forbidden(name):
                _block(f"importlib.util.find_spec('{name}')", name)
            return _real_find_spec(name, *args, **kwargs)

        _importlib.import_module = _guarded_import_module
        _importlib_util.spec_from_file_location = _guarded_spec_from_file
        _importlib_util.find_spec = _guarded_find_spec

        # ── Couche 4 : ctypes — blocage complet ───────────────────────────────

        with contextlib.suppress(ImportError):

            def _blocked_ctypes_api(label):
                def _inner(*args, **kwargs):
                    _block(f"ctypes.{label}()", args)

                return _inner

            _ctypes.CDLL = _blocked_ctypes_api("CDLL")
            _ctypes.cdll = _blocked_ctypes_api("cdll")
            _ctypes.PyDLL = _blocked_ctypes_api("PyDLL")
            if sys.platform == "win32":
                _ctypes.WinDLL = _blocked_ctypes_api("WinDLL")
                _ctypes.OleDLL = _blocked_ctypes_api("OleDLL")

            _ctypes.cast = _blocked_ctypes_api("cast")
            _ctypes.memmove = _blocked_ctypes_api("memmove")
            _ctypes.memset = _blocked_ctypes_api("memset")
            _ctypes.string_at = _blocked_ctypes_api("string_at")
            _ctypes.wstring_at = _blocked_ctypes_api("wstring_at")

            with contextlib.suppress(AttributeError):
                _ctypes.pythonapi = _blocked_ctypes_api("pythonapi")
            with contextlib.suppress(AttributeError):
                _ctypes.cdll.LoadLibrary = _blocked_ctypes_api("cdll.LoadLibrary")

        # ── Couche 5 : création de subprocess — blocage des primitives ────────
        # Complète les couches 1-4 : bloquer l'IMPORT d'un module ne suffit pas
        # si la classe/fonction dangereuse est déjà chargée en mémoire par
        # l'interpréteur (ex: `().__class__.__bases__[0].__subclasses__()`
        # retrouve `subprocess.Popen` sans jamais exécuter `import subprocess`)
        # ou si elle vit dans un module légitime qu'on ne peut pas bloquer en
        # entier (`asyncio` sert au worker lui-même pour sa boucle IPC — seules
        # ses fonctions de spawn de subprocess sont dangereuses).
        _install_subprocess_guard(_block)

    def uninstall(self) -> None:
        """Restaure les builtins originaux (utile pour les tests)."""
        import builtins

        builtins.open = self._original_open


# ─────────────────────────────────────────────────────────────────────────────
#  Chargement du plugin — namespace isolé, sans sys.path global
# ─────────────────────────────────────────────────────────────────────────────


class _PluginImportHook:
    """
    Import hook (sys.meta_path) qui intercepte tous les imports d'un plugin
    et les résout EXCLUSIVEMENT depuis son propre src_dir.
    """

    def __init__(self, uid: str, src_dir: Path) -> None:
        self._uid = uid
        self._src_dir = src_dir
        self._pkg_prefix = f"xcore_plugin_{uid}"

    def find_module(self, fullname: str, path=None):
        return self if self._owns(fullname) else None

    def find_spec(self, fullname: str, path, target=None):
        if not self._owns(fullname):
            return None
        relative = fullname[len(self._pkg_prefix) + 1 :]
        return self._spec_for(fullname, relative)

    def _owns(self, fullname: str) -> bool:
        return fullname == self._pkg_prefix or fullname.startswith(
            f"{self._pkg_prefix}."
        )

    def _spec_for(self, fullname: str, relative: str):
        if not relative:
            if spec := importlib.util.spec_from_file_location(
                fullname,
                origin=None,
                submodule_search_locations=[str(self._src_dir)],
            ):
                return spec

        parts = relative.split(".")
        base = self._src_dir.joinpath(*parts)

        init = base / "__init__.py"
        if init.exists():
            return importlib.util.spec_from_file_location(
                fullname,
                location=str(init),
                submodule_search_locations=[str(base)],
            )

        module_file = base.with_suffix(".py")
        if module_file.exists():
            return importlib.util.spec_from_file_location(
                fullname,
                location=str(module_file),
            )

        return None

    def load_module(self, fullname: str):
        if fullname in sys.modules:
            return sys.modules[fullname]
        relative = (
            fullname[len(self._pkg_prefix) + 1 :]
            if fullname != self._pkg_prefix
            else ""
        )
        spec = self._spec_for(fullname, relative)
        if spec is None:
            raise ImportError(f"Module introuvable : {fullname}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[fullname] = module
        if spec.loader:
            spec.loader.exec_module(module)
        return module

    def install(self) -> None:
        if self not in sys.meta_path:
            sys.meta_path.insert(0, self)
        if self._pkg_prefix not in sys.modules:
            root = importlib.util.module_from_spec(
                importlib.machinery.ModuleSpec(
                    self._pkg_prefix,
                    loader=None,
                    is_package=True,
                )
            )
            root.__path__ = [str(self._src_dir)]
            root.__package__ = self._pkg_prefix
            sys.modules[self._pkg_prefix] = root
        logger.debug("import hook installed", uid=self._uid, src=str(self._src_dir))

    def uninstall(self) -> None:
        if self in sys.meta_path:
            sys.meta_path.remove(self)
        to_remove = [
            k
            for k in sys.modules
            if k == self._pkg_prefix or k.startswith(f"{self._pkg_prefix}.")
        ]
        for key in to_remove:
            del sys.modules[key]
        logger.debug(
            "import hook removed", uid=self._uid, purged_modules=len(to_remove)
        )


def _load_plugin(plugin_dir: Path, manifest: "_PluginManifest"):
    import hashlib

    entry = (plugin_dir / manifest.entry_point).resolve()
    if not entry.exists():
        raise FileNotFoundError(
            f"Entry point introuvable : {entry}  "
            f"(entry_point={manifest.entry_point!r} dans plugin.yaml)"
        )

    src_dir = entry.parent
    uid = hashlib.sha256(str(plugin_dir.resolve()).encode()).hexdigest()[:12]
    pkg_name = f"xcore_plugin_{uid}"
    main_module_name = f"{pkg_name}.{entry.stem}"

    hook = _PluginImportHook(uid, src_dir)
    hook.install()

    try:
        spec = importlib.util.spec_from_file_location(
            main_module_name,
            location=str(entry),
            submodule_search_locations=[str(src_dir)],
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Impossible de construire le spec pour {entry}")

        module = importlib.util.module_from_spec(spec)
        module.__package__ = pkg_name
        module.__name__ = main_module_name

        sys.modules[main_module_name] = module
        spec.loader.exec_module(module)

    except Exception:
        hook.uninstall()
        raise

    if not hasattr(module, "Plugin"):
        hook.uninstall()
        raise AttributeError(f"Classe Plugin() manquante dans {entry}")

    instance = module.Plugin()
    instance._import_hook = hook

    logger.info(
        "plugin loaded in sandbox",
        plugin=plugin_dir.name,
        entry=manifest.entry_point,
        namespace=pkg_name,
    )
    return instance


@dataclass
class _PluginManifest:
    entry_point: str = "src/main.py"
    allowed_paths: list = field(default_factory=lambda: ["data/"])
    denied_paths: list = field(default_factory=lambda: ["src/"])
    configuration: dict = field(default_factory=dict)


def _load_manifest(plugin_dir: Path) -> _PluginManifest:
    manifest = _PluginManifest()

    for fname in ("plugin.yaml", "plugin.json"):
        manifest_path = plugin_dir / fname
        if not manifest_path.exists():
            continue
        try:
            return _parse_manifest_file(fname, manifest_path, manifest)
        except Exception as e:
            logger.warning("cannot read manifest file", file=fname, error=str(e))

    logger.warning("no manifest found, using defaults", plugin_dir=str(plugin_dir))
    return manifest


def _parse_manifest_file(fname, manifest_path, manifest: _PluginManifest):
    if fname.endswith(".yaml"):
        yamlio = _leaf("xcore.kernel.yamlio")

        with open(manifest_path, encoding="utf-8") as f:
            raw = yamlio.safe_load(f) or {}
    else:
        import json as _json

        with open(manifest_path, encoding="utf-8") as f:
            raw = _json.load(f)

    if ep := raw.get("entry_point"):
        manifest.entry_point = ep.strip()

    fs = raw.get("filesystem", {})
    if ap := fs.get("allowed_paths"):
        manifest.allowed_paths = ap
    if dp := fs.get("denied_paths"):
        manifest.denied_paths = dp

    if cp := raw.get("configuration", {}):
        manifest.configuration = cp

    logger.debug(
        "manifest loaded",
        entry_point=manifest.entry_point,
        allowed=manifest.allowed_paths,
        denied=manifest.denied_paths,
    )
    return manifest


# ─────────────────────────────────────────────────────────────────────────────
#  Utilitaires IPC
# ─────────────────────────────────────────────────────────────────────────────


def _stamp_ipc(response: dict, ipc_id, ipc_token) -> None:
    """Écho ipc_id/ipc_token sur la réponse — le kernel ne accepte que la
    réponse de la requête en cours, ignorant les lignes forgées écrites
    directement sur fd 1 par du code plugin. Les valeurs sont écrasées
    ici pour qu'un plugin ne puisse pas les fournir via son résultat."""
    response["ipc_id"] = ipc_id
    response["ipc_token"] = ipc_token


def _send(transport, data: dict) -> None:
    # Une réponse non sérialisable (plugin retournant un objet exotique)
    # ou un transport fermé ne doit pas tuer la boucle du worker.
    try:
        line = json.dumps(data) + "\n"
    except (TypeError, ValueError, RecursionError):
        # La réponse de repli garde l'ipc_id et le jeton de la requête. Sans
        # eux le kernel la prenait pour une ligne parasite : l'appelant
        # attendait tout son délai (30 s par défaut) puis le worker était
        # recyclé, pour un simple `set` ou `datetime` dans le résultat.
        line = (
            json.dumps(
                {
                    "status": "error",
                    "msg": "réponse non sérialisable",
                    "code": "serialization_error",
                    "ipc_id": data.get("ipc_id"),
                    "ipc_token": data.get("ipc_token"),
                }
            )
            + "\n"
        )
    try:
        transport.write(line.encode("utf-8"))
    except Exception as e:
        logger.debug("ipc send failed", error=str(e))


def _trace_id_from_carrier(carrier: dict | None) -> str | None:
    """
    Extrait le trace_id d'un carrier W3C traceparent transmis par le Core via
    l'enveloppe IPC. Parsing manuel — le SDK OpenTelemetry n'est pas dans la
    whitelist d'imports du sandbox (ASTScanner), donc pas importable ici.
    Format : "{version}-{trace_id}-{parent_id}-{flags}".
    """
    if not carrier:
        return None
    traceparent = carrier.get("traceparent")
    if not traceparent:
        return None
    parts = traceparent.split("-")
    return parts[1] if len(parts) == 4 else None


# ─────────────────────────────────────────────────────────────────────────────
#  Serveur IPC du worker
# ─────────────────────────────────────────────────────────────────────────────

# Repli de la limite d'une ligne IPC quand le worker est lancé hors de
# `SandboxProcessManager._spawn` (tests, exécution manuelle). Doit rester égal à
# `ipc.STREAM_READER_LIMIT`, que ce module feuille ne peut pas importer.
_DEFAULT_IPC_LIMIT = 512 * 1024 + 4096

# `raw_decode` d'un décodeur gardé plutôt que `json.loads` : même analyse, sans
# les deux passes de regex sur les blancs que `loads` fait autour du document
# (mesuré : 1,45 µs → 0,94 µs par requête). Référence prise à l'import.
_decode_json = json.JSONDecoder().raw_decode

# Temps laissé au kernel, à l'arrêt du worker, pour lire les réponses déjà
# écrites (voir `_IPCServer._flush`).
_FLUSH_TIMEOUT_S = 2.0


def _ipc_limit() -> int:
    """
    Taille maximale d'une ligne de requête, transmise par le kernel.

    La valeur vient de `ipc.STREAM_READER_LIMIT` via l'environnement : ce module
    est une FEUILLE et ne peut pas importer `ipc.py` (garde
    `test_sandbox_worker_imports.py`). `_SANDBOX_*` est filtré de `manifest.env`,
    un plugin ne peut donc pas la forcer.

    Historique : le lecteur stdin était resté au défaut asyncio de 64 Kio alors
    que le canal annonce 512 Kio — toute requête ≥ 64 Kio était écartée sans
    réponse et l'appelant attendait tout son `timeout_seconds`.
    """
    try:
        limit = int(os.environ.get("_SANDBOX_MAX_IPC_BYTES", "0"))
    except ValueError:
        limit = 0
    return limit if limit > 0 else _DEFAULT_IPC_LIMIT


class _StdoutProtocol(asyncio.BaseProtocol):
    def connection_made(self, transport):
        pass

    def connection_lost(self, exc):
        pass


class _IPCServer(asyncio.Protocol):
    """
    Sert les requêtes IPC lues sur stdin.

    Chaque requête est servie depuis `data_received`, au moment où le pipe la
    livre. Avant, une boucle `await reader.readline()` lisait un `StreamReader` :
    chaque requête traversait le tampon du lecteur, réveillait un futur, puis
    attendait un tour de boucle d'événements de plus avant d'être servie.
    Mesuré sur un aller-retour série : 37 µs de transport avec le lecteur en
    flux, 20 µs en servant depuis la lecture.

    Un handler = une tâche, démarrée immédiatement (`eager_start`). Le serveur
    reste donc disponible pendant qu'un handler attend (I/O, sleep), ce qui
    permet
      - de répondre aux `ping` de la sonde de santé pendant un appel long —
        sinon la sonde attendrait derrière l'appel, expirerait, et le kernel
        recyclerait le worker en plein appel ;
      - d'exécuter plusieurs handlers de front quand le kernel l'autorise
        (`resources.max_concurrency`, 1 par défaut : le kernel n'envoie alors la
        requête suivante qu'après la réponse à la précédente).
    Le nombre de handlers simultanés est borné par le KERNEL, pas ici.
    """

    def __init__(self, plugin, loop: asyncio.AbstractEventLoop, limit: int) -> None:
        self._plugin = plugin
        self._loop = loop
        self._limit = limit
        self._out = None  # transport stdout, posé par `attach_output`
        self._in = None  # transport stdin
        # Début d'une ligne dont la fin n'est pas encore arrivée. Ne contient
        # jamais de fin de ligne.
        self._partial = bytearray()
        # Vrai tant qu'on écarte la suite d'une ligne trop longue.
        self._skipping = False
        self._in_flight: set[asyncio.Task] = set()
        self._stopping = False
        # (ipc_id, ipc_token) de la requête `shutdown`, à qui répondre une fois
        # les handlers en cours terminés.
        self._shutdown: tuple | None = None
        # Vrai quand le worker demande à être recyclé (plafond de CPU cumulé).
        self.recycle = False
        # Résolu à la fin du service : EOF, `shutdown` ou recyclage.
        self.stopped: asyncio.Future = loop.create_future()

    def attach_output(self, transport) -> None:
        self._out = transport

    # ── Protocole asyncio ────────────────────────────────────

    def connection_made(self, transport) -> None:
        self._in = transport

    def eof_received(self):
        self._stop()
        return False

    def connection_lost(self, exc) -> None:
        self._stop()

    def data_received(self, data: bytes) -> None:
        if self._stopping:
            return
        start = 0
        if self._skipping:
            # Suite d'une ligne trop longue : écartée jusqu'à sa fin.
            newline = data.find(b"\n")
            if newline < 0:
                return
            self._skipping = False
            start = newline + 1

        partial = self._partial
        end = len(data)
        while start < end:
            newline = data.find(b"\n", start)
            if newline < 0:
                # Ligne incomplète : on garde le début, la suite arrivera.
                partial += data[start:] if start else data
                if len(partial) > self._limit:
                    self._skip_long_line(len(partial))
                return
            if partial:
                partial += data[start : newline + 1]
                line = bytes(partial)
                partial.clear()
            elif start == 0 and newline == end - 1:
                line = data  # cas courant : une lecture, une requête
            else:
                line = data[start : newline + 1]
            start = newline + 1
            try:
                self._on_line(line)
            except Exception:
                # Jamais une requête qui fait tomber la lecture en silence : les
                # suivantes du même bloc seraient perdues avec elle.
                logger.exception("ipc request dropped")
            if self._stopping:
                # `shutdown` ou recyclage : une requête déjà reçue n'est pas
                # servie — le kernel voit la fin du worker et le relance.
                return

    # ── Requêtes ─────────────────────────────────────────────

    def _skip_long_line(self, size: int) -> None:
        """
        Ligne plus longue que la limite du canal : écartée, sans tuer le worker
        (et donc sans faire échouer les requêtes en cours ou à venir).

        Défense en profondeur depuis que `IPCChannel._send_recv` refuse la
        requête avant écriture : un appelant légitime n'arrive plus ici. Y
        arriver signifie une écriture directe sur le stdin du worker ou une
        limite désaccordée entre les deux côtés du canal. Impossible de
        répondre : la ligne n'est pas désérialisée, son ipc_id est inconnu et
        aucune réponse ne serait acceptée.
        """
        logger.warning("ipc line too long, skipped", size=size, limit=self._limit)
        self._partial.clear()
        self._skipping = True

    def _reply(self, response: dict, ipc_id, ipc_token) -> None:
        _stamp_ipc(response, ipc_id, ipc_token)
        _send(self._out, response)

    def _on_line(self, line: bytes) -> None:
        # `line` porte sa fin de ligne.
        if len(line) - 1 > self._limit:
            logger.warning(
                "ipc line too long, skipped", size=len(line) - 1, limit=self._limit
            )
            return

        raw = line.decode("utf-8", errors="replace")
        try:
            # Cas courant : exactement un document JSON, puis la fin de ligne.
            msg, end = _decode_json(raw)
        except (ValueError, RecursionError):
            end = -2  # jamais égal à `len(raw) - 1`, même pour une ligne vide
        if end != len(raw) - 1:
            # Chemin froid : ligne vide, entourée de blancs, ou invalide.
            raw = raw.strip()
            if not raw:
                return
            try:
                msg = json.loads(raw)
            except (ValueError, RecursionError) as e:
                # RecursionError : document trop imbriqué pour être analysé.
                self._reply(
                    {
                        "status": "error",
                        "msg": f"JSON invalide : {e}",
                        "code": "json_error",
                    },
                    None,
                    None,
                )
                return

        try:
            action = msg.get("action", "")
            payload = msg.get("payload", {})
            trace_id = _trace_id_from_carrier(msg.get("trace_context"))
            ipc_id = msg.get("ipc_id")
            ipc_token = msg.get("ipc_token")
        except Exception as e:
            # JSON valide mais pas un objet (liste, nombre…) : réponse d'erreur
            # sans identifiant à renvoyer.
            self._reply(
                {"status": "error", "msg": str(e), "code": "handler_error"},
                None,
                None,
            )
            return

        if action == "ping":
            self._reply({"status": "ok", "pong": True}, ipc_id, ipc_token)
            return

        if action == "shutdown":
            # La réponse part de `finish()`, après celles des handlers en cours.
            self._shutdown = (ipc_id, ipc_token)
            self._stop()
            return

        # Démarrage IMMÉDIAT (`eager_start`) : le handler s'exécute tout de suite
        # jusqu'à son premier `await` bloquant. S'il termine sans jamais
        # attendre, la réponse est déjà partie et aucune tâche n'est planifiée.
        task = asyncio.Task(
            self._serve(action, payload, trace_id, ipc_id, ipc_token),
            loop=self._loop,
            eager_start=True,
        )
        if not task.done():
            self._in_flight.add(task)
            task.add_done_callback(self._in_flight.discard)

    async def _serve(self, action: str, payload, trace_id, ipc_id, ipc_token) -> None:
        response: dict
        try:
            # Budget CPU réarmé à chaque démarrage de handler. Avec plusieurs
            # handlers de front il borne le CPU consommé depuis le DERNIER
            # démarrage, plus par requête ; un handler qui monopolise le CPU
            # bloque la boucle, donc aucun autre ne démarre pour le réarmer.
            _arm_cpu_budget()
            result = await self._plugin.handle(action, payload)
            # Toujours un dict NEUF et ordinaire : la réponse reçoit ensuite
            # l'ipc_id et le jeton du canal, que le plugin ne doit jamais voir.
            # Estampiller son propre objet les lui livrait — il lui suffisait
            # d'en garder la référence, ou de retourner une sous-classe de dict.
            response = (
                dict(result)
                if isinstance(result, dict)
                else {"status": "ok", "result": result}
            )
        except PermissionError as e:
            logger.error("sandbox filesystem violation", error=str(e))
            response = {
                "status": "error",
                "msg": str(e),
                "code": "filesystem_denied",
            }
        except Exception as e:
            logger.exception("handler error", action=action, trace_id=trace_id)
            response = {"status": "error", "msg": str(e), "code": "handler_error"}

        self._reply(response, ipc_id, ipc_token)

        if not self.recycle and _needs_recycle():
            logger.info(
                "cpu ceiling nearly reached, recycling worker",
                consumed_s=round(_cpu_consumed(), 1),
                lifetime_s=_cpu_lifetime_s,
            )
            # Plus aucune requête n'est servie : les handlers déjà en cours
            # terminent et répondent, puis le worker sort avec RECYCLE_EXIT_CODE.
            self.recycle = True
            self._stop()

    # ── Arrêt ────────────────────────────────────────────────

    def _stop(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        # Ce qui reste dans le pipe y reste, comme quand plus personne ne lisait.
        if self._in is not None:
            with contextlib.suppress(Exception):
                self._in.pause_reading()
        if not self.stopped.done():
            self.stopped.set_result(None)

    async def finish(self) -> None:
        """
        Fin de service (EOF, `shutdown` ou recyclage) : les handlers encore en
        cours terminent et envoient leur réponse, puis `shutdown` reçoit la sienne.
        """
        if self._in_flight:
            await asyncio.gather(*self._in_flight, return_exceptions=True)
        if self._shutdown is not None:
            self._reply({"status": "ok", "msg": "shutdown"}, *self._shutdown)
        await self._flush()

    async def _flush(self) -> None:
        """
        Attend que les réponses déjà écrites soient parties.

        Au-delà de la capacité du pipe, la fin d'une grosse réponse attend dans
        le tampon du transport que le kernel lise. Sortir tout de suite la
        tronquait : l'appelant recevait « EOF » pour un handler qui avait
        pourtant terminé (systématique à 400 Kio). Borné : si le kernel ne lit
        plus, le worker sort quand même.
        """
        out = self._out
        if out is None:
            return
        deadline = self._loop.time() + _FLUSH_TIMEOUT_S
        while out.get_write_buffer_size() and self._loop.time() < deadline:
            await asyncio.sleep(0.002)


async def _run(plugin_dir: Path) -> bool:
    """Boucle du worker. Retourne True si le worker demande à être recyclé."""
    # 1. Lecture du manifeste
    manifest = _load_manifest(plugin_dir)

    # 2. Installation du guard filesystem.
    # install() gère _in_guard=True pendant sa propre exécution via _install_impl(),
    # puis repasse à False — le guard est actif pour le code plugin dès la sortie.
    guard = FilesystemGuard(plugin_dir, manifest.allowed_paths, manifest.denied_paths)
    guard.install()

    # 3. Chargement du plugin.
    # FIX : _load_plugin() et _PluginImportHook._spec_for() appellent
    # importlib.util.spec_from_file_location (remplacé par la Couche 3).
    # Ce sont des appels framework → on passe en mode bypass le temps du chargement.
    guard._in_guard = True
    try:
        plugin = _load_plugin(plugin_dir, manifest)
    finally:
        guard._in_guard = False  # à partir d'ici : code plugin, restrictions actives

    plugin._config = manifest.configuration
    if hasattr(plugin, "on_load"):
        await plugin.on_load()

    # 4. Service. La sortie est branchée AVANT l'entrée : dès que stdin est
    # connecté, une requête déjà présente dans le pipe est servie.
    loop = asyncio.get_running_loop()
    server = _IPCServer(plugin, loop, _ipc_limit())
    transport, _ = await loop.connect_write_pipe(_StdoutProtocol, sys.stdout)
    server.attach_output(transport)
    await loop.connect_read_pipe(lambda: server, sys.stdin)

    logger.info("sandbox worker ready, listening on stdin")

    await server.stopped
    await server.finish()

    if hasattr(plugin, "on_unload"):
        try:
            await plugin.on_unload()
        except Exception as e:
            logger.debug("plugin on_unload failed", error=str(e))

    if hasattr(plugin, "_import_hook"):
        plugin._import_hook.uninstall()

    logger.info("sandbox worker stopped")
    return server.recycle


# ─────────────────────────────────────────────────────────────────────────────
#  Point d'entrée
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(1)

    _apply_resource_limits()

    plugin_dir = Path(sys.argv[1]).resolve()
    if not plugin_dir.is_dir():
        sys.exit(1)

    try:
        if asyncio.run(_run(plugin_dir)):
            sys.exit(RECYCLE_EXIT_CODE)
    except KeyboardInterrupt:
        pass
    except Exception as e:
        sys.stderr.write(f"FATAL: {e}\n")
        sys.exit(1)
