"""
envelope.py — Enveloppe logique versionnée des messages IPC (V3, ADR-005).

Implémentation Python de RÉFÉRENCE : ce que ce module accepte, refuse et rend
est figé par le corpus `tests/fixtures/envelope/corpus.json`, que le codec Rust
devra reproduire cas pour cas. Une règle change dans le corpus d'abord.

Module FEUILLE : bibliothèque standard seulement, aucun import xcore. Le worker
sandbox pourra le charger par son fichier (voir `worker._leaf`), sans exécuter
`xcore/__init__.py`.

Le message est UN objet JSON :

    {"protocol_version": 1, "kind": "request", "request_id": "1f",
     "source": {"node_id": "node-a", "plugin": "billing"},
     "target": {"plugin": "inventory", "action": "reserve"},
     "deadline_unix_ms": 0, "tenant_id": "acme",
     "trace_context": {"traceparent": "…", "tracestate": "…"},
     "payload": {"sku": "A-1"}}

JSON strict : un message que deux analyseurs pourraient lire différemment est
refusé. Sont refusés, où qu'ils soient : UTF-8 invalide, `NaN`/`Infinity`, un
demi-couple d'échappement `\\uD800`–`\\uDFFF`, plus de `MAX_DEPTH` niveaux, plus
de `MAX_ENVELOPE_BYTES` octets. Un nom de membre en double est refusé dans
l'enveloppe et ses objets d'en-tête (`source`, `target`, `trace_context`,
`error`) — c'est là qu'un routeur et un destinataire ne doivent jamais lire deux
valeurs différentes ; dans `payload`, que le runtime n'interprète pas, la
dernière occurrence l'emporte. Les nombres de `payload` ne sont vérifiés que
dans leur syntaxe.

Un membre inconnu est ignoré : faute de champ `flags`, tout ajout qu'un
destinataire DOIT comprendre passe par une nouvelle `protocol_version`.
"""

from __future__ import annotations

import json
import re
from typing import Any, NamedTuple

__all__ = [
    "ERROR_CODES",
    "KINDS",
    "MAX_DEADLINE_UNIX_MS",
    "MAX_DEPTH",
    "MAX_ENVELOPE_BYTES",
    "PROTOCOL_VERSION",
    "REASONS",
    "Envelope",
    "EnvelopeError",
    "decode",
    "encode",
    "expired",
]

PROTOCOL_VERSION = 1

# Taille de l'enveloppe sérialisée, alignée sur la limite d'un message du canal
# sandbox (`ipc.DEFAULT_MAX_OUTPUT_SIZE`).
MAX_ENVELOPE_BYTES = 512 * 1024

# Niveaux d'imbrication : l'objet enveloppe est le niveau 1, `payload` le 2.
MAX_DEPTH = 64

# 2**53 - 1 : le plus grand entier que tout analyseur JSON rend exactement.
MAX_DEADLINE_UNIX_MS = 9007199254740991

KINDS = ("request", "response", "error", "cancel")

# Codes d'erreur stables qu'un message `error` transporte.
ERROR_CODES = (
    "invalid_argument",
    "not_found",
    "permission_denied",
    "timeout",
    "cancelled",
    "overloaded",
    "unavailable",
    "internal",
)

# Pourquoi une enveloppe est refusée. Ensemble fermé : le corpus s'y réfère.
REASONS = (
    "too_large",
    "malformed",
    "too_deep",
    "duplicate_field",
    "unsupported_version",
    "missing_field",
    "invalid_field",
)

_MAX_NAME = 128
_MAX_TRACE = 512
_MAX_MESSAGE = 1024

# Objets de l'en-tête, où un nom de membre en double est refusé.
_HEADER_OBJECTS = ("source", "target", "trace_context", "error")

# En dessous, tout le message passe par l'analyseur à crochet (le plus court).
# Au-dessus, `payload` est analysé à part, sans crochet : le crochet coûte un
# appel Python par objet, soit moitié plus de temps sur une charge utile faite
# de beaucoup d'objets.
_SPLIT_ABOVE = 1024


class EnvelopeError(ValueError):
    """
    Enveloppe refusée, à l'émission comme à la réception.

    `reason` dit pourquoi (une valeur de `REASONS`) et `field` où, quand un champ
    est en cause (`"target.action"`). `code` est le code d'erreur stable à
    répondre à l'émetteur.
    """

    code = "invalid_argument"

    def __init__(self, reason: str, field: str | None = None, detail: str = "") -> None:
        self.reason = reason
        self.field = field
        self.detail = detail
        where = f" ({field})" if field else ""
        super().__init__(f"{reason}{where}{': ' + detail if detail else ''}")


class Envelope(NamedTuple):
    """
    Un message décodé, ou à encoder. Les champs absents valent `None`
    (`deadline_unix_ms` : 0, pas d'échéance).

    Selon `kind` : `request` porte `target_*` et `payload` (et, en option,
    l'échéance et le tenant) ; `response` porte `payload` ; `error` porte
    `error_code` et `error_message` ; `cancel` ne porte que `request_id`.
    """

    kind: str
    request_id: str
    payload: dict | None = None
    target_plugin: str | None = None
    target_action: str | None = None
    source_node_id: str | None = None
    source_plugin: str | None = None
    deadline_unix_ms: int = 0
    tenant_id: str | None = None
    traceparent: str | None = None
    tracestate: str | None = None
    error_code: str | None = None
    error_message: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """Forme normalisée : tous les champs du `kind`, les absents à `null`."""
        out: dict[str, Any] = {
            "protocol_version": PROTOCOL_VERSION,
            "kind": self.kind,
            "request_id": self.request_id,
            "source": {"node_id": self.source_node_id, "plugin": self.source_plugin},
            "trace_context": {
                "traceparent": self.traceparent,
                "tracestate": self.tracestate,
            },
        }
        if self.kind == "request":
            out["target"] = {"plugin": self.target_plugin, "action": self.target_action}
            out["deadline_unix_ms"] = self.deadline_unix_ms
            out["tenant_id"] = self.tenant_id
            out["payload"] = self.payload
        elif self.kind == "response":
            out["payload"] = self.payload
        elif self.kind == "error":
            out["error"] = {"code": self.error_code, "message": self.error_message}
        return out


def expired(deadline_unix_ms: int, now_unix_ms: int) -> bool:
    """Vrai si l'échéance est atteinte. 0 : pas d'échéance, jamais atteinte."""
    return deadline_unix_ms != 0 and now_unix_ms >= deadline_unix_ms


# ── Analyse JSON stricte ──────────────────────────────────────────────────────


class _Duplicate(Exception):
    """Nom de membre en double, vu par l'analyseur à crochet."""


def _reject_constant(name: str):
    # `json` accepte NaN, Infinity et -Infinity, qui ne sont pas du JSON.
    raise ValueError(f"constante non JSON : {name}")


def _unique(pairs: list) -> dict:
    members = dict(pairs)
    if len(members) != len(pairs):
        raise _Duplicate
    return members


_PLAIN = json.JSONDecoder(parse_constant=_reject_constant).raw_decode
_STRICT = json.JSONDecoder(
    object_pairs_hook=_unique, parse_constant=_reject_constant
).raw_decode
_ENCODE = json.JSONEncoder(
    separators=(",", ":"), ensure_ascii=False, allow_nan=False
).encode

_WS = re.compile(r"[ \t\n\r]*").match
_CLOSING = re.compile(r"[ \t\n\r]*\}[ \t\n\r]*").fullmatch

_BACKSLASH = b"\\"
# Tout octet qui n'est ni un crochet ni un guillemet.
_NOT_STRUCTURE = bytes(c for c in range(256) if c not in b'[]{}"')
_CURLY_TO_SQUARE = bytes.maketrans(b"{}", b"[]")

# Un échappement \uD800–\uDBFF sans \uDC00–\uDFFF derrière lui, ou l'inverse.
_LONE_SURROGATE = re.compile(
    rb"\\u[dD][89abAB][0-9a-fA-F]{2}(?!\\u[dD][c-fC-F][0-9a-fA-F]{2})"
    rb"|(?<!\\u[dD][89abAB][0-9a-fA-F]{2})\\u[dD][c-fC-F][0-9a-fA-F]{2}"
).search


def _deeper_than_limit(raw: bytes) -> bool:
    """
    Vrai si `raw`, supposé du JSON valide, imbrique plus de `MAX_DEPTH` niveaux.

    Sans analyser le document : on ne garde que les crochets hors des chaînes,
    puis on retire les couples vides `[]` un tour après l'autre — chaque tour
    ôte un niveau. `raw` doit déjà être débarrassé de ses `\\\\` (voir `_scan`),
    si bien que tout `\\"` restant est un guillemet échappé.

    Sur un document invalide le résultat ne veut rien dire : l'appelant ne s'en
    sert qu'une fois le document analysé avec succès.
    """
    if _BACKSLASH in raw:
        raw = raw.replace(b'\\"', b"")
    # Il ne reste que des crochets et des guillemets, et tout guillemet ouvre
    # ou ferme une chaîne.
    skeleton = raw.translate(None, _NOT_STRUCTURE)
    brackets = skeleton.replace(b'""', b"")
    if b'"' in brackets:
        # Une chaîne contient un crochet : garder ce qui est hors des chaînes,
        # un morceau sur deux.
        brackets = b"".join(skeleton.split(b'"')[::2])
    if len(brackets) <= 2 * MAX_DEPTH:
        return False
    brackets = brackets.translate(_CURLY_TO_SQUARE)
    for _ in range(MAX_DEPTH):
        brackets = brackets.replace(b"[]", b"")
        if not brackets:
            return False
    return True


def _scan(raw: bytes) -> bool:
    """
    Contrôles faits sur les octets, avant l'analyse. Lève si un échappement de
    demi-couple traîne ; rend vrai si le document PARAÎT trop profond (à
    confirmer : sur du JSON invalide la mesure ne veut rien dire).
    """
    if _BACKSLASH in raw:
        # Une barre échappée (`\\\\`) n'introduit rien : neutralisée par deux
        # octets quelconques, pour que ce qui l'entoure ne devienne pas voisin.
        raw = raw.replace(b"\\\\", b"\x00\x00")
        if b"\\u" in raw and _LONE_SURROGATE(raw):
            raise EnvelopeError("malformed", None, "demi-couple d'échappement \\u")
    # Plus de MAX_DEPTH niveaux demandent plus de MAX_DEPTH crochets ouvrants.
    # Deux comptages (chaînes comprises, donc par excès) écartent presque tous
    # les messages sans rien reconstruire.
    if raw.count(b"[") + raw.count(b"{") <= MAX_DEPTH:
        return False
    return _deeper_than_limit(raw)


def _duplicated_name(pairs: list) -> str:
    """Le premier nom répété de `pairs`, qui en contient au moins un."""
    seen: set = set()
    return next(name for name, _ in pairs if name in seen or seen.add(name))


def _members_exact(text: str, start: int) -> dict:
    """
    Analyse qui fait foi : un seul passage, tout objet à nom en double est
    retenu, puis refusé s'il appartient à l'en-tête. Plus lente (un analyseur
    par appel) : elle ne sert que si les chemins courts n'ont pas pu conclure.
    """
    duplicated: list[tuple[dict, str]] = []

    def hook(pairs: list) -> dict:
        members = dict(pairs)
        if len(members) != len(pairs):
            duplicated.append((members, _duplicated_name(pairs)))
        return members

    decode_once = json.JSONDecoder(
        object_pairs_hook=hook, parse_constant=_reject_constant
    ).raw_decode
    members, end = decode_once(text, start)
    if _WS(text, end).end() != len(text):
        raise ValueError("données après le document")
    if type(members) is not dict:
        raise ValueError("le document n'est pas un objet")
    if duplicated:
        for prefix, header in (("", members), *_header_objects(members)):
            for found, name in duplicated:
                if found is header:
                    raise EnvelopeError("duplicate_field", prefix + name)
    return members


def _header_objects(members: dict):
    for name in _HEADER_OBJECTS:
        value = members.get(name)
        if type(value) is dict:
            yield name + ".", value


def _members(text: str) -> dict:
    """
    Les membres de l'objet enveloppe.

    Les deux chemins courts ne font qu'ACCEPTER, et seulement ce que
    `_members_exact` accepterait avec le même résultat ; au moindre doute c'est
    elle qui tranche, et elle seule formule un refus.
    """
    start = 0 if text.startswith("{") else _WS(text, 0).end()
    at = text.find('"payload":', start) if len(text) > _SPLIT_ABOVE else -1
    try:
        if at < 0:
            # Tout par l'analyseur à crochet : aucun doublon nulle part, donc
            # aucun dans l'en-tête, et rien à départager dans `payload`.
            members, end = _STRICT(text, start)
            if end != len(text) and _WS(text, end).end() != len(text):
                raise ValueError("données après le document")
            if type(members) is dict:
                return members
        else:
            # `payload` en dernier, analysé sans crochet ; le reste — l'en-tête
            # refermé sur `"payload":0}` — par l'analyseur à crochet. Si cet
            # en-tête est un document complet, il finit par notre `}` : c'est un
            # objet. Si son dernier membre s'appelle exactement `payload`, c'est
            # celui qu'on vient d'ajouter (un autre `payload` avant lui aurait
            # été refusé comme doublon ; un nom finissant par `\"payload` n'est
            # pas `payload`). L'occurrence trouvée est donc bien le membre
            # `payload` de l'enveloppe, qui se termine juste après lui.
            value, end = _PLAIN(text, at + 10)
            if text[end:] == "}" or _CLOSING(text, end):
                head = text[:at] + '"payload":0}'
                members, head_end = _STRICT(head, start)
                if head_end == len(head) and next(reversed(members)) == "payload":
                    members["payload"] = value
                    return members
    except (_Duplicate, ValueError, RecursionError):
        pass
    return _members_exact(text, start)


# ── Champs ────────────────────────────────────────────────────────────────────

_REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}").fullmatch
# Caractères de contrôle C0/C1 et demi-couples : jamais dans un nom.
_FORBIDDEN_IN_NAME = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]").search
_SURROGATE = re.compile(r"[\ud800-\udfff]").search
_MISSING: Any = object()


def _name(owner: dict, key: str, field: str, required: bool) -> str | None:
    value = owner.get(key, _MISSING)
    if value is _MISSING or (value is None and not required):
        if required:
            raise EnvelopeError("missing_field", field)
        return None
    if (
        type(value) is not str
        or not 0 < len(value) <= _MAX_NAME
        or (not (value.isascii() and value.isprintable()) and _FORBIDDEN_IN_NAME(value))
    ):
        raise EnvelopeError("invalid_field", field)
    return value


def _text(owner: dict, key: str, field: str, limit: int, required: bool) -> str | None:
    value = owner.get(key, _MISSING)
    if value is _MISSING or (value is None and not required):
        if required:
            raise EnvelopeError("missing_field", field)
        return None
    if (
        type(value) is not str
        or len(value) > limit
        # Un demi-couple ne s'écrit pas en UTF-8. Aucun n'arrive du décodage ;
        # seul un appelant de `encode` peut en présenter un.
        or (not value.isascii() and _SURROGATE(value))
    ):
        raise EnvelopeError("invalid_field", field)
    return value


def _object(owner: dict, key: str, required: bool) -> dict | None:
    value = owner.get(key, _MISSING)
    if value is _MISSING or (value is None and not required):
        if required:
            raise EnvelopeError("missing_field", key)
        return None
    if type(value) is not dict:
        raise EnvelopeError("invalid_field", key)
    return value


def _build(members: dict) -> Envelope:
    """
    Valide les membres et rend l'enveloppe. Même fonction à l'émission et à la
    réception : rien n'est émis qui serait refusé en face.

    La version passe avant tout le reste — le sens des autres champs en dépend.
    """
    version = members.get("protocol_version", _MISSING)
    if version is _MISSING:
        raise EnvelopeError("missing_field", "protocol_version")
    if type(version) is not int:
        raise EnvelopeError("invalid_field", "protocol_version")
    if version != PROTOCOL_VERSION:
        raise EnvelopeError("unsupported_version", "protocol_version", str(version))

    kind = members.get("kind", _MISSING)
    if kind is _MISSING:
        raise EnvelopeError("missing_field", "kind")
    if type(kind) is not str or kind not in KINDS:
        raise EnvelopeError("invalid_field", "kind")

    request_id = members.get("request_id", _MISSING)
    if request_id is _MISSING:
        raise EnvelopeError("missing_field", "request_id")
    if type(request_id) is not str or not _REQUEST_ID(request_id):
        raise EnvelopeError("invalid_field", "request_id")

    target_plugin = target_action = tenant_id = None
    error_code = error_message = payload = None
    deadline = 0

    if kind == "request":
        target = _object(members, "target", True)
        target_plugin = _name(target, "plugin", "target.plugin", True)
        target_action = _name(target, "action", "target.action", True)
        payload = _object(members, "payload", True)
        deadline = members.get("deadline_unix_ms")
        if deadline is None:
            deadline = 0
        elif type(deadline) is not int or not 0 <= deadline <= MAX_DEADLINE_UNIX_MS:
            raise EnvelopeError("invalid_field", "deadline_unix_ms")
        tenant_id = _name(members, "tenant_id", "tenant_id", False)
    elif kind == "response":
        payload = _object(members, "payload", True)
    elif kind == "error":
        error = _object(members, "error", True)
        error_code = error.get("code", _MISSING)
        if error_code is _MISSING:
            raise EnvelopeError("missing_field", "error.code")
        if type(error_code) is not str or error_code not in ERROR_CODES:
            raise EnvelopeError("invalid_field", "error.code")
        error_message = _text(error, "message", "error.message", _MAX_MESSAGE, True)

    source_node_id = source_plugin = traceparent = tracestate = None
    source = _object(members, "source", False)
    if source:
        source_node_id = _name(source, "node_id", "source.node_id", False)
        source_plugin = _name(source, "plugin", "source.plugin", False)
    trace = _object(members, "trace_context", False)
    if trace:
        traceparent = _text(
            trace, "traceparent", "trace_context.traceparent", _MAX_TRACE, False
        )
        tracestate = _text(
            trace, "tracestate", "trace_context.tracestate", _MAX_TRACE, False
        )

    return Envelope(
        kind,
        request_id,
        payload,
        target_plugin,
        target_action,
        source_node_id,
        source_plugin,
        deadline,
        tenant_id,
        traceparent,
        tracestate,
        error_code,
        error_message,
    )


# ── Décodage et encodage ──────────────────────────────────────────────────────


def _parse(raw: bytes) -> dict:
    """Les membres de l'enveloppe sérialisée, JSON strict et limites vérifiés."""
    if len(raw) > MAX_ENVELOPE_BYTES:
        raise EnvelopeError("too_large", None, f"{len(raw)} octets")
    looks_deep = _scan(raw)
    try:
        members = _members(raw.decode("utf-8"))
    except RecursionError:
        # L'analyseur a épuisé sa pile : bien au-delà de MAX_DEPTH.
        raise EnvelopeError("too_deep") from None
    except ValueError as exc:
        if isinstance(exc, EnvelopeError):
            raise
        raise EnvelopeError("malformed", None, str(exc)) from None
    if looks_deep:
        # Le document est du JSON valide : la mesure faite sur ses octets vaut.
        raise EnvelopeError("too_deep")
    return members


def decode(raw: bytes) -> Envelope:
    """
    Décode une enveloppe sérialisée. Lève `EnvelopeError` si elle est refusée.

    Les blancs JSON autour de l'objet sont tolérés ; rien d'autre.
    """
    return _build(_parse(raw))


def _wire(envelope: Envelope) -> dict[str, Any]:
    """L'objet à sérialiser : en-tête d'abord, `payload` en dernier."""
    wire: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "kind": envelope.kind,
        "request_id": envelope.request_id,
    }
    if envelope.source_node_id is not None or envelope.source_plugin is not None:
        source = wire["source"] = {}
        if envelope.source_node_id is not None:
            source["node_id"] = envelope.source_node_id
        if envelope.source_plugin is not None:
            source["plugin"] = envelope.source_plugin
    if envelope.traceparent is not None or envelope.tracestate is not None:
        trace = wire["trace_context"] = {}
        if envelope.traceparent is not None:
            trace["traceparent"] = envelope.traceparent
        if envelope.tracestate is not None:
            trace["tracestate"] = envelope.tracestate
    kind = envelope.kind
    if kind == "request":
        wire["target"] = {
            "plugin": envelope.target_plugin,
            "action": envelope.target_action,
        }
        if envelope.deadline_unix_ms:
            wire["deadline_unix_ms"] = envelope.deadline_unix_ms
        if envelope.tenant_id is not None:
            wire["tenant_id"] = envelope.tenant_id
        wire["payload"] = envelope.payload
    elif kind == "response":
        wire["payload"] = envelope.payload
    elif kind == "error":
        wire["error"] = {
            "code": envelope.error_code,
            "message": envelope.error_message,
        }
    return wire


def encode(envelope: Envelope) -> bytes:
    """
    Sérialise une enveloppe : JSON compact en UTF-8, sans saut de ligne, donc
    utilisable tel quel comme ligne d'un canal. Lève `EnvelopeError` pour tout
    ce que `decode` refuserait en face.
    """
    wire = _wire(envelope)
    _build(wire)
    try:
        raw = _ENCODE(wire).encode("utf-8")
    except RecursionError:
        raise EnvelopeError("too_deep") from None
    except (TypeError, ValueError) as exc:
        # Valeur non sérialisable, NaN ou infini, référence circulaire, ou
        # demi-couple Unicode (les champs de l'en-tête en sont déjà exempts).
        raise EnvelopeError("invalid_field", "payload", str(exc)) from None
    if len(raw) > MAX_ENVELOPE_BYTES:
        raise EnvelopeError("too_large", None, f"{len(raw)} octets")
    if _scan(raw):
        raise EnvelopeError("too_deep")
    return raw
