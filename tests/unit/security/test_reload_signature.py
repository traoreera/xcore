"""`strict_trusted` : la signature est vérifiée à chaque chargement du code.

Elle ne l'était qu'à l'activation. Le code d'un plugin est pourtant relu sur
disque plus tard — au `reload` d'un plugin trusted, à chaque instance qu'un
plugin ephemeral démarre — et du code modifié après le boot était alors exécuté
sans contrôle, alors qu'un redémarrage l'aurait refusé.
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from xcore import Xcore
from xcore.kernel.runtime.lifecycle import LifecycleManager, LoadError
from xcore.kernel.security import signature
from xcore.kernel.security.signature import sign_plugin
from xcore.kernel.security.validation import ManifestValidator

SIGNING_KEY = b"cle-de-signature-de-test"

SOURCE = """
from xcore import TrustedBase


class Plugin(TrustedBase):
    async def handle(self, action, payload):
        return {"status": "ok", "rev": REV}
"""


def _write_code(plugin_dir: Path, rev: int) -> None:
    # La taille du fichier change avec `rev` : écrit dans la même seconde et à
    # taille égale, Python resservirait le bytecode en cache de la version d'avant.
    source = SOURCE.replace("REV", str(rev)) + "# " + "révision " * rev + "\n"
    (plugin_dir / "src" / "main.py").write_text(source)


def _plugin(tmp_path: Path, name: str, mode: str = "trusted") -> Path:
    plugin_dir = tmp_path / "plugins" / name
    (plugin_dir / "src").mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text(textwrap.dedent(f"""
            name: {name}
            version: 1.0.0
            execution_mode: {mode}
            permissions:
              - resource: "*"
                actions: ["*"]
                effect: allow
            """))
    _write_code(plugin_dir, 1)
    return plugin_dir


def _sign(plugin_dir: Path) -> None:
    manifest = ManifestValidator().load_and_validate(plugin_dir)[0]
    sign_plugin(manifest, SIGNING_KEY)


def _config(tmp_path: Path, strict: bool) -> str:
    cfg = tmp_path / "integration.yaml"
    cfg.write_text(textwrap.dedent(f"""
            plugins:
              directory: {tmp_path / "plugins"}
              secret_key: "{SIGNING_KEY.decode()}"
              strict_trusted: {str(strict).lower()}
            services:
              scheduler:
                enabled: false
            """))
    return str(cfg)


@pytest.fixture
async def booted(tmp_path):
    """Démarre xcore sur le dossier de plugins du test, et l'arrête à la fin."""
    apps = []

    async def boot(strict: bool = True) -> Xcore:
        app = Xcore(config_path=_config(tmp_path, strict))
        await app.boot()
        apps.append(app)
        return app

    yield boot
    for app in apps:
        await app.shutdown()


async def _rev(app: Xcore, name: str):
    return (await app.plugins.call(name, "rev", {})).get("rev")


# ── Reload d'un plugin trusted ──────────────────────────────────────────────


async def test_reload_refuses_code_modified_after_it_was_signed(tmp_path, booted):
    plugin_dir = _plugin(tmp_path, "signed")
    _sign(plugin_dir)
    app = await booted()
    assert await _rev(app, "signed") == 1

    _write_code(plugin_dir, 2)  # modifié sur disque, sans nouvelle signature

    with pytest.raises(LoadError, match="Signature invalide"):
        await app.plugins.reload("signed")
    # L'instance déjà chargée — vérifiée, elle — continue de servir.
    assert await _rev(app, "signed") == 1
    assert app.plugins.status()["plugins"], "le plugin est toujours là"


async def test_reload_refuses_a_plugin_whose_signature_was_removed(tmp_path, booted):
    plugin_dir = _plugin(tmp_path, "signed")
    _sign(plugin_dir)
    app = await booted()

    (plugin_dir / signature.SIG_FILENAME).unlink()

    with pytest.raises(LoadError, match="Signature manquante"):
        await app.plugins.reload("signed")
    assert await _rev(app, "signed") == 1


async def test_reload_accepts_code_that_was_signed_again(tmp_path, booted):
    plugin_dir = _plugin(tmp_path, "signed")
    _sign(plugin_dir)
    app = await booted()

    _write_code(plugin_dir, 2)
    _sign(plugin_dir)
    await app.plugins.reload("signed")

    assert await _rev(app, "signed") == 2


async def test_reload_of_an_untouched_signed_plugin_still_works(tmp_path, booted):
    _sign(_plugin(tmp_path, "signed"))
    app = await booted()

    await app.plugins.reload("signed")

    assert await _rev(app, "signed") == 1


async def test_without_strict_mode_reload_asks_for_no_signature(tmp_path, booted):
    plugin_dir = _plugin(tmp_path, "free")
    app = await booted(strict=False)

    _write_code(plugin_dir, 2)
    await app.plugins.reload("free")

    assert await _rev(app, "free") == 2


async def test_a_modified_plugin_is_refused_at_boot_as_before(tmp_path, booted):
    plugin_dir = _plugin(tmp_path, "signed")
    _sign(plugin_dir)
    _write_code(plugin_dir, 2)

    app = await booted()

    result = await app.plugins.call("signed", "rev", {})
    assert result.get("status") == "error" and "rev" not in result


# ── Instances d'un plugin ephemeral ─────────────────────────────────────────


async def test_an_ephemeral_plugin_never_runs_code_modified_after_signature(
    tmp_path, booted
):
    """
    Chaque instance d'un plugin ephemeral recharge le code depuis le disque :
    sans contrôle à ce moment-là, le code modifié partait en service au premier
    renouvellement du pool, sans même un reload.
    """
    plugin_dir = _plugin(tmp_path, "brief", mode="ephemeral")
    _sign(plugin_dir)
    app = await booted()
    assert await _rev(app, "brief") == 1

    _write_code(plugin_dir, 2)

    seen = []
    for _ in range(12):
        try:
            seen.append(await _rev(app, "brief"))
        except Exception as exc:  # une instance refusée peut aussi lever
            seen.append(type(exc).__name__)

    assert 2 not in seen, seen


# ── La règle, isolée ────────────────────────────────────────────────────────


def _manager(mode: str, strict, tmp_path: Path) -> LifecycleManager:
    manifest = MagicMock()
    manifest.name = "p"
    manifest.plugin_dir = tmp_path
    manifest.execution_mode = SimpleNamespace(value=mode)
    ctx = MagicMock()
    ctx.config = SimpleNamespace(strict_trusted=strict, secret_key=SIGNING_KEY)
    return LifecycleManager(manifest, ctx=ctx)


@pytest.mark.parametrize(
    "mode, strict, verified",
    [
        ("trusted", True, True),
        ("ephemeral", True, True),
        ("trusted", False, False),
        ("ephemeral", False, False),
        ("legacy", True, False),  # comme à l'activation : non signé
        ("sandboxed", True, False),
        (
            "trusted",
            MagicMock(),
            False,
        ),  # contexte de test : jamais strict par accident
        ("trusted", 1, False),
    ],
)
def test_which_loads_are_verified(tmp_path, monkeypatch, mode, strict, verified):
    calls = []
    monkeypatch.setattr(
        signature, "verify_plugin", lambda manifest, key: calls.append(key)
    )

    _manager(mode, strict, tmp_path)._verify_code()

    assert calls == ([SIGNING_KEY] if verified else [])


def test_an_invalid_signature_is_a_load_error(tmp_path):
    with pytest.raises(LoadError, match="Signature manquante"):
        _manager("trusted", True, tmp_path)._verify_code()


async def test_reload_checks_the_signature_before_touching_the_instance(tmp_path):
    manager = _manager("trusted", True, tmp_path)
    manager._do_unload = MagicMock(side_effect=AssertionError("instance touchée"))
    state = manager._sm.state

    with pytest.raises(LoadError):
        await manager.reload()

    assert manager._sm.state == state, "état inchangé : le reload n'a pas commencé"
