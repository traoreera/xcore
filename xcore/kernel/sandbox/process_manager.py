"""
process_manager.py — Gestionnaire de subprocess Sandboxed.
Fix #2 v1 intégré : _handle_crash() itératif, pas récursif.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import sys
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

from ..observability import get_logger

if TYPE_CHECKING:
    from ..runtime.loader import PluginLoader

from .ipc import (
    STREAM_READER_LIMIT,
    IPCChannel,
    IPCMessageTooLarge,
    IPCProcessDead,
    IPCTimeoutError,
    open_worker_channel,
)
from .isolation import RECYCLE_EXIT_CODE, DiskQuotaExceeded, DiskWatcher

logger = get_logger("xcore.sandbox.process_manager")

# Le worker sandbox formate ses lignes stderr via _TextFormatter (même
# formateur que le process principal, xcore/kernel/observability/logging.py),
# qui aligne le levelname sur 8 caractères -> espaces possibles avant le "]"
# (ex: "[INFO    ]"). On s'en sert pour relayer chaque ligne au bon niveau
# plutôt que de tout logger en warning.
_STDERR_LEVEL_RE = re.compile(r"\[(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s*\]")
_STDERR_LEVEL_METHODS = {
    "DEBUG": "debug",
    "INFO": "info",
    "WARNING": "warning",
    "ERROR": "error",
    "CRITICAL": "critical",
}


class ProcessState(Enum):
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    RESTARTING = "restarting"
    FAILED = "failed"


@dataclass
class SandboxConfig:
    timeout: float = 10.0
    max_restarts: int = 3
    restart_delay: float = 1.0
    startup_timeout: float = 5.0
    # Budget CPU du worker PAR REQUÊTE (secondes) — 0 = illimité.
    max_cpu_seconds: int = 10
    # Plafond de CPU cumulé de la vie d'un worker (secondes), filet noyau
    # infranchissable pour le plugin. Avant de l'atteindre le worker se recycle
    # tout seul (RECYCLE_EXIT_CODE) — relance qui ne compte pas comme un plantage.
    max_cpu_lifetime_seconds: int = 3600
    # Âge maximal (secondes) de la mesure de `data/` utilisée pour le quota
    # disque. Le dossier n'est plus parcouru à chaque appel : voir DiskWatcher.
    disk_refresh_seconds: float = 1.0
    # Si le subprocess a tourné au moins aussi longtemps avant de planter, la
    # séquence de redémarrages repart de zéro : sans ça, un plugin qui plante une
    # fois par semaine finissait FAILED au 3e plantage en 3 semaines.
    restart_reset_after: float = 60.0


class SandboxProcessManager:
    """
    Gère le cycle de vie d'un subprocess plugin Sandboxed.

    Fix #2 v1 : _handle_crash() est entièrement itératif (boucle while)
    et ne s'appelle plus jamais via start() → plus de RecursionError.
    """

    def __init__(
        self,
        manifest,
        ctx: "PluginLoader",
        config: SandboxConfig | None = None,
        log_level: str = "WARNING",
    ) -> None:
        self.manifest = manifest
        self.config = config or SandboxConfig()
        self._process: asyncio.subprocess.Process | None = None
        self._channel: IPCChannel | None = None
        self._state = ProcessState.STOPPED
        self._restarts = 0
        self._started_at: float | None = None
        self._watch_task: asyncio.Task | None = None
        self._health_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._log_level = log_level
        data_dir = manifest.plugin_dir / "data"
        self._ctx = ctx

        self._disk = DiskWatcher(
            data_dir,
            manifest.resources.max_disk_mb,
            refresh_seconds=self.config.disk_refresh_seconds,
        )
        self._disk_refresh_task: asyncio.Task | None = None

    @property
    def state(self) -> ProcessState:
        return self._state

    @property
    def is_available(self) -> bool:
        return self._state == ProcessState.RUNNING

    @property
    def uptime(self) -> float | None:
        return None if self._started_at is None else time.monotonic() - self._started_at

    async def start(self) -> None:
        if self._state == ProcessState.FAILED:
            raise RuntimeError(f"Plugin {self.manifest.name} en état FAILED")
        if self._state == ProcessState.RUNNING:
            return
        self._state = ProcessState.STARTING
        await self._spawn()
        await self._ping_check()
        if self._disk.has_quota:
            # Première mesure avant d'accepter le moindre appel : un plugin déjà
            # hors quota au démarrage est refusé dès son premier appel, comme
            # avant la mise en cache.
            await asyncio.to_thread(self._disk.refresh)
        self._state = ProcessState.RUNNING
        self._started_at = time.monotonic()
        self._restarts = 0
        self._watch_task = asyncio.create_task(
            self._watch_loop(), name=f"watch-{self.manifest.name}"
        )
        self._stderr_task = asyncio.create_task(
            self._stderr_pump(), name=f"stderr-{self.manifest.name}"
        )
        hc = self.manifest.runtime.health_check
        if hc.enabled:
            self._health_task = asyncio.create_task(
                self._health_loop(hc.interval_seconds, hc.timeout_seconds),
                name=f"health-{self.manifest.name}",
            )
        logger.info(
            "subprocess started",
            plugin=self.manifest.name,
            pid=self._process.pid,
        )

        self._ctx._events.emit_sync(
            f"plugin.{self.manifest.name}.services_registered",
            data={
                "plugin": self.manifest.name,
                "is_reload": False,
                "is_sandboxed": True,
                "services": [],
            },
        )

    async def _spawn(self) -> None:

        worker_path = Path(__file__).parent / "worker.py"

        # Toujours l'interpréteur du kernel : un plugin peut shipper
        # venv/bin/python — script arbitraire ou .pth malveillant exécuté au
        # démarrage, hors de tout guard, et venv/ n'est pas couvert par la
        # signature. Les dépendances d'un plugin sandboxé passent par src/
        # et les imports whitelistés, pas par un interpréteur fourni.
        python = sys.executable
        sandbox_home = (self.manifest.plugin_dir / "sandbox").resolve()
        sandbox_home.mkdir(parents=True, exist_ok=True)

        env = {
            "PATH": "/usr/sandbox:/bin",
            "HOME": str(sandbox_home),
            "LANG": "en_US.UTF-8",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
            "_SANDBOX_MAX_MEM_MB": str(self.manifest.resources.max_memory_mb),
            "_SANDBOX_MAX_CPU_SEC": str(self.config.max_cpu_seconds),
            "_SANDBOX_MAX_CPU_LIFETIME_SEC": str(self.config.max_cpu_lifetime_seconds),
            # Limite du StreamReader stdin du worker. Transmise plutôt que
            # dupliquée : `worker.py` est un module feuille et ne peut pas
            # importer `ipc.py` (garde `test_sandbox_worker_imports.py`), donc
            # sans ça les deux côtés du canal divergent silencieusement — ce qui
            # était précisément le bug du plafond de 64 Kio.
            "_SANDBOX_MAX_IPC_BYTES": str(STREAM_READER_LIMIT),
            "LOG_LEVEL": self._log_level,
        }
        # manifest.env : jamais d'override des variables du guard (PATH, HOME,
        # _SANDBOX_*, LOG_LEVEL, PYTHON*) ni des variables de chargement
        # (LD_*/DYLD_* — LD_PRELOAD injecterait du code natif au exec, avant
        # tout guard Python ; PYTHON* redirigerait l'interpréteur).
        for key, value in self.manifest.env.items():
            ku = key.upper()
            if ku in env or ku.startswith(("LD_", "DYLD_", "PYTHON", "_SANDBOX_")):
                logger.warning(
                    "plugin env var filtered",
                    plugin=self.manifest.name,
                    key=key,
                )
                continue
            env[key] = value

        # Le canal lit lui-même stdout (lecture directe) ; stdin et stderr
        # restent ceux du Process.
        self._process, self._channel = await open_worker_channel(
            python,
            str(worker_path),
            str(self.manifest.plugin_dir),
            cwd=str(self.manifest.plugin_dir),
            env=env,
            timeout=self.manifest.resources.timeout_seconds,
            max_concurrency=getattr(self.manifest.resources, "max_concurrency", 1),
        )

    async def _ping_check(self) -> None:
        hc = self.manifest.runtime.health_check
        timeout = max(hc.timeout_seconds, self.config.startup_timeout)
        try:
            resp = await asyncio.wait_for(
                self._channel.call("ping", {}), timeout=timeout
            )
            if not resp.success:
                raise RuntimeError(f"Ping échoué : {resp.data}")
        except asyncio.TimeoutError as e:
            await self._kill()
            raise RuntimeError(f"Pas de réponse au ping dans {timeout}s") from e

    async def call(self, action: str, payload: dict) -> dict:
        if not self.is_available:
            raise RuntimeError(f"Plugin {self.manifest.name} non disponible")
        if self._disk.has_quota:
            # Jamais de parcours de `data/` sur le chemin d'appel : on compare la
            # dernière mesure, et si elle est périmée on la rafraîchit en tâche de
            # fond, dans un thread, sans faire attendre cet appel ni la boucle.
            if self._disk.is_stale:
                self._schedule_disk_refresh()
            try:
                self._disk.check_cached(self.manifest.name)
            except DiskQuotaExceeded as e:
                return {"status": "error", "msg": str(e), "code": "disk_quota"}

        try:
            resp = await self._channel.call(action, payload)
            return resp.data
        except IPCMessageTooLarge as e:
            # Refusé avant toute écriture sur stdin : le worker n'a rien vu, il
            # est sain et le canal reste utilisable. Même forme d'erreur
            # applicative que le quota disque — surtout PAS de _handle_crash().
            logger.warning(
                "ipc request refused: too large",
                plugin=self.manifest.name,
                action=action,
            )
            return {"status": "error", "msg": str(e), "code": "ipc_message_too_large"}
        except (IPCProcessDead, IPCTimeoutError):
            # IPCTimeoutError : le subprocess n'est pas forcément mort, juste
            # bloqué/sans réponse — sans ce catch, il fallait attendre le
            # prochain cycle de _health_loop pour que le recyclage se déclenche.
            # On recycle immédiatement sur le chemin de l'appel en échec plutôt
            # que de laisser un process inutilisable jusqu'au prochain health check.
            await self._handle_crash()
            raise

    def _schedule_disk_refresh(self) -> None:
        """Lance une mesure de `data/` en arrière-plan, une seule à la fois."""
        task = self._disk_refresh_task
        if task is not None and not task.done():
            return
        self._disk_refresh_task = asyncio.create_task(self._refresh_disk())

    async def _refresh_disk(self) -> None:
        try:
            await asyncio.to_thread(self._disk.refresh)
        except Exception as e:
            logger.debug(
                "disk usage refresh failed", plugin=self.manifest.name, error=str(e)
            )

    async def _watch_loop(self) -> None:
        if not self._process:
            return
        code = await self._process.wait()
        if self._state == ProcessState.STOPPED:
            return
        if code == RECYCLE_EXIT_CODE:
            # Le worker a atteint son plafond de CPU cumulé et s'est arrêté de
            # lui-même entre deux requêtes : relance normale, pas un plantage.
            logger.info("subprocess recycled", plugin=self.manifest.name)
            self._restarts = 0
        else:
            logger.warning(
                "subprocess exited", plugin=self.manifest.name, exit_code=code
            )
        await self._handle_crash()

    async def _stderr_pump(self) -> None:
        """
        Draine stderr du subprocess en continu pendant toute sa durée de vie.
        Sans ça, les logs WARNING+ du plugin (niveau lu depuis le pipe) restaient
        bloqués dans le buffer OS et ne remontaient qu'au crash, en tronqué.
        """
        if not self._process or not self._process.stderr:
            return
        stream = self._process.stderr
        while True:
            try:
                line = await stream.readline()
            except ValueError as e:
                # Ligne plus longue que la limite du StreamReader (défaut 64 KiB) :
                # readline() nettoie déjà le buffer interne avant de relever cette
                # ValueError — sans ce catch dédié, le blanket suppress() d'avant
                # tuait la tâche entière pour le reste de la vie du process.
                logger.warning(
                    "subprocess stderr line too long, skipped",
                    plugin=self.manifest.name,
                    error=str(e),
                )
                continue
            except Exception as e:
                logger.error(
                    "subprocess stderr pump stopped unexpectedly",
                    plugin=self.manifest.name,
                    error=str(e),
                )
                return
            if not line:
                return
            try:
                text = line.decode("utf-8", "replace").rstrip()
                if not text:
                    continue
                # Ligne sans bracket [LEVEL] reconnu (traceback brut, print, ou
                # "FATAL: ..." émis directement sur stderr par worker.py) : par
                # défaut en error, comme le faisait l'ancien lecteur au crash —
                # une ligne non structurée est plus probablement un problème
                # qu'un warning bénin.
                match = _STDERR_LEVEL_RE.search(text)
                method_name = _STDERR_LEVEL_METHODS.get(
                    match.group(1) if match else "", "error"
                )
                getattr(logger, method_name)(
                    "subprocess stderr", plugin=self.manifest.name, line=text
                )
            except Exception:
                # Un échec du côté décodage/log (jamais vu en pratique) ne doit
                # pas arrêter le drainage des lignes suivantes.
                continue

    async def _health_loop(self, interval: float, timeout: float) -> None:
        await asyncio.sleep(interval)
        while self._state == ProcessState.RUNNING:
            try:
                resp = await asyncio.wait_for(
                    self._channel.call("ping", {}), timeout=timeout
                )
                if not resp.success:
                    logger.warning("health check degraded", plugin=self.manifest.name)
            except asyncio.TimeoutError:
                logger.error("health check timeout", plugin=self.manifest.name)
                await self._handle_crash()
                return
            except Exception as e:
                logger.error(
                    "health check error", plugin=self.manifest.name, error=str(e)
                )
                await self._handle_crash()
                return
            await asyncio.sleep(interval)

    # FIX #2 v1 : itératif, plus récursif
    async def _handle_crash(self) -> None:
        if self._state in (
            ProcessState.RESTARTING,
            ProcessState.FAILED,
            ProcessState.STOPPED,
        ):
            return  # anti-réentrance

        if (
            self._started_at is not None
            and time.monotonic() - self._started_at >= self.config.restart_reset_after
        ):
            self._restarts = 0
        self._state = ProcessState.RESTARTING

        while self._restarts < self.config.max_restarts:
            self._restarts += 1
            delay = min(self.config.restart_delay * (2 ** (self._restarts - 1)), 60.0)
            logger.info(
                "restarting subprocess",
                plugin=self.manifest.name,
                attempt=self._restarts,
                max_restarts=self.config.max_restarts,
                delay_s=round(delay, 1),
            )
            await asyncio.sleep(delay)

            for task in (self._watch_task, self._health_task, self._stderr_task):
                if task and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            self._watch_task = self._health_task = self._stderr_task = None
            await self._kill()

            try:
                await self._spawn()
                await self._ping_check()
            except Exception as e:
                logger.error("spawn failed", plugin=self.manifest.name, error=str(e))
                continue

            self._state = ProcessState.RUNNING
            self._started_at = time.monotonic()
            self._watch_task = asyncio.create_task(
                self._watch_loop(), name=f"watch-{self.manifest.name}"
            )
            self._stderr_task = asyncio.create_task(
                self._stderr_pump(), name=f"stderr-{self.manifest.name}"
            )
            hc = self.manifest.runtime.health_check
            if hc.enabled:
                self._health_task = asyncio.create_task(
                    self._health_loop(hc.interval_seconds, hc.timeout_seconds),
                    name=f"health-{self.manifest.name}",
                )
            logger.info(
                "subprocess restarted",
                plugin=self.manifest.name,
                attempt=self._restarts,
            )
            return

        self._state = ProcessState.FAILED
        logger.error(
            "subprocess failed permanently",
            plugin=self.manifest.name,
            attempts=self._restarts,
        )

    async def stop(self) -> None:
        self._state = ProcessState.STOPPED
        for task in (
            self._watch_task,
            self._health_task,
            self._stderr_task,
            self._disk_refresh_task,
        ):
            if task and not task.done():
                task.cancel()
        if self._channel:
            await self._channel.close()
        await self._terminate()

    async def _kill(self) -> None:
        """Tue le worker, puis ferme son canal."""
        await self._terminate()
        # Le canal possède le pipe de stdout du worker (lecture directe) : il se
        # ferme avec le process, sinon une relance remplaçait `_channel` en
        # laissant l'ancien descripteur ouvert jusqu'au ramasse-miettes. APRÈS
        # la fin du process, jamais avant : tuer un worker ne doit dépendre de
        # rien qu'il ait à faire lui-même. Les appels encore en cours échouent
        # en `IPCProcessDead`.
        if self._channel is not None:
            await self._channel.close()

    async def _terminate(self) -> None:
        if self._process and self._process.returncode is None:
            try:
                self._process.terminate()
                await asyncio.wait_for(self._process.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                self._process.kill()
            except Exception:
                logger.exception("subprocess kill error", plugin=self.manifest.name)

    def status(self) -> dict:
        return {
            "name": self.manifest.name,
            "mode": "sandboxed",
            "state": self._state.value,
            "pid": self._process.pid if self._process else None,
            "restarts": self._restarts,
            "uptime": round(self.uptime, 1) if self.uptime else None,
            "disk": self._disk.stats(),
        }
