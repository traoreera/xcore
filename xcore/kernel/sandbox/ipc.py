"""
ipc.py — Canal IPC JSON newline-delimited entre le Core et un subprocess Sandboxed.
Fix #1 v1 intégré : UnboundLocalError sur asyncio.TimeoutError corrigé.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import uuid
from dataclasses import dataclass

from xcore.kernel.observability import get_logger
from xcore.kernel.observability.tracing import inject_trace_context

logger = get_logger("xcore.sandbox.ipc")


class IPCError(Exception):
    pass


class IPCTimeoutError(IPCError):
    pass


class IPCProcessDead(IPCError):
    pass


class IPCMessageTooLarge(IPCError):
    """
    Requête refusée AVANT écriture sur stdin parce qu'elle dépasse la limite du
    canal.

    Volontairement pas un `IPCProcessDead`/`IPCTimeoutError` : rien n'a été
    envoyé, le worker est sain et le canal reste utilisable pour l'appel
    suivant. `SandboxProcessManager.call` ne doit donc pas recycler le worker
    sur cette erreur.
    """


# Taille maximale d'un MESSAGE IPC, dans les deux sens.
#
# Historiquement nommée « output » parce qu'elle ne bornait que les réponses :
# elle borne aussi les requêtes depuis le correctif du plafond silencieux de
# 64 Kio (le worker lisait stdin avec un StreamReader laissé au défaut asyncio,
# donc toute requête ≥ 64 Kio était écartée sans réponse — voir
# `STREAM_READER_LIMIT`).
DEFAULT_MAX_OUTPUT_SIZE = 512 * 1024

# Limite des StreamReader des DEUX côtés du canal (stdout côté kernel dans
# `process_manager._spawn`, stdin côté worker via `_SANDBOX_MAX_IPC_BYTES`).
#
# Doit rester strictement supérieure à DEFAULT_MAX_OUTPUT_SIZE : `readline()`
# lève `ValueError` dès que son tampon dépasse `limit` sans avoir trouvé le
# séparateur, donc sans marge un message de taille pourtant légale serait
# rejeté par le lecteur avant que la limite applicative ne puisse le mesurer.
STREAM_READER_LIMIT = DEFAULT_MAX_OUTPUT_SIZE + 4096

# Nombre maximal de lignes parasites tolérées avant d'abandonner l'appel :
# un plugin peut écrire sur stdout (fd 1) via asyncio.base_events.os — ces
# lignes sont ignorées tant qu'elles ne portent pas l'ipc_id/ipc_token de
# la requête en cours, mais une inondation ne doit pas boucler à l'infini.
MAX_STRAY_LINES = 64


@dataclass
class IPCResponse:
    success: bool
    data: dict
    raw: str = ""


class IPCChannel:
    """Canal IPC thread-safe via asyncio.Lock."""

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        timeout: float = 10.0,
        max_output_size: int = DEFAULT_MAX_OUTPUT_SIZE,
        token: str | None = None,
        max_input_size: int = DEFAULT_MAX_OUTPUT_SIZE,
    ) -> None:
        self._process = process
        self._timeout = timeout
        self._max_output_size = max_output_size
        # Borne des REQUÊTES, distincte de `max_output_size` qui borne les
        # réponses. Les deux sens ont des contraintes différentes — le lecteur
        # stdin du worker d'un côté, le lecteur stdout du kernel de l'autre — et
        # les confondre est exactement ce qui a produit le plafond silencieux de
        # 64 Kio : restreindre la réponse ne doit pas restreindre la requête, ni
        # l'inverse.
        self._max_input_size = max_input_size
        # Secret par worker : le plugin ne peut pas le connaître (il vit dans
        # les variables locales du worker, module __main__ non importable),
        # donc il ne peut pas forger une réponse IPC valide en écrivant sur fd 1.
        self._token = token or secrets.token_hex(16)
        self._lock = asyncio.Lock()

    async def call(self, action: str, payload: dict) -> IPCResponse:
        if self._is_dead():
            raise IPCProcessDead("Subprocess mort")
        async with self._lock:
            return await self._send_recv(action, payload)

    async def _send_recv(self, action: str, payload: dict) -> IPCResponse:
        trace_context: dict[str, str] = {}
        inject_trace_context(trace_context)
        req_id = uuid.uuid4().hex
        line = (
            json.dumps(
                {
                    "action": action,
                    "payload": payload,
                    "trace_context": trace_context,
                    "ipc_id": req_id,
                    "ipc_token": self._token,
                }
            )
            + "\n"
        )
        # Refus AVANT écriture : une ligne plus longue que la limite serait
        # écartée par le `readline()` du worker, qui passerait au message
        # suivant sans jamais répondre — l'appelant attendait alors tout le
        # timeout (30 s par défaut) pour un refus connaissable immédiatement,
        # et le worker était recyclé pour rien.
        encoded = line.encode()
        if len(encoded) > self._max_input_size:
            raise IPCMessageTooLarge(
                f"Requête trop volumineuse ({len(encoded)} octets, "
                f"limite {self._max_input_size})"
            )

        try:
            self._process.stdin.write(encoded)
            await self._process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as e:
            raise IPCProcessDead(f"Écriture stdin impossible : {e}") from e

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout
        stray = 0
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise IPCTimeoutError(f"Pas de réponse dans {self._timeout}s")
            # FIX #1 : chaque bloc except gère sa propre variable, pas de référence croisée
            try:
                raw = await asyncio.wait_for(
                    self._process.stdout.readline(), timeout=remaining
                )
            except asyncio.TimeoutError:
                raise IPCTimeoutError(f"Pas de réponse dans {self._timeout}s") from None
            except Exception as exc:
                raise IPCError(f"Lecture stdout : {exc}") from exc

            if not raw:
                raise IPCProcessDead("EOF inattendu sur stdout")
            if len(raw) > self._max_output_size:
                raise IPCError(f"Réponse trop volumineuse ({len(raw)} octets)")

            raw_str = raw.decode("utf-8", errors="replace").strip()
            try:
                data = json.loads(raw_str)
            except json.JSONDecodeError:
                data = None

            # Seule la réponse écho de CETTE requête est acceptée : les lignes
            # écrites directement sur fd 1 par du code plugin (os.write via
            # asyncio.base_events.os) sont ignorées — elles ne connaissent ni
            # l'ipc_id ni l'ipc_token, qui restent dans les locales du worker.
            if (
                isinstance(data, dict)
                and data.get("ipc_id") == req_id
                and data.get("ipc_token") == self._token
            ):
                return IPCResponse(
                    success=data.get("status") == "ok", data=data, raw=raw_str
                )

            stray += 1
            if stray >= MAX_STRAY_LINES:
                raise IPCError(
                    f"Trop de lignes IPC parasites ({stray}) — "
                    "probable écriture directe sur stdout par le plugin"
                )

    def _is_dead(self) -> bool:
        return self._process.returncode is not None

    async def close(self) -> None:
        try:
            self._process.stdin.close()
            await self._process.stdin.wait_closed()
        except Exception as e:
            logger.debug("ipc channel close error", error=str(e))
