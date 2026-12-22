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


def _as_concurrency(value) -> int:
    """Entier ≥ 1 ; toute autre valeur (absente, invalide, mock) vaut 1."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return 1
    return value


class IPCChannel:
    """
    Canal IPC MULTIPLEXÉ entre le kernel et un worker sandbox.

    Plusieurs requêtes peuvent être en cours sur le même pipe : chacune porte
    un `ipc_id`, le worker répond dans l'ordre où les handlers terminent, et une
    tâche lectrice unique rend chaque réponse à la requête qui l'attend.

    Avant, un verrou sérialisait tout le canal — une requête écrite, puis sa
    réponse lue, puis la suivante. Deux conséquences mesurées :
      - sous concurrence la latence croissait linéairement (×21 pour 50 appels) ;
      - la sonde de santé attendait derrière l'appel en cours : un appel de plus
        de `health_check.timeout_seconds` qui croisait la sonde la faisait
        expirer, et le worker était recyclé en plein appel.

    `max_concurrency` borne les HANDLERS simultanés du plugin (1 par défaut :
    exécution strictement série, comme avant). Les `ping` passent hors quota :
    la sonde de santé mesure si le worker répond, pas si le plugin est occupé.
    """

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        timeout: float = 10.0,
        max_output_size: int = DEFAULT_MAX_OUTPUT_SIZE,
        token: str | None = None,
        max_input_size: int = DEFAULT_MAX_OUTPUT_SIZE,
        max_concurrency: int = 1,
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
        self._slots = asyncio.Semaphore(_as_concurrency(max_concurrency))
        # Requêtes écrites dont la réponse est attendue, par ipc_id.
        self._pending: dict[str, asyncio.Future[IPCResponse]] = {}
        # Qui lit stdout. Une seule lecture à la fois : soit l'appelant lui-même
        # quand il est seul (`_lead`), soit une tâche quand plusieurs requêtes
        # sont en attente (`_read_loop`). `_reading` couvre les deux.
        self._reading = False
        self._reader: asyncio.Task | None = None
        # Lignes parasites depuis la dernière réponse acceptée.
        self._stray = 0

    async def call(self, action: str, payload: dict) -> IPCResponse:
        if self._is_dead():
            raise IPCProcessDead("Subprocess mort")
        if action == "ping":
            return await self._send_recv(action, payload)
        async with self._slots:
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

        future: asyncio.Future[IPCResponse] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = future
        try:
            try:
                self._process.stdin.write(encoded)
                await self._process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as e:
                raise IPCProcessDead(f"Écriture stdin impossible : {e}") from e

            if not self._reading:
                # Personne ne lit : cette requête est seule, elle lit elle-même.
                return await self._lead(req_id, future)

            # Quelqu'un lit déjà pour tout le monde : attendre sa propre réponse.
            try:
                async with asyncio.timeout(self._timeout):
                    return await future
            except TimeoutError:
                raise IPCTimeoutError(f"Pas de réponse dans {self._timeout}s") from None
        finally:
            # Réponse reçue, délai dépassé ou appel annulé : dans tous les cas la
            # requête n'est plus attendue. Une réponse tardive sera reconnue à
            # son jeton et ignorée.
            self._pending.pop(req_id, None)

    # ── Lecture ──────────────────────────────────────────────

    async def _lead(
        self, req_id: str, future: asyncio.Future[IPCResponse]
    ) -> IPCResponse:
        """
        Lit stdout DEPUIS l'appelant jusqu'à sa propre réponse.

        C'est le chemin d'un appel isolé — donc de tout plugin série : aucune
        tâche créée, un seul réveil par réponse, comme avant le multiplexage
        (une tâche lectrice par appel coûtait ~20 % de latence, mesuré). Les
        réponses d'autres requêtes lues au passage sont rendues à leurs
        appelants ; s'il en reste en attente quand celle-ci aboutit ou échoue,
        une tâche lectrice prend le relais.
        """
        self._reading = True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout
        try:
            while not future.done():
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise IPCTimeoutError(f"Pas de réponse dans {self._timeout}s")
                try:
                    raw = await asyncio.wait_for(
                        self._process.stdout.readline(), timeout=remaining
                    )
                except asyncio.TimeoutError:
                    raise IPCTimeoutError(
                        f"Pas de réponse dans {self._timeout}s"
                    ) from None
                except Exception as exc:
                    # Dont la ligne plus longue que la limite du StreamReader.
                    self._fail_all(IPCError(f"Lecture stdout : {exc}"))
                    break
                if not raw:
                    self._fail_all(IPCProcessDead("EOF inattendu sur stdout"))
                    break
                self._on_line(raw)
            return future.result()
        finally:
            self._reading = False
            self._pending.pop(req_id, None)
            if self._pending:
                self._start_reader()

    def _start_reader(self) -> None:
        """Confie la lecture à une tâche : d'autres requêtes attendent encore."""
        self._reading = True
        self._reader = asyncio.create_task(self._read_loop())

    def _fail_all(self, error: IPCError) -> None:
        """Fait échouer toutes les requêtes en attente avec `error`."""
        pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_exception(error)

    async def _read_loop(self) -> None:
        """
        Lit stdout pour toutes les requêtes en attente, puis s'arrête.

        Lancée seulement quand plusieurs requêtes sont en cours (voir `_lead`),
        et jamais permanente : entre deux appels personne ne lit le pipe,
        exactement comme avant — une ligne parasite écrite par le plugin hors de
        tout appel est comptée contre l'appel suivant.
        """
        try:
            while self._pending:
                try:
                    raw = await self._process.stdout.readline()
                except asyncio.TimeoutError:
                    self._fail_all(
                        IPCTimeoutError(f"Pas de réponse dans {self._timeout}s")
                    )
                    return
                except Exception as exc:
                    # Dont la ligne plus longue que la limite du StreamReader.
                    self._fail_all(IPCError(f"Lecture stdout : {exc}"))
                    return

                if not raw:
                    self._fail_all(IPCProcessDead("EOF inattendu sur stdout"))
                    return
                self._on_line(raw)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # jamais une tâche qui meurt en silence
            self._fail_all(IPCError(f"Lecture stdout : {exc}"))
        finally:
            # Sans `await` entre la sortie de boucle et ici : la requête suivante
            # voit `_reading` à faux et lit elle-même.
            self._reading = False

    def _on_line(self, raw: bytes) -> None:
        raw_str = raw.decode("utf-8", errors="replace").strip()
        try:
            data = json.loads(raw_str)
        except ValueError:
            data = None

        # Seule une réponse portant le jeton du worker ET l'ipc_id d'une requête
        # en attente est acceptée : les lignes écrites directement sur fd 1 par
        # du code plugin (os.write via asyncio.base_events.os) ne connaissent ni
        # l'un ni l'autre, ils restent dans les locales du worker.
        authentic = isinstance(data, dict) and data.get("ipc_token") == self._token
        ipc_id = data.get("ipc_id") if authentic else None
        future = self._pending.get(ipc_id) if isinstance(ipc_id, str) else None

        if len(raw) > self._max_output_size:
            error = IPCError(f"Réponse trop volumineuse ({len(raw)} octets)")
            if future is not None:
                del self._pending[ipc_id]
                if not future.done():
                    future.set_exception(error)
            elif not authentic:
                # Impossible de dire à quelle requête elle répondait.
                self._fail_all(error)
            return

        if future is not None:
            self._stray = 0
            del self._pending[ipc_id]
            if not future.done():
                future.set_result(
                    IPCResponse(
                        success=data.get("status") == "ok", data=data, raw=raw_str
                    )
                )
            return

        if authentic:
            # Réponse d'une requête abandonnée (délai dépassé, appel annulé) :
            # authentique mais plus attendue. Ce n'est pas une ligne parasite.
            return

        self._stray += 1
        if self._stray >= MAX_STRAY_LINES:
            count, self._stray = self._stray, 0
            self._fail_all(
                IPCError(
                    f"Trop de lignes IPC parasites ({count}) — "
                    "probable écriture directe sur stdout par le plugin"
                )
            )

    def _is_dead(self) -> bool:
        return self._process.returncode is not None

    async def close(self) -> None:
        if self._reader is not None and not self._reader.done():
            self._reader.cancel()
            # Une tâche annulée avant d'avoir démarré n'exécute pas son `finally`.
            self._reading = False
        self._fail_all(IPCProcessDead("Canal IPC fermé"))
        try:
            self._process.stdin.close()
            await self._process.stdin.wait_closed()
        except Exception as e:
            logger.debug("ipc channel close error", error=str(e))
