"""Tests for sandbox isolation (DiskWatcher, MemoryLimiter)."""

import pytest
from pathlib import Path

from xcore.kernel.sandbox.isolation import DiskWatcher, DiskQuotaExceeded, MemoryLimiter


class TestDiskWatcher:
    def test_empty_dir_zero_size(self, tmp_path):
        watcher = DiskWatcher(tmp_path, max_disk_mb=10)
        assert watcher.current_size_bytes() == 0
        assert watcher.current_size_mb() == 0.0

    def test_nonexistent_dir_zero_size(self, tmp_path):
        watcher = DiskWatcher(tmp_path / "nonexistent", max_disk_mb=10)
        assert watcher.current_size_bytes() == 0

    def test_size_with_files(self, tmp_path):
        (tmp_path / "file.txt").write_bytes(b"x" * 1024)
        watcher = DiskWatcher(tmp_path, max_disk_mb=10)
        assert watcher.current_size_bytes() == 1024

    def test_check_within_quota(self, tmp_path):
        (tmp_path / "file.txt").write_bytes(b"x" * 100)
        watcher = DiskWatcher(tmp_path, max_disk_mb=10)
        watcher.check("myplugin")  # should not raise

    def test_check_exceeds_quota(self, tmp_path):
        large = b"x" * (2 * 1024 * 1024)  # 2MB
        (tmp_path / "file.dat").write_bytes(large)
        watcher = DiskWatcher(tmp_path, max_disk_mb=1)
        with pytest.raises(DiskQuotaExceeded, match="myplugin"):
            watcher.check("myplugin")

    def test_check_zero_quota_passes(self, tmp_path):
        # 2 Mio suffisent : avec un quota de 0 la taille n'est jamais comparée.
        # Le test écrivait 1 Go, que pytest garde pour ses trois dernières
        # exécutions — 3 Go sur un /tmp en mémoire (tmpfs), jusqu'à le remplir.
        (tmp_path / "file.dat").write_bytes(b"x" * (2 * 1024 * 1024))
        watcher = DiskWatcher(tmp_path, max_disk_mb=0)
        watcher.check("myplugin")  # should not raise — 0 means no limit

    def test_stats(self, tmp_path):
        (tmp_path / "file.txt").write_bytes(b"x" * 1024)
        watcher = DiskWatcher(tmp_path, max_disk_mb=10)
        stats = watcher.stats()
        assert "used_mb" in stats
        assert "max_mb" in stats
        assert "used_pct" in stats
        assert "ok" in stats
        assert stats["ok"] is True

    def test_stats_exceeded(self, tmp_path):
        (tmp_path / "file.dat").write_bytes(b"x" * (2 * 1024 * 1024))
        watcher = DiskWatcher(tmp_path, max_disk_mb=1)
        stats = watcher.stats()
        assert stats["ok"] is False

    def test_stats_no_max(self, tmp_path):
        watcher = DiskWatcher(tmp_path, max_disk_mb=0)
        stats = watcher.stats()
        assert stats["ok"] is True
        assert stats["used_pct"] == 0


class TestMemoryLimiter:
    def test_apply_zero_noop(self):
        MemoryLimiter.apply(0)  # should not raise

    def test_apply_negative_noop(self):
        MemoryLimiter.apply(-1)  # should not raise

    def test_apply_positive(self):
        """
        Vérifie l'appel à setrlimit SANS l'exécuter : RLIMIT_AS est irréversible
        (la limite dure baisse) et s'appliquerait à tout le process pytest — chaque
        thread créé ensuite (TestClient, to_thread…) réserve ~72 Mo d'espace
        d'adressage, et au bout de quelques-uns `can't start new thread`. Les tests
        placés après celui-ci dans la session plantaient selon l'empreinte mémoire
        de l'interpréteur (vu sur Python 3.14).
        """
        import resource
        import sys
        from unittest.mock import patch

        if sys.platform == "win32":
            pytest.skip("Not supported on Windows")
        with patch("resource.setrlimit") as mock_setrlimit:
            MemoryLimiter.apply(512)

        limit = 512 * 1024 * 1024
        mock_setrlimit.assert_called_once_with(resource.RLIMIT_AS, (limit, limit))

    def test_apply_failure_is_logged_not_raised(self):
        import sys
        from unittest.mock import patch

        if sys.platform == "win32":
            pytest.skip("Not supported on Windows")
        with patch("resource.setrlimit", side_effect=ValueError("not allowed")):
            MemoryLimiter.apply(512)  # ne lève pas
