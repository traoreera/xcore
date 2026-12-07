"""
Tests for xcore.kernel.sandbox.ipc
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from xcore.kernel.sandbox.ipc import (
    IPCChannel,
    IPCError,
    IPCProcessDead,
    IPCTimeoutError,
)


@pytest.fixture
def mock_process():
    process = MagicMock(spec=asyncio.subprocess.Process)
    process.stdin = MagicMock()
    process.stdin.write = MagicMock()
    process.stdin.drain = AsyncMock()
    process.stdin.close = MagicMock()
    process.stdin.wait_closed = AsyncMock()

    process.stdout = MagicMock()
    process.stdout.readline = AsyncMock()

    process.returncode = None
    return process


def _responder(mock_process, response_dict):
    """AsyncMock side_effect : répond en écho ipc_id/ipc_token de la
    dernière requête écrite sur stdin — comme le fait le vrai worker."""

    async def _readline():
        req = json.loads(mock_process.stdin.write.call_args[0][0].decode().strip())
        resp = {
            **response_dict,
            "ipc_id": req["ipc_id"],
            "ipc_token": req["ipc_token"],
        }
        return (json.dumps(resp) + "\n").encode()

    return _readline


@pytest.mark.asyncio
async def test_ipc_call_success(mock_process):
    # Setup
    channel = IPCChannel(mock_process)
    mock_process.stdout.readline.side_effect = _responder(
        mock_process, {"status": "ok", "result": 42}
    )

    # Execute
    resp = await channel.call("test", {"key": "val"})

    # Verify
    assert resp.success is True
    assert resp.data["result"] == 42
    mock_process.stdin.write.assert_called_once()
    mock_process.stdin.drain.assert_called_once()

    # Check payload sent to stdin
    sent_data = json.loads(mock_process.stdin.write.call_args[0][0].decode().strip())
    assert sent_data["action"] == "test"
    assert sent_data["payload"] == {"key": "val"}
    assert sent_data["ipc_id"]
    assert sent_data["ipc_token"] == channel._token


@pytest.mark.asyncio
async def test_ipc_call_timeout(mock_process):
    # Setup
    channel = IPCChannel(mock_process, timeout=0.1)
    mock_process.stdout.readline.side_effect = asyncio.TimeoutError()

    # Execute & Verify
    with pytest.raises(IPCTimeoutError, match="Pas de réponse dans 0.1s"):
        await channel.call("test", {})


@pytest.mark.asyncio
async def test_ipc_process_dead_before_call(mock_process):
    # Setup
    mock_process.returncode = 1
    channel = IPCChannel(mock_process)

    # Execute & Verify
    with pytest.raises(IPCProcessDead, match="Subprocess mort"):
        await channel.call("test", {})


@pytest.mark.asyncio
async def test_ipc_process_dies_during_write(mock_process):
    # Setup
    channel = IPCChannel(mock_process)
    mock_process.stdin.drain.side_effect = BrokenPipeError("Pipe broken")

    # Execute & Verify
    with pytest.raises(IPCProcessDead, match="Écriture stdin impossible"):
        await channel.call("test", {})


@pytest.mark.asyncio
async def test_ipc_unexpected_eof(mock_process):
    # Setup
    channel = IPCChannel(mock_process)
    mock_process.stdout.readline.return_value = b""  # EOF

    # Execute & Verify
    with pytest.raises(IPCProcessDead, match="EOF inattendu sur stdout"):
        await channel.call("test", {})


@pytest.mark.asyncio
async def test_ipc_invalid_json_is_skipped_as_stray(mock_process):
    """Une ligne non-JSON (plugin écrivant sur fd 1) est ignorée, la vraie
    réponse écho arrive ensuite."""
    channel = IPCChannel(mock_process)
    good = _responder(mock_process, {"status": "ok", "result": 7})
    calls = iter([b"not a json\n", None])

    async def _readline():
        item = next(calls)
        if item is None:
            return await good()
        return item

    mock_process.stdout.readline.side_effect = _readline
    resp = await channel.call("test", {})
    assert resp.success is True
    assert resp.data["result"] == 7


@pytest.mark.asyncio
async def test_ipc_forged_response_without_token_is_ignored(mock_process):
    """Une réponse forgée sans ipc_id/ipc_token valide est ignorée."""
    channel = IPCChannel(mock_process)
    good = _responder(mock_process, {"status": "ok", "result": 9})
    calls = iter(
        [
            b'{"status": "ok", "result": "FORGED", "ipc_id": "x", "ipc_token": "y"}\n',
            None,
        ]
    )

    async def _readline():
        item = next(calls)
        if item is None:
            return await good()
        return item

    mock_process.stdout.readline.side_effect = _readline
    resp = await channel.call("test", {})
    assert resp.data["result"] == 9


@pytest.mark.asyncio
async def test_ipc_too_many_stray_lines(mock_process):
    channel = IPCChannel(mock_process, timeout=5.0)

    async def _junk():
        return b"junk line\n"

    mock_process.stdout.readline.side_effect = _junk
    with pytest.raises(IPCError, match="parasites"):
        await channel.call("test", {})


@pytest.mark.asyncio
async def test_ipc_response_too_large(mock_process):
    # Setup
    channel = IPCChannel(mock_process, max_output_size=10)
    mock_process.stdout.readline.return_value = (
        b'{"status": "ok", "very_long_key": "very_long_value"}\n'
    )

    # Execute & Verify
    with pytest.raises(IPCError, match="Réponse trop volumineuse"):
        await channel.call("test", {})


@pytest.mark.asyncio
async def test_ipc_generic_read_error(mock_process):
    # Setup
    channel = IPCChannel(mock_process)
    mock_process.stdout.readline.side_effect = Exception("Read error")

    # Execute & Verify
    with pytest.raises(IPCError, match="Lecture stdout : Read error"):
        await channel.call("test", {})


@pytest.mark.asyncio
async def test_ipc_close(mock_process):
    # Setup
    channel = IPCChannel(mock_process)

    # Execute
    await channel.close()

    # Verify
    mock_process.stdin.close.assert_called_once()
    mock_process.stdin.wait_closed.assert_called_once()


@pytest.mark.asyncio
async def test_ipc_close_error_ignored(mock_process):
    # Setup
    channel = IPCChannel(mock_process)
    mock_process.stdin.close.side_effect = Exception("Close error")

    # Execute & Verify (should not raise)
    await channel.close()
    mock_process.stdin.close.assert_called_once()
