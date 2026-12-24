"""
isolation.py — Isolation des ressources disque et mémoire pour les subprocess Sandboxed.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from ..observability import get_logger
from .codes import RECYCLE_EXIT_CODE  # noqa: F401 - ré-exporté (chemin historique)

logger = get_logger("xcore.sandbox.isolation")


class DiskQuotaExceeded(Exception):
    pass


class DiskWatcher:
    """
    Surveille le quota disque d'un plugin sandboxed.

    La taille de `data/` est MISE EN CACHE : `check()` est appelé avant chaque
    appel IPC, et parcourir le dossier à chaque fois coûtait jusqu'à 60 fois le
    saut IPC lui-même (mesuré : 0,15 ms dossier vide, 1,0 ms avec 200 fichiers,
    8,8 ms avec 2 000) — en bloquant la boucle d'événements du kernel, donc tous
    les plugins, pendant le parcours.

    Conséquence assumée : un dépassement est détecté au plus `refresh_seconds`
    après l'écriture fautive, et non plus à l'appel suivant. La garantie reste
    de même nature — le contrôle a toujours eu lieu AVANT un appel, jamais
    pendant une écriture : ce quota borne la dérive, il n'empêche pas une
    écriture en cours.
    """

    def __init__(
        self, data_dir: Path, max_disk_mb: int, refresh_seconds: float = 1.0
    ) -> None:
        self._data_dir = data_dir
        self._max_bytes = max_disk_mb * 1024 * 1024
        self._max_disk_mb = max_disk_mb
        self._refresh_seconds = refresh_seconds
        self._cached_bytes = 0
        # -inf : la toute première vérification mesure toujours.
        self._measured_at = float("-inf")

    # ── Mesure ───────────────────────────────────────────────

    def current_size_bytes(self) -> int:
        """Taille exacte, mesurée maintenant (parcourt le dossier)."""
        return _tree_size(self._data_dir)

    def current_size_mb(self) -> float:
        return round(self.current_size_bytes() / (1024 * 1024), 3)

    def refresh(self) -> int:
        """
        Mesure le dossier et met le cache à jour. Synchrone et potentiellement
        lent : hors du chemin d'appel, à lancer dans un thread
        (`asyncio.to_thread`) depuis du code asynchrone.
        """
        size = self.current_size_bytes()
        self._cached_bytes = size
        self._measured_at = time.monotonic()
        return size

    @property
    def is_stale(self) -> bool:
        """Vrai si la dernière mesure a plus de `refresh_seconds`."""
        return time.monotonic() - self._measured_at >= self._refresh_seconds

    @property
    def has_quota(self) -> bool:
        return self._max_bytes != 0

    # ── Contrôle ─────────────────────────────────────────────

    def check_cached(self, plugin_name: str) -> None:
        """
        Compare la DERNIÈRE mesure au quota, sans toucher au système de
        fichiers : c'est la forme à utiliser sur le chemin d'appel, le
        rafraîchissement étant fait à part (voir `SandboxProcessManager`).
        """
        if self._max_bytes == 0:
            return
        if self._cached_bytes > self._max_bytes:
            raise DiskQuotaExceeded(
                f"Plugin '{plugin_name}' : quota disque dépassé "
                f"({self._cached_bytes / (1024 * 1024):.1f}MB / "
                f"{self._max_disk_mb}MB max)"
            )

    def check(self, plugin_name: str) -> None:
        """
        Contrôle le quota en rafraîchissant la mesure si elle est périmée.
        Synchrone : parcourt le dossier au plus une fois par `refresh_seconds`.
        """
        if self._max_bytes == 0:
            return
        if self.is_stale:
            self.refresh()
        self.check_cached(plugin_name)

    def stats(self) -> dict:
        used = self.refresh()
        return {
            "used_mb": round(used / (1024 * 1024), 3),
            "max_mb": self._max_disk_mb,
            "used_pct": (
                round(used / self._max_bytes * 100, 1) if self._max_bytes else 0
            ),
            "ok": used <= self._max_bytes if self._max_bytes else True,
        }


def _tree_size(root: Path) -> int:
    """
    Somme des tailles des fichiers sous `root`, sans suivre les liens vers des
    dossiers (comme `rglob`, pour ne pas boucler ni compter hors du dossier).

    `os.scandir` plutôt que `Path.rglob` + `stat` : le type de l'entrée vient
    du parcours lui-même et aucun objet `Path` n'est construit par fichier.
    Un fichier qui disparaît pendant le parcours est simplement ignoré.
    """
    total = 0
    stack = [str(root)]
    while stack:
        try:
            entries = os.scandir(stack.pop())
        except OSError:
            continue  # dossier absent, supprimé entre-temps ou illisible
        with entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    elif entry.is_file():
                        total += entry.stat().st_size
                except OSError:
                    continue
    return total


class MemoryLimiter:
    """Applique RLIMIT_AS dans un subprocess (doit être appelé DANS le subprocess)."""

    @staticmethod
    def apply(max_mb: int) -> None:
        if max_mb <= 0:
            return
        import sys

        if sys.platform == "win32":
            logger.warning("memory limit not supported on Windows")
            return
        try:
            import resource

            limit = max_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        except Exception as e:
            logger.warning("failed to apply memory limit", error=str(e))
