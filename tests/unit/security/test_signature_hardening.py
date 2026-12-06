"""Tests for signature hardening: real glob ignores + symlink verification."""

from pathlib import Path

import pytest

from xcore.kernel.security.signature import SignatureError, sign_plugin, verify_plugin


class MockManifest:
    def __init__(self, name, version, plugin_dir, entry_point="src/main.py"):
        self.name = name
        self.version = version
        self.plugin_dir = Path(plugin_dir)
        self.entry_point = entry_point


def _plugin(tmp_path: Path) -> tuple[Path, MockManifest]:
    plugin_dir = tmp_path / "plug"
    (plugin_dir / "src").mkdir(parents=True)
    (plugin_dir / "src" / "main.py").write_text("print('ok')")
    return plugin_dir, MockManifest("plug", "1.0.0", plugin_dir)


def test_json_files_are_ignored_by_signature(tmp_path):
    """*.json is a real glob: data files under src/ must not break the signature."""
    plugin_dir, manifest = _plugin(tmp_path)
    data = plugin_dir / "src" / "data.json"
    data.write_text('{"a": 1}')

    sign_plugin(manifest, b"secret")
    data.write_text('{"a": 2}')  # modification must NOT invalidate the signature
    verify_plugin(manifest, b"secret")


def test_symlink_inside_plugin_is_hashed(tmp_path):
    """A symlink whose target lives inside the plugin is covered by the hash."""
    plugin_dir, manifest = _plugin(tmp_path)
    target = plugin_dir / "payload.txt"
    target.write_text("safe")
    (plugin_dir / "src" / "link.py").symlink_to(target)

    sign_plugin(manifest, b"secret")
    verify_plugin(manifest, b"secret")

    target.write_text("tampered")
    with pytest.raises(SignatureError):
        verify_plugin(manifest, b"secret")


def test_symlink_escaping_plugin_is_rejected(tmp_path):
    """A symlink pointing outside the plugin dir must fail signing."""
    plugin_dir, manifest = _plugin(tmp_path)
    outside = tmp_path / "outside.py"
    outside.write_text("evil")
    (plugin_dir / "src" / "link.py").symlink_to(outside)

    with pytest.raises(SignatureError, match="hors du plugin"):
        sign_plugin(manifest, b"secret")
