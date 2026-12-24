"""Régression — plafond de taille du canal IPC sandbox, dans les DEUX sens.

Avant le fix : `process_manager._spawn` relevait le StreamReader stdout du
kernel à 512 Kio, mais `worker.py` lisait stdin avec un `asyncio.StreamReader()`
laissé au défaut asyncio de 64 Kio. Toute requête ≥ 64 Kio faisait lever
`readline()`, le worker l'écartait sans répondre, et l'appelant attendait tout
son `timeout_seconds` (30 s) avant IPCTimeoutError + recyclage du worker — pour
une taille pourtant légale au regard de la limite annoncée de 512 Kio.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from xcore.kernel.sandbox import worker
from xcore.kernel.sandbox.ipc import (
    DEFAULT_MAX_OUTPUT_SIZE,
    STREAM_READER_LIMIT,
    IPCChannel,
    IPCError,
    IPCMessageTooLarge,
)
from xcore.kernel.sandbox.isolation import DiskWatcher
from xcore.kernel.sandbox.process_manager import ProcessState, SandboxProcessManager

WORKER = Path(worker.__file__)


# ── Doublure de subprocess pour les tests de canal ──────────────────────────


class _FakeProcess:
    """Process minimal : capture ce qui est écrit, répond en écho."""

    def __init__(self, answer: bool = True) -> None:
        self.returncode = None
        self.written: list[bytes] = []
        self._answer = answer
        self.stdin = MagicMock()
        self.stdin.write = self.written.append
        self.stdin.drain = self._noop
        self.stdout = MagicMock()
        self.stdout.readline = self._readline

    async def _noop(self) -> None:
        return None

    async def _readline(self) -> bytes:
        """Répond à la dernière requête écrite, en échoïant ipc_id/ipc_token."""
        if not self._answer or not self.written:
            raise AssertionError("readline appelé sans requête à répondre")
        req = json.loads(self.written[-1].decode())
        return (
            json.dumps(
                {
                    "status": "ok",
                    "echo_bytes": len(self.written[-1]),
                    "ipc_id": req["ipc_id"],
                    "ipc_token": req["ipc_token"],
                }
            ).encode()
            + b"\n"
        )


def _payload_of_wire_size(target_bytes: int) -> dict:
    """Payload dont l'enveloppe sérialisée pèse ~target_bytes."""
    return {"blob": "x" * target_bytes}


# ── 1. Invariant des limites ────────────────────────────────────────────────


def test_reader_limit_leaves_headroom_above_message_limit():
    """
    `readline()` lève dès que son tampon dépasse `limit` sans séparateur : sans
    marge, un message de taille légale serait rejeté par le lecteur avant que la
    limite applicative ne puisse le mesurer.
    """
    assert STREAM_READER_LIMIT > DEFAULT_MAX_OUTPUT_SIZE


def test_worker_default_matches_stream_reader_limit():
    """
    Le worker duplique la valeur en dur comme repli (module feuille : il ne peut
    pas importer `ipc.py`). Les deux côtés du canal doivent rester accordés —
    c'est précisément leur désaccord qui constituait le bug.
    """
    source = WORKER.read_text()
    assert (
        f"{DEFAULT_MAX_OUTPUT_SIZE // 1024} * 1024 + 4096" in source
        or str(STREAM_READER_LIMIT) in source
    ), "le repli de worker.py a divergé de ipc.STREAM_READER_LIMIT"


# ── 2. Refus côté kernel, avant écriture ────────────────────────────────────


async def test_oversized_request_is_refused_before_any_write():
    """Rien ne part sur stdin : le worker n'a pas à subir une requête illégale."""
    proc = _FakeProcess()
    channel = IPCChannel(proc, timeout=5)

    with pytest.raises(IPCMessageTooLarge):
        await channel.call("echo", _payload_of_wire_size(DEFAULT_MAX_OUTPUT_SIZE + 1))

    assert proc.written == [], "une requête refusée ne doit rien écrire sur stdin"


async def test_request_under_the_limit_is_written_and_answered():
    proc = _FakeProcess()
    channel = IPCChannel(proc, timeout=5)

    resp = await channel.call("echo", _payload_of_wire_size(64 * 1024))

    assert resp.success
    assert len(proc.written) == 1
    assert 64 * 1024 < resp.data["echo_bytes"] <= DEFAULT_MAX_OUTPUT_SIZE


async def test_response_limit_does_not_restrict_requests():
    """
    `max_output_size` borne les RÉPONSES, `max_input_size` les REQUÊTES.

    Confondre les deux sens est précisément l'erreur d'origine : un canal
    configuré avec une petite limite de réponse ne doit pas voir ses requêtes
    bridées pour autant.
    """
    proc = _FakeProcess()
    channel = IPCChannel(proc, timeout=5, max_output_size=10)

    # La requête (~150 octets d'enveloppe) dépasse largement max_output_size=10
    # mais reste sous max_input_size : elle doit partir, et c'est la RÉPONSE qui
    # est ensuite refusée par la limite de sortie.
    with pytest.raises(IPCError, match="Réponse trop volumineuse"):
        await channel.call("ping", {})

    assert len(proc.written) == 1, "la requête aurait dû être écrite"


async def test_channel_still_usable_after_a_refusal():
    """Le refus ne consomme ni le canal ni le worker."""
    proc = _FakeProcess()
    channel = IPCChannel(proc, timeout=5)

    with pytest.raises(IPCMessageTooLarge):
        await channel.call("echo", _payload_of_wire_size(DEFAULT_MAX_OUTPUT_SIZE * 2))

    resp = await channel.call("ping", {})
    assert resp.success


# ── 3. Conversion en erreur applicative, sans recyclage ─────────────────────


async def test_manager_returns_typed_error_and_does_not_recycle():
    """
    Même forme que le quota disque, et surtout PAS de `_handle_crash()` : rien
    n'a été envoyé, le worker est sain.
    """
    mgr = object.__new__(SandboxProcessManager)
    mgr.manifest = MagicMock(name="manifest")
    mgr.manifest.name = "sbx"
    mgr._state = ProcessState.RUNNING
    mgr._disk = DiskWatcher(Path("/nonexistent"), max_disk_mb=0)
    mgr._disk_refresh_task = None
    mgr._channel = IPCChannel(_FakeProcess(), timeout=5)

    crashed = False

    async def _fail_if_called() -> None:
        nonlocal crashed
        crashed = True

    mgr._handle_crash = _fail_if_called

    result = await mgr.call("echo", _payload_of_wire_size(DEFAULT_MAX_OUTPUT_SIZE + 1))

    assert result["status"] == "error"
    assert result["code"] == "ipc_message_too_large"
    assert crashed is False, "une requête refusée ne doit pas recycler le worker"


# ── 4. Bout en bout : vrai worker, vrai pipe ────────────────────────────────


ECHO_PLUGIN = """
class Plugin:
    async def handle(self, action, payload):
        if action == "echo":
            return {"status": "ok", "size": len(payload.get("blob", ""))}
        return {"status": "ok", "pong": True}
"""


def _make_echo_plugin(tmp_path: Path) -> Path:
    plugin_dir = tmp_path / "echo_plugin"
    (plugin_dir / "src").mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text("name: echo_plugin\nversion: 1.0.0\n")
    (plugin_dir / "src" / "main.py").write_text(ECHO_PLUGIN)
    return plugin_dir


async def _spawn_channel(plugin_dir: Path) -> tuple:
    """Spawn worker.py comme le fait `_spawn`, même limite de lecteur."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(WORKER),
        str(plugin_dir),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=str(plugin_dir),
        limit=STREAM_READER_LIMIT,
    )
    return proc, IPCChannel(proc, timeout=20)


@pytest.mark.parametrize("kib", [56, 64, 128, 400])
async def test_worker_answers_requests_above_the_old_64kib_ceiling(tmp_path, kib):
    """
    Cœur du fix : 64 Kio et au-delà ne recevaient AUCUNE réponse, l'appelant
    attendait tout son timeout. Toutes ces tailles sont légales (< 512 Kio).
    """
    plugin_dir = _make_echo_plugin(tmp_path)
    proc, channel = await _spawn_channel(plugin_dir)
    try:
        assert (await channel.call("ping", {})).success

        resp = await asyncio.wait_for(
            channel.call("echo", _payload_of_wire_size(kib * 1024)), timeout=20
        )

        assert resp.success, f"{kib} KiB sans réponse"
        assert resp.data["size"] == kib * 1024
    finally:
        proc.kill()
        await proc.wait()


async def test_worker_channel_survives_an_oversized_refusal(tmp_path):
    """Après un refus côté kernel, le worker répond toujours — pas de recyclage."""
    plugin_dir = _make_echo_plugin(tmp_path)
    proc, channel = await _spawn_channel(plugin_dir)
    try:
        assert (await channel.call("ping", {})).success

        with pytest.raises(IPCMessageTooLarge):
            await channel.call(
                "echo", _payload_of_wire_size(DEFAULT_MAX_OUTPUT_SIZE + 1)
            )

        resp = await asyncio.wait_for(channel.call("ping", {}), timeout=20)
        assert resp.success
        assert proc.returncode is None, "le worker ne doit pas être mort"
    finally:
        proc.kill()
        await proc.wait()
