"""
blocking.py — Détection du code synchrone qui gèle le event loop.

Un plugin Trusted (ou un job du scheduler) s'exécute dans le thread du event loop.
Tout ce qu'il fait *entre deux `await`* — calcul CPU, I/O bloquant, `time.sleep` —
suspend l'application entière, et `asyncio.wait_for(timeout=...)` ne peut rien y
faire : le timer ne passe qu'au prochain `await`. Mesuré : un handler qui consomme
1 s de CPU sans `await` avec `timeout_seconds=0.2` rend `status: ok` au bout de
1000 ms, pas une erreur de timeout au bout de 200 ms.

`watch_blocking()` ne peut pas l'empêcher (c'est la limite du GIL + d'un loop
unique), mais le rend visible et attribuable : elle mesure chaque *pas* synchrone
de l'awaitable — le temps passé entre deux suspensions — et prévient quand il
dépasse le seuil. Pour du CPU lourd : `asyncio.to_thread`, ou le mode `sandboxed`
(un processus par plugin, donc hors du GIL et du loop principal).
"""

from __future__ import annotations

import contextlib
import inspect
import time
import types
from typing import Any, Awaitable, Callable


def _report(
    start: float, threshold_s: float, on_block: Callable[[float], None]
) -> None:
    """Signale le pas synchrone commencé à `start` s'il atteint le seuil."""
    elapsed = time.perf_counter() - start
    if threshold_s > 0 and elapsed >= threshold_s:
        # Une erreur de rapport ne doit jamais casser l'appel du plugin.
        with contextlib.suppress(Exception):
            on_block(elapsed)


@types.coroutine
def _drive(
    it: Any, yielded: Any, threshold_s: float, on_block: Callable[[float], None]
):
    """
    Poursuit `it` — coroutine ou itérateur `__await__` — qui vient de CÉDER
    `yielded`, en chronométrant chaque pas synchrone suivant.

    C'est l'expansion de `yield from it` (PEP 380) prise après le premier pas :
    ce que `it` cède est recédé tel quel à la tâche, ce que la tâche renvoie ou
    lève (annulation comprise) est transmis à `it`.
    """
    perf = time.perf_counter
    value: Any = None
    exc: BaseException | None = None
    while True:
        try:
            value = yield yielded
        except GeneratorExit:
            it.close()
            raise
        except BaseException as e:  # CancelledError (timeout/cancel) inclus
            exc = e
        start = perf()
        try:
            yielded = it.throw(exc) if exc is not None else it.send(value)
        except StopIteration as stop:
            _report(start, threshold_s, on_block)
            return stop.value
        except BaseException:
            _report(start, threshold_s, on_block)
            raise
        _report(start, threshold_s, on_block)
        exc, value = None, None


def resume_watched(
    it: Any,
    yielded: Any,
    threshold_ms: float,
    on_block: Callable[[float], None],
) -> Awaitable[Any]:
    """
    Awaitable qui poursuit `it`, dont l'appelant a déjà exécuté le premier pas
    (`it.send(None)`) et obtenu `yielded`.

    Sert au chemin rapide d'un appel de plugin : le premier pas est fait à la
    main, et si le handler termine sans se suspendre il n'y a ni enveloppe ni
    minuteur. Sinon l'appel continue ici, surveillé comme avec
    `watch_blocking`. Un seuil ≤ 0 désactive le signalement, pas la poursuite.
    """
    return _drive(
        it, yielded, threshold_ms / 1000.0 if threshold_ms > 0 else 0.0, on_block
    )


class _StepWatch:
    """Awaitable transparent qui chronomètre chaque pas synchrone de l'inner."""

    __slots__ = ("_aw", "_threshold_s", "_on_block")

    def __init__(
        self,
        aw: Awaitable[Any],
        threshold_s: float,
        on_block: Callable[[float], None],
    ) -> None:
        self._aw = aw
        self._threshold_s = threshold_s
        self._on_block = on_block

    def _observe(self, start: float) -> None:
        elapsed = time.perf_counter() - start
        if elapsed >= self._threshold_s:
            # Une erreur de rapport ne doit jamais casser l'appel du plugin.
            with contextlib.suppress(Exception):
                self._on_block(elapsed)

    def __await__(self):
        it = self._aw.__await__()
        start = time.perf_counter()
        try:
            yielded = it.send(None)
        except StopIteration as stop:
            self._observe(start)
            return stop.value
        except BaseException:
            self._observe(start)
            raise
        self._observe(start)
        return (yield from _drive(it, yielded, self._threshold_s, self._on_block))


def watch_blocking(
    aw: Awaitable[Any],
    threshold_ms: float,
    on_block: Callable[[float], None],
) -> Awaitable[Any]:
    """
    Enveloppe `aw` pour signaler (via `on_block(seconds)`) chaque pas synchrone
    d'au moins `threshold_ms`. Sans effet si le seuil est ≤ 0 ou si `aw` n'est
    pas un awaitable.
    """
    if threshold_ms <= 0 or not inspect.isawaitable(aw):
        return aw
    return _StepWatch(aw, threshold_ms / 1000.0, on_block)
