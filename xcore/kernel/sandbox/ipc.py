"""
ipc.py — Canal IPC JSON newline-delimited entre le Core et un subprocess Sandboxed.
Fix #1 v1 intégré : UnboundLocalError sur asyncio.TimeoutError corrigé.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import secrets
import sys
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

# Longueur maximale d'une LIGNE des DEUX côtés du canal : ce que le kernel
# accepte de lire sur stdout (`IPCChannel._read_limit`, ou la limite du
# `StreamReader` en lecture tirée) et ce que le worker accepte sur stdin
# (transmise par `_SANDBOX_MAX_IPC_BYTES`).
#
# Doit rester strictement supérieure à DEFAULT_MAX_OUTPUT_SIZE : sans marge, un
# message de taille pourtant légale serait rejeté par le lecteur de lignes avant
# que la limite applicative ne puisse le mesurer.
STREAM_READER_LIMIT = DEFAULT_MAX_OUTPUT_SIZE + 4096

# `raw_decode` d'un décodeur gardé, plutôt que `json.loads` : même analyse, sans
# les deux passes de regex sur les blancs que `loads` fait autour du document
# (mesuré : 1,35 µs → 0,67 µs par réponse). La ligne est déjà débarrassée de ses
# blancs ; ce qui suit le document est contrôlé par l'appelant.
_decode_json = json.JSONDecoder().raw_decode

# Une requête expire au plus ceci avant son échéance : les minuteurs des boucles
# d'événements se déclenchent à la milliseconde près (uvloop arrondit le délai),
# et réarmer pour une fraction de milliseconde ferait tourner la boucle à vide.
_TIMER_SLACK = 0.001

_NEVER = float("inf")

# Lecture directe du stdout du worker (voir `open_worker_channel`). Pas sous
# Windows : un pipe anonyme ne s'y branche pas sur la boucle d'événements.
_DIRECT_READING = sys.platform != "win32"

# Nombre maximal de lignes parasites tolérées avant d'abandonner l'appel :
# un plugin peut écrire sur stdout (fd 1) via asyncio.base_events.os — ces
# lignes sont ignorées tant qu'elles ne portent pas l'ipc_id/ipc_token de
# la requête en cours, mais une inondation ne doit pas boucler à l'infini.
MAX_STRAY_LINES = 64


@dataclass
class IPCResponse:
    success: bool
    # Le résultat du plugin, sans les estampilles du canal (ipc_id, ipc_token).
    data: dict
    # La ligne reçue telle quelle, estampilles comprises : interne au kernel.
    raw: str = ""


def _as_concurrency(value) -> int:
    """Entier ≥ 1 ; toute autre valeur (absente, invalide, mock) vaut 1."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return 1
    return value


class _ResponseReader(asyncio.Protocol):
    """Remet au canal ce que le worker écrit sur stdout (lecture directe)."""

    __slots__ = ("_channel",)

    def __init__(self, channel: "IPCChannel") -> None:
        self._channel = channel

    def data_received(self, data: bytes) -> None:
        try:
            self._channel._feed(data)
        except Exception as exc:
            # Jamais une lecture qui échoue en silence : la boucle d'événements
            # se contenterait de journaliser, et les requêtes en cours
            # attendraient tout leur délai.
            self._channel._fail_all(IPCError(f"Lecture stdout : {exc}"))

    def eof_received(self):
        self._channel._feed_eof()
        return False

    def connection_lost(self, exc) -> None:
        self._channel._feed_eof()


class IPCChannel:
    """
    Canal IPC MULTIPLEXÉ entre le kernel et un worker sandbox.

    Plusieurs requêtes peuvent être en cours sur le même pipe : chacune porte
    un `ipc_id`, le worker répond dans l'ordre où les handlers terminent, et
    chaque réponse est rendue à la requête qui l'attend.

    Deux façons de lire stdout, pour la même logique (`_on_line`) :
      - LECTURE DIRECTE (`attach_reader`, ce que fait `open_worker_channel`) : le
        canal possède le pipe de stdout et un protocole lui remet les octets à
        leur arrivée. C'est le chemin de production.
      - LECTURE TIRÉE (canal construit sur un process dont `stdout` est un
        `StreamReader`) : l'appelant lit `stdout.readline()`. Chemin historique,
        gardé pour un process que le canal n'a pas lancé.
    La lecture directe évite le `StreamReader`, le minuteur de `wait_for` par
    ligne (un seul minuteur surveille tout le canal, voir `_on_watchdog`), et un
    tour de boucle d'événements par réponse : le transport de sous-processus
    d'asyncio remet chaque bloc par un `call_soon` de plus.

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
        # Identifiants de requête : un compteur par canal. Ils servent à
        # rendre chaque réponse à sa requête, pas à authentifier — c'est le rôle
        # du jeton —, et un `uuid4` par appel coûtait ~2 µs.
        self._ids = itertools.count(1)
        # Requêtes écrites dont la réponse est attendue, par ipc_id.
        self._pending: dict[str, asyncio.Future[IPCResponse]] = {}
        # ── Lecture directe (voir `attach_reader`) ──
        self._transport: asyncio.ReadTransport | None = None
        # Une ligne plus longue que ceci ne peut pas être une réponse légale.
        self._read_limit = max_output_size + (
            STREAM_READER_LIMIT - DEFAULT_MAX_OUTPUT_SIZE
        )
        # Début d'une ligne dont la fin n'est pas encore arrivée.
        self._partial = bytearray()
        # Vrai tant qu'on écarte la suite d'une ligne trop longue.
        self._skipping = False
        # Octets arrivés alors qu'aucune requête n'attendait : gardés tels quels,
        # interprétés au compte de la requête suivante (voir `_feed`).
        self._stash = bytearray()
        self._paused = False
        self._eof = False
        self._closed = False
        # Échéance de chaque requête en attente, par ipc_id, et le minuteur
        # UNIQUE du canal qui les surveille (voir `_on_watchdog`).
        self._deadlines: dict[str, float] = {}
        self._watchdog: asyncio.TimerHandle | None = None
        self._watchdog_at = _NEVER
        # Qui lit stdout. Une seule lecture à la fois : soit l'appelant lui-même
        # quand il est seul (`_lead`), soit une tâche quand plusieurs requêtes
        # sont en attente (`_read_loop`). `_reading` couvre les deux.
        self._reading = False
        self._reader: asyncio.Task | None = None
        # Lignes parasites depuis la dernière réponse acceptée.
        self._stray = 0

    async def call(self, action: str, payload: dict) -> IPCResponse:
        if self._closed or self._process.returncode is not None:
            raise self._gone()
        if action == "ping":
            return await self._send_recv(action, payload)
        async with self._slots:
            return await self._send_recv(action, payload)

    def _gone(self) -> IPCProcessDead:
        """Pourquoi ce canal ne peut plus servir."""
        if self._closed:
            return IPCProcessDead("Canal IPC fermé")
        if self._process.returncode is not None:
            return IPCProcessDead("Subprocess mort")
        return IPCProcessDead("EOF inattendu sur stdout")

    async def _send_recv(self, action: str, payload: dict) -> IPCResponse:
        # Revérifié ici : l'appelant a pu attendre son tour (`max_concurrency`),
        # et le worker mourir ou le canal être fermé entre-temps. Écrire quand
        # même lève selon la boucle des erreurs différentes (rien sous asyncio,
        # `RuntimeError` sous uvloop).
        if self._closed or self._eof or self._process.returncode is not None:
            raise self._gone()
        trace_context: dict[str, str] = {}
        inject_trace_context(trace_context)
        req_id = format(next(self._ids), "x")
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
        # écartée par le worker, qui passerait au message suivant sans jamais
        # répondre — l'appelant attendait alors tout le
        # timeout (30 s par défaut) pour un refus connaissable immédiatement,
        # et le worker était recyclé pour rien.
        encoded = line.encode()
        if len(encoded) > self._max_input_size:
            raise IPCMessageTooLarge(
                f"Requête trop volumineuse ({len(encoded)} octets, "
                f"limite {self._max_input_size})"
            )

        loop = asyncio.get_running_loop()
        future: asyncio.Future[IPCResponse] = loop.create_future()
        self._pending[req_id] = future
        # Une seule échéance pour toute la requête, écriture comprise.
        deadline = loop.time() + self._timeout
        try:
            stdin = self._process.stdin
            try:
                try:
                    stdin.write(encoded)
                except RuntimeError as e:
                    # uvloop refuse d'écrire sur un transport fermé ; asyncio
                    # ignore l'écriture et c'est `drain()` qui lève.
                    raise ConnectionResetError(str(e)) from e
                if stdin.transport.get_write_buffer_size():
                    # Tout n'est pas parti : le pipe est plein, le worker ne lit
                    # pas assez vite — ou plus du tout. `drain()` attendrait
                    # alors sans borne, hors de tout délai : l'appel ne rendait
                    # jamais la main et le worker bloqué n'était jamais recyclé.
                    await self._drain_until(stdin, deadline)
                else:
                    await stdin.drain()  # ne se suspend pas ; lève si le pipe est fermé
            except BaseException as e:
                # Cette requête n'attendra pas son futur. Si un échec global y
                # a été posé entre-temps (`_fail_all` : EOF, inondation), il est
                # récupéré ici — sinon asyncio journaliserait « exception was
                # never retrieved » à la destruction du futur.
                if future.done() and not future.cancelled():
                    future.exception()
                if isinstance(e, (BrokenPipeError, ConnectionResetError)):
                    raise IPCProcessDead(f"Écriture stdin impossible : {e}") from e
                raise

            if self._transport is not None:
                # ── Lecture directe : `_feed` rendra la réponse à ce futur ──
                if self._stash or self._paused:
                    self._replay_stash()
                # Un EOF arrivé pendant l'écriture a déjà fait échouer ce futur
                # (`_feed_eof`) : l'attente ci-dessous rend la main aussitôt.
                self._deadlines[req_id] = deadline
                try:
                    if deadline < self._watchdog_at:
                        self._arm_watchdog(loop, deadline)
                    return await future
                finally:
                    del self._deadlines[req_id]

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

    async def _drain_until(self, stdin, deadline: float) -> None:
        """`stdin.drain()`, borné par l'échéance de la requête."""
        try:
            async with asyncio.timeout_at(None if deadline == _NEVER else deadline):
                await stdin.drain()
        except TimeoutError:
            raise IPCTimeoutError(f"Pas de réponse dans {self._timeout}s") from None

    # ── Lecture directe ──────────────────────────────────────

    async def attach_reader(self, pipe) -> None:
        """
        Passe le canal en lecture directe sur `pipe`, l'extrémité de lecture du
        stdout du worker (objet fichier binaire non tamponné, dont le canal
        devient propriétaire).
        """
        loop = asyncio.get_running_loop()
        self._transport, _ = await loop.connect_read_pipe(
            lambda: _ResponseReader(self), pipe
        )

    def _arm_watchdog(self, loop: asyncio.AbstractEventLoop, when: float) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
        self._watchdog_at = when
        self._watchdog = loop.call_at(when, self._on_watchdog)

    def _on_watchdog(self) -> None:
        """
        Fait expirer les requêtes dont l'échéance est passée, puis se réarme
        pour la plus proche des autres.

        UN minuteur pour le canal, et non un par requête : armer puis annuler
        un minuteur à chaque appel coûtait plus que tout le reste de l'attente.
        Ici une requête ne fait que noter son échéance ; le minuteur n'est
        (ré)armé que s'il n'y en a pas, ou s'il vise plus tard qu'elle. Sous
        trafic continu il se déclenche donc une fois par `timeout`, à vide.
        """
        self._watchdog = None
        self._watchdog_at = _NEVER
        if not self._deadlines:
            return  # canal au repos : la prochaine requête réarmera
        loop = asyncio.get_running_loop()
        now = loop.time()
        earliest = _NEVER
        for req_id, deadline in list(self._deadlines.items()):
            if deadline - now <= _TIMER_SLACK:
                future = self._pending.pop(req_id, None)
                if future is not None and not future.done():
                    future.set_exception(
                        IPCTimeoutError(f"Pas de réponse dans {self._timeout}s")
                    )
            elif deadline < earliest:
                earliest = deadline
        if earliest != _NEVER:
            self._arm_watchdog(loop, earliest)

    def _feed(self, data: bytes) -> None:
        """
        Octets lus sur stdout. Une ligne n'est interprétée que si une requête
        attend sa réponse ; sinon les octets sont gardés et la lecture suspendue.

        C'est ce qui borne ce qu'un plugin peut coûter au kernel en écrivant sur
        fd 1 : comme en lecture tirée, où personne ne lit hors d'un appel, le
        pipe se remplit et c'est le plugin qui bloque. Les lignes parasites sont
        comptées au compte de la requête suivante (`MAX_STRAY_LINES`).
        """
        if not self._pending:
            self._stash_idle(data)
            return

        start = 0
        if self._skipping:
            newline = data.find(b"\n")
            if newline < 0:
                return
            self._skipping = False
            start = newline + 1

        partial = self._partial
        end = len(data)
        while start < end:
            newline = data.find(b"\n", start)
            if newline < 0:
                partial += data[start:] if start else data
                if len(partial) > self._read_limit:
                    size = len(partial)
                    partial.clear()
                    self._skipping = True
                    self._fail_all(self._line_too_long(size))
                return
            if partial:
                partial += data[start : newline + 1]
                line = bytes(partial)
                partial.clear()
            elif start == 0 and newline == end - 1:
                line = data  # cas courant : une lecture, une réponse
            else:
                line = data[start : newline + 1]
            start = newline + 1

            if len(line) - 1 > self._read_limit:
                self._fail_all(self._line_too_long(len(line) - 1))
            else:
                self._on_line(line)
            if start < end and not self._pending:
                self._stash_idle(data[start:])
                return

    def _line_too_long(self, size: int) -> IPCError:
        return IPCError(
            f"Lecture stdout : ligne de {size} octets, limite {self._read_limit}"
        )

    def _stash_idle(self, data: bytes) -> None:
        self._stash += data
        if not self._paused and self._transport is not None:
            self._paused = True
            self._transport.pause_reading()

    def _replay_stash(self) -> None:
        """Interprète ce qui est arrivé hors appel, puis reprend la lecture."""
        if self._stash:
            data = bytes(self._stash)
            self._stash.clear()
            self._feed(data)
        if self._paused and not self._stash:
            self._paused = False
            if self._transport is not None and not self._eof:
                self._transport.resume_reading()

    def _feed_eof(self) -> None:
        if self._eof:
            return
        self._eof = True
        self._fail_all(IPCProcessDead("EOF inattendu sur stdout"))

    # ── Lecture tirée ────────────────────────────────────────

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
            data, end = _decode_json(raw_str)
            if end != len(raw_str):
                data = None  # autre chose après le document : pas une réponse
        except (ValueError, RecursionError):
            # RecursionError : ligne très imbriquée (`[[[[…`), que seul du code
            # plugin écrivant sur fd 1 peut produire. Une ligne parasite comme
            # une autre, pas une exception à faire remonter à l'appelant.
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
                # Les deux estampilles ont servi à reconnaître la réponse : elles
                # ne sortent pas du canal. Laissées dans le résultat, le jeton —
                # le secret qui authentifie les réponses du worker — partait
                # avec chaque résultat, jusqu'au client HTTP de la route d'appel.
                data.pop("ipc_id", None)
                data.pop("ipc_token", None)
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

    async def close(self) -> None:
        self._closed = True
        if self._reader is not None and not self._reader.done():
            self._reader.cancel()
            # Une tâche annulée avant d'avoir démarré n'exécute pas son `finally`.
            self._reading = False
        if self._transport is not None:
            self._eof = True
            self._transport.close()
        if self._watchdog is not None:
            # Sinon le minuteur retiendrait le canal jusqu'à son échéance.
            self._watchdog.cancel()
            self._watchdog = None
            self._watchdog_at = _NEVER
        self._fail_all(IPCProcessDead("Canal IPC fermé"))
        try:
            stdin = self._process.stdin
            stdin.close()
            # `close()` seul attend que tout ce qui reste à écrire soit parti,
            # donc que le worker lise : un worker bloqué — celui qu'on est
            # souvent en train de fermer — ne le fera jamais. Ce reste est
            # abandonné ; les requêtes concernées viennent d'échouer.
            if stdin.transport.get_write_buffer_size():
                stdin.transport.abort()
            await stdin.wait_closed()
        except Exception as e:
            logger.debug("ipc channel close error", error=str(e))


async def open_worker_channel(
    program: str,
    *args: str,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 10.0,
    max_concurrency: int = 1,
    max_output_size: int = DEFAULT_MAX_OUTPUT_SIZE,
    max_input_size: int = DEFAULT_MAX_OUTPUT_SIZE,
) -> tuple[asyncio.subprocess.Process, IPCChannel]:
    """
    Lance un worker et ouvre son canal en lecture directe.

    stdout passe par un pipe créé ici, et non par celui d'asyncio : son
    transport de sous-processus remet chaque bloc lu par un `call_soon`
    supplémentaire, soit un tour de boucle d'événements de plus par réponse.
    stdin et stderr restent ceux du `Process` (`process.stdout` vaut donc None).

    Sous Windows, un pipe anonyme ne se branche pas sur la boucle d'événements :
    le canal y reste en lecture tirée, sur le stdout du `Process`.
    """
    direct = _DIRECT_READING
    read_fd = write_fd = -1
    if direct:
        read_fd, write_fd = os.pipe()
    try:
        process = await asyncio.create_subprocess_exec(
            program,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=write_fd if direct else asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            # Limite du StreamReader de stderr (et de stdout en lecture tirée).
            # En lecture directe celle de stdout est tenue par le canal
            # (`_read_limit`) ; celle de stdin l'est toujours par le worker
            # (`_SANDBOX_MAX_IPC_BYTES`).
            limit=STREAM_READER_LIMIT,
        )
    except BaseException:
        if direct:
            os.close(read_fd)
        raise
    finally:
        # L'enfant a sa copie : sans cette fermeture, la fin du worker ne
        # produirait jamais d'EOF de notre côté.
        if direct:
            os.close(write_fd)

    channel = IPCChannel(
        process,
        timeout=timeout,
        max_output_size=max_output_size,
        max_input_size=max_input_size,
        max_concurrency=max_concurrency,
    )
    if direct:
        pipe = os.fdopen(read_fd, "rb", buffering=0)
        try:
            await channel.attach_reader(pipe)
        except BaseException:
            # Sans lecteur le worker est inutilisable : ne pas le laisser orphelin.
            pipe.close()
            if process.returncode is None:
                process.kill()
            raise
    return process, channel
