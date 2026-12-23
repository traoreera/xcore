"""Quota disque du sandbox — la mesure de `data/` ne se fait plus sur le chemin d'appel.

Avant : `DiskWatcher.check()` parcourait tout le dossier `data/` du plugin avant
CHAQUE appel IPC, de façon synchrone dans la boucle d'événements du kernel.
Mesuré : 0,15 ms par appel dossier vide, 1,0 ms avec 200 fichiers, 8,8 ms avec
2 000 — jusqu'à 60 fois le coût du saut IPC, et tous les plugins attendaient.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from xcore.kernel.sandbox import isolation
from xcore.kernel.sandbox.ipc import IPCResponse
from xcore.kernel.sandbox.isolation import DiskQuotaExceeded, DiskWatcher, _tree_size
from xcore.kernel.sandbox.process_manager import ProcessState, SandboxProcessManager

MB = 1024 * 1024


# ── Parcours ────────────────────────────────────────────────────────────────


def test_tree_size_matches_the_previous_rglob_walk(tmp_path):
    (tmp_path / "a.bin").write_bytes(b"x" * 100)
    (tmp_path / "sub" / "deep").mkdir(parents=True)
    (tmp_path / "sub" / "b.bin").write_bytes(b"x" * 2000)
    (tmp_path / "sub" / "deep" / "c.bin").write_bytes(b"x" * 30)

    previous = sum(f.stat().st_size for f in tmp_path.rglob("*") if f.is_file())

    assert _tree_size(tmp_path) == previous == 2130


def test_tree_size_does_not_follow_directory_symlinks(tmp_path):
    """Un lien vers un dossier extérieur ne doit ni boucler ni être compté."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "big.bin").write_bytes(b"x" * 5000)
    data = tmp_path / "data"
    data.mkdir()
    (data / "own.bin").write_bytes(b"x" * 10)
    os.symlink(outside, data / "link", target_is_directory=True)
    os.symlink(data, data / "loop", target_is_directory=True)

    assert _tree_size(data) == 10


def test_tree_size_of_a_missing_directory_is_zero(tmp_path):
    assert _tree_size(tmp_path / "absent") == 0


# ── Cache ───────────────────────────────────────────────────────────────────


def test_first_check_always_measures(tmp_path):
    (tmp_path / "f.dat").write_bytes(b"x" * (2 * MB))
    watcher = DiskWatcher(tmp_path, max_disk_mb=1, refresh_seconds=3600)

    with pytest.raises(DiskQuotaExceeded, match="myplugin"):
        watcher.check("myplugin")


def test_check_does_not_walk_the_directory_while_the_measure_is_fresh(
    tmp_path, monkeypatch
):
    watcher = DiskWatcher(tmp_path, max_disk_mb=1, refresh_seconds=3600)
    watcher.check("p")  # première mesure

    walks = 0

    def _counting(root):
        nonlocal walks
        walks += 1
        return 0

    monkeypatch.setattr(isolation, "_tree_size", _counting)
    for _ in range(1000):
        watcher.check("p")

    assert walks == 0


def test_an_overrun_is_seen_once_the_measure_expires(tmp_path):
    watcher = DiskWatcher(tmp_path, max_disk_mb=1, refresh_seconds=3600)
    watcher.check("p")
    (tmp_path / "f.dat").write_bytes(b"x" * (2 * MB))

    watcher.check("p")  # mesure encore fraîche : pas encore vu, délai assumé

    watcher._measured_at = float("-inf")  # la mesure expire
    with pytest.raises(DiskQuotaExceeded):
        watcher.check("p")


def test_check_cached_never_touches_the_filesystem(tmp_path, monkeypatch):
    watcher = DiskWatcher(tmp_path, max_disk_mb=1, refresh_seconds=0)

    def _forbidden(root):
        raise AssertionError("check_cached ne doit pas parcourir le dossier")

    monkeypatch.setattr(isolation, "_tree_size", _forbidden)

    watcher.check_cached("p")  # périmée ou non : aucune mesure ici


def test_recovery_is_seen_after_a_refresh(tmp_path):
    """Une fois le dossier nettoyé, le plugin redevient appelable."""
    big = tmp_path / "f.dat"
    big.write_bytes(b"x" * (2 * MB))
    watcher = DiskWatcher(tmp_path, max_disk_mb=1, refresh_seconds=3600)
    with pytest.raises(DiskQuotaExceeded):
        watcher.check("p")

    big.unlink()
    watcher.refresh()

    watcher.check_cached("p")


def test_stats_reports_a_fresh_measure_and_updates_the_cache(tmp_path):
    watcher = DiskWatcher(tmp_path, max_disk_mb=1, refresh_seconds=3600)
    watcher.check("p")
    (tmp_path / "f.dat").write_bytes(b"x" * (2 * MB))

    stats = watcher.stats()

    assert stats["ok"] is False
    assert stats["used_mb"] == 2.0
    with pytest.raises(DiskQuotaExceeded):
        watcher.check_cached("p")


# ── Chemin d'appel du SandboxProcessManager ─────────────────────────────────


class _Channel:
    async def call(self, action, payload):
        return IPCResponse(success=True, data={"status": "ok"})


def _manager(data_dir: Path, max_disk_mb: int) -> SandboxProcessManager:
    mgr = object.__new__(SandboxProcessManager)
    mgr.manifest = MagicMock()
    mgr.manifest.name = "sbx"
    mgr._state = ProcessState.RUNNING
    mgr._disk = DiskWatcher(data_dir, max_disk_mb, refresh_seconds=3600)
    mgr._disk_refresh_task = None
    mgr._channel = _Channel()
    return mgr


async def test_call_never_walks_the_directory_inline(tmp_path, monkeypatch):
    """Mesure périmée : l'appel répond sans attendre, la mesure part en fond."""
    mgr = _manager(tmp_path, max_disk_mb=1)
    started = asyncio.Event()
    release = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _slow_refresh():
        loop.call_soon_threadsafe(started.set)
        fut = asyncio.run_coroutine_threadsafe(release.wait(), loop)
        fut.result(timeout=10)
        return 0

    monkeypatch.setattr(mgr._disk, "refresh", _slow_refresh)

    result = await asyncio.wait_for(mgr.call("ping", {}), timeout=2)

    assert result == {"status": "ok"}
    await asyncio.wait_for(started.wait(), timeout=2)
    assert not mgr._disk_refresh_task.done(), "la mesure tourne encore, en fond"
    release.set()
    await mgr._disk_refresh_task


async def test_only_one_refresh_runs_at_a_time(tmp_path, monkeypatch):
    mgr = _manager(tmp_path, max_disk_mb=1)
    runs = 0
    release = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _slow_refresh():
        nonlocal runs
        runs += 1
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=10)
        return 0

    monkeypatch.setattr(mgr._disk, "refresh", _slow_refresh)

    for _ in range(50):
        await mgr.call("ping", {})
    release.set()
    await mgr._disk_refresh_task

    assert runs == 1


async def test_call_is_refused_once_the_background_measure_sees_the_overrun(tmp_path):
    mgr = _manager(tmp_path, max_disk_mb=1)
    (tmp_path / "f.dat").write_bytes(b"x" * (2 * MB))

    assert (await mgr.call("ping", {}))["status"] == "ok"  # pas encore mesuré
    await mgr._disk_refresh_task

    refused = await mgr.call("ping", {})
    assert refused["status"] == "error"
    assert refused["code"] == "disk_quota"


async def test_no_quota_means_no_measure_at_all(tmp_path, monkeypatch):
    mgr = _manager(tmp_path, max_disk_mb=0)

    def _forbidden(root):
        raise AssertionError("quota nul : aucun parcours attendu")

    monkeypatch.setattr(isolation, "_tree_size", _forbidden)

    assert (await mgr.call("ping", {}))["status"] == "ok"
    assert mgr._disk_refresh_task is None
