"""
Enveloppe logique versionnée (V3, ADR-005).

Trois sources indépendantes doivent s'accorder :

- le CORPUS (`tests/fixtures/envelope/corpus.json`), dont chaque attente a été
  posée à la main — c'est lui que le codec Rust devra reproduire ;
- un ORACLE : un analyseur JSON strict écrit ici caractère par caractère, sans
  aucune des astuces du module (ni `json`, ni travail sur les octets) ;
- le module, dont les chemins courts sont en plus comparés à son analyse qui
  fait foi sur des messages tirés au hasard puis abîmés.
"""

from __future__ import annotations

import ast
import json
import random
import re
import subprocess
import sys
from pathlib import Path

import pytest

from xcore.kernel.protocol import envelope as E
from xcore.kernel.protocol.envelope import (
    Envelope,
    EnvelopeError,
    decode,
    encode,
    expired,
)

CORPUS_PATH = Path(__file__).parents[2] / "fixtures" / "envelope" / "corpus.json"
CORPUS = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))


# ── Lecture du corpus ─────────────────────────────────────────────────────────


def wire_bytes(wire) -> bytes:
    """Un message du corpus : une chaîne, ou des morceaux à mettre bout à bout."""
    if isinstance(wire, str):
        return wire.encode("utf-8")
    out = bytearray()
    for part in wire:
        if isinstance(part, str):
            out += part.encode("utf-8")
        elif "hex" in part:
            out += bytes.fromhex(part["hex"])
        else:
            out += part["repeat"].encode("utf-8") * part["times"]
    return bytes(out)


def from_normalised(form: dict) -> Envelope:
    """L'enveloppe décrite par une forme normalisée du corpus."""
    source = form.get("source") or {}
    trace = form.get("trace_context") or {}
    target = form.get("target") or {}
    error = form.get("error") or {}
    return Envelope(
        kind=form["kind"],
        request_id=form["request_id"],
        payload=form.get("payload"),
        target_plugin=target.get("plugin"),
        target_action=target.get("action"),
        source_node_id=source.get("node_id"),
        source_plugin=source.get("plugin"),
        deadline_unix_ms=form.get("deadline_unix_ms", 0),
        tenant_id=form.get("tenant_id"),
        traceparent=trace.get("traceparent"),
        tracestate=trace.get("tracestate"),
        error_code=error.get("code"),
        error_message=error.get("message"),
    )


def expected_of(case: dict) -> dict:
    expected = dict(case["accept"])
    if "payload_wire" in case:
        expected["payload"] = json.loads(wire_bytes(case["payload_wire"]))
    return expected


def assert_refused(case: dict, error: EnvelopeError) -> None:
    reasons = case["reject"]["reason"]
    reasons = [reasons] if isinstance(reasons, str) else reasons
    assert error.reason in reasons, f"{case['name']} : {error.reason}"
    assert error.reason in E.REASONS
    assert error.code == "invalid_argument"
    if "field" in case["reject"]:
        assert error.field == case["reject"]["field"], case["name"]


def by_name(section: str):
    return [pytest.param(case, id=case["name"]) for case in CORPUS[section]]


# ── Le corpus ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("case", by_name("decode"))
def test_decode_corpus(case):
    raw = wire_bytes(case["wire"])

    if "reject" in case:
        with pytest.raises(EnvelopeError) as refused:
            decode(raw)
        assert_refused(case, refused.value)
        return

    decoded = decode(raw).as_dict()
    expected = expected_of(case)
    if case.get("payload_opaque"):
        assert isinstance(decoded.pop("payload"), dict)
    assert decoded == expected


@pytest.mark.parametrize("case", by_name("encode"))
def test_encode_corpus(case):
    form = dict(case["envelope"])
    if "payload_wire" in case:
        form["payload"] = json.loads(wire_bytes(case["payload_wire"]))
    envelope = from_normalised(form)

    if "reject" in case:
        with pytest.raises(EnvelopeError) as refused:
            encode(envelope)
        assert_refused(case, refused.value)
        return

    raw = encode(envelope)

    # Ce qui est émis se relit à l'identique, et tient sur une ligne.
    assert decode(raw).as_dict() == form
    assert b"\n" not in raw and b"\r" not in raw
    assert len(raw) <= E.MAX_ENVELOPE_BYTES


@pytest.mark.parametrize("case", by_name("deadline"))
def test_deadline_corpus(case):
    assert expired(case["deadline_unix_ms"], case["now_unix_ms"]) is case["expired"]


def test_the_module_and_the_corpus_state_the_same_constants():
    limits = CORPUS["limits"]

    assert CORPUS["protocol_version"] == E.PROTOCOL_VERSION
    assert limits["max_envelope_bytes"] == E.MAX_ENVELOPE_BYTES == 524288
    assert limits["max_depth"] == E.MAX_DEPTH == 64
    assert limits["max_deadline_unix_ms"] == E.MAX_DEADLINE_UNIX_MS == 2**53 - 1
    assert limits["max_request_id_characters"] == 64
    assert limits["max_name_characters"] == E._MAX_NAME
    assert limits["max_trace_characters"] == E._MAX_TRACE
    assert limits["max_error_message_characters"] == E._MAX_MESSAGE
    assert tuple(CORPUS["kinds"]) == E.KINDS
    assert tuple(CORPUS["error_codes"]) == E.ERROR_CODES
    assert tuple(CORPUS["reasons"]) == E.REASONS


def test_the_corpus_exercises_every_kind_reason_and_code():
    decode_cases = CORPUS["decode"]
    names = [case["name"] for case in decode_cases]
    accepted = [case["accept"] for case in decode_cases if "accept" in case]
    reasons = set()
    for case in decode_cases:
        if "reject" in case:
            reason = case["reject"]["reason"]
            reasons.update([reason] if isinstance(reason, str) else reason)

    assert len(names) == len(set(names))
    assert {form["kind"] for form in accepted} == set(E.KINDS)
    assert reasons == set(E.REASONS)
    assert {
        form["error"]["code"] for form in accepted if form["kind"] == "error"
    } == set(E.ERROR_CODES)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for name, item in value.items():
            yield name
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def test_the_corpus_file_can_be_read_by_a_strict_json_parser():
    """
    ASCII, et aucune chaîne à demi-couple isolé : un analyseur strict (celui de
    Rust) refuserait le fichier. Les messages qui portent un demi-couple
    l'écrivent avec une barre échappée.
    """
    assert CORPUS_PATH.read_bytes().isascii()
    assert CORPUS["corpus_format"] == 1
    assert not [text for text in _strings(CORPUS) if re.search("[\ud800-\udfff]", text)]


# ── L'oracle ──────────────────────────────────────────────────────────────────


class Refused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?", re.ASCII)
_HEX = set("0123456789abcdefABCDEF")
_SIMPLE_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}
_HEADER_PATHS = {(), ("source",), ("target",), ("trace_context",), ("error",)}


def oracle(raw: bytes) -> dict:  # noqa: C901 — un analyseur entier, d'un seul tenant
    """
    La règle, écrite sans astuce : RFC 8259 à la lettre, un objet au sommet,
    64 niveaux au plus, pas de demi-couple, pas de nom en double dans l'en-tête.
    """
    if len(raw) > 512 * 1024:
        raise Refused("too_large")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("malformed") from None

    size = len(text)
    at = 0
    duplicated: list[tuple] = []

    def bad():
        raise Refused("malformed")

    def blanks() -> None:
        nonlocal at
        while at < size and text[at] in " \t\n\r":
            at += 1

    def hex4(where: int) -> int:
        digits = text[where : where + 4]
        if len(digits) != 4 or not set(digits) <= _HEX:
            bad()
        return int(digits, 16)

    def string() -> str:
        nonlocal at
        at += 1
        out = []
        while True:
            if at >= size:
                bad()
            char = text[at]
            if char == '"':
                at += 1
                return "".join(out)
            if char == "\\":
                escape = text[at + 1 : at + 2]
                if escape in _SIMPLE_ESCAPES:
                    out.append(_SIMPLE_ESCAPES[escape])
                    at += 2
                elif escape == "u":
                    code = hex4(at + 2)
                    at += 6
                    if 0xD800 <= code <= 0xDBFF:
                        if text[at : at + 2] != "\\u":
                            bad()
                        low = hex4(at + 2)
                        if not 0xDC00 <= low <= 0xDFFF:
                            bad()
                        at += 6
                        code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                    elif 0xDC00 <= code <= 0xDFFF:
                        bad()
                    out.append(chr(code))
                else:
                    bad()
            elif ord(char) < 0x20:
                bad()
            else:
                out.append(char)
                at += 1

    def value(depth: int, path: tuple):
        nonlocal at
        if at >= size:
            bad()
        char = text[at]
        if char == "{":
            return members(depth + 1, path)
        if char == "[":
            return elements(depth + 1, path)
        if char == '"':
            return string()
        for literal, result in (("true", True), ("false", False), ("null", None)):
            if text.startswith(literal, at):
                at += len(literal)
                return result
        number = _NUMBER.match(text, at)
        if not number:
            bad()
        at = number.end()
        return float(number[0]) if number[1] or number[2] else int(number[0])

    def members(depth: int, path: tuple) -> dict:
        nonlocal at
        if depth > 64:
            raise Refused("too_deep")
        at += 1
        out: dict = {}
        blanks()
        if text[at : at + 1] == "}":
            at += 1
            return out
        while True:
            blanks()
            if text[at : at + 1] != '"':
                bad()
            name = string()
            blanks()
            if text[at : at + 1] != ":":
                bad()
            at += 1
            blanks()
            item = value(depth, (*path, name))
            if name in out:
                duplicated.append(path)
            out[name] = item
            blanks()
            if text[at : at + 1] == ",":
                at += 1
            elif text[at : at + 1] == "}":
                at += 1
                return out
            else:
                bad()

    def elements(depth: int, path: tuple) -> list:
        nonlocal at
        if depth > 64:
            raise Refused("too_deep")
        at += 1
        out: list = []
        blanks()
        if text[at : at + 1] == "]":
            at += 1
            return out
        while True:
            blanks()
            out.append(value(depth, (*path, None)))
            blanks()
            if text[at : at + 1] == ",":
                at += 1
            elif text[at : at + 1] == "]":
                at += 1
                return out
            else:
                bad()

    blanks()
    if text[at : at + 1] != "{":
        bad()
    top = members(1, ())
    blanks()
    if at != size:
        bad()
    if any(path in _HEADER_PATHS for path in duplicated):
        raise Refused("duplicate_field")
    return top


_PARSE_LEVEL = {"too_large", "malformed", "too_deep", "duplicate_field"}


def assert_same_as_oracle(raw: bytes) -> None:
    try:
        expected = oracle(raw)
    except Refused as refused:
        with pytest.raises(EnvelopeError) as error:
            E._parse(raw)
        # Un message qui cumule plusieurs défauts peut être refusé pour l'un ou
        # pour l'autre : seul le refus est exigé, et qu'il soit de ce niveau.
        assert error.value.reason in _PARSE_LEVEL, raw[:200]
        if refused.reason in ("too_large", "duplicate_field"):
            assert error.value.reason == refused.reason, raw[:200]
        return
    assert E._parse(raw) == expected, raw[:200]


@pytest.mark.parametrize("case", by_name("decode"))
def test_the_oracle_agrees_with_the_corpus(case):
    """L'oracle n'est pas juge et partie : il doit lui-même suivre le corpus."""
    raw = wire_bytes(case["wire"])
    if case["name"] == "depth_100000":
        pytest.skip("l'oracle est récursif : hors de portée, couvert par depth_1000")
    reasons = case.get("reject", {}).get("reason", [])
    reasons = {reasons} if isinstance(reasons, str) else set(reasons)

    if reasons & _PARSE_LEVEL:
        with pytest.raises(Refused) as refused:
            oracle(raw)
        assert refused.value.reason in reasons
    else:
        parsed = oracle(raw)
        if "accept" in case and "payload" in case["accept"]:
            assert parsed["payload"] == case["accept"]["payload"]


@pytest.mark.parametrize("case", by_name("decode"))
def test_the_module_agrees_with_the_oracle_on_the_corpus(case):
    if case["name"] == "depth_100000":
        pytest.skip("l'oracle est récursif : hors de portée, couvert par depth_1000")
    assert_same_as_oracle(wire_bytes(case["wire"]))


# ── Messages tirés au hasard, puis abîmés ─────────────────────────────────────

_WORDS = [
    "a",
    "sku",
    "été",
    "😀",
    "[",
    "]",
    "{",
    "}",
    "[[[",
    "}]",
    '"',
    "\\",
    '\\"',
    "\\\\",
    "\n",
    "\t",
    "payload",
    '"payload":',
    ":",
    ",",
    " ",
    "\u2028",
    "\x7f",
    "0",
    "null",
]


def random_text(rng: random.Random) -> str:
    return "".join(rng.choice(_WORDS) for _ in range(rng.randint(0, 6)))


def random_value(rng: random.Random, depth: int = 0):
    roll = rng.random()
    if depth > 4 or roll < 0.45:
        return rng.choice(
            [
                None,
                True,
                False,
                0,
                -1,
                7,
                2.5,
                1e-3,
                12345678901234567890,
                random_text(rng),
                random_text(rng),
            ]
        )
    if roll < 0.75:
        return [random_value(rng, depth + 1) for _ in range(rng.randint(0, 4))]
    return {
        random_text(rng): random_value(rng, depth + 1) for _ in range(rng.randint(0, 4))
    }


def nested(levels: int):
    value: list = []
    for _ in range(levels - 1):
        value = [value]
    return value


def random_wire(rng: random.Random, deep: bool = False) -> str:
    """
    Une enveloppe valide, sous une des formes qu'un émetteur peut produire.
    Avec `deep`, sa charge utile frôle ou dépasse parfois les 64 niveaux.
    """
    kind = rng.choice(E.KINDS)
    members: dict = {
        "protocol_version": 1,
        "kind": kind,
        "request_id": rng.choice(["r1", "7f", "node-a:12"]),
    }
    if rng.random() < 0.5:
        members["source"] = rng.choice(
            [{}, {"plugin": "billing"}, {"node_id": "n1", "plugin": "billing"}]
        )
    if rng.random() < 0.5:
        members["trace_context"] = rng.choice([{}, {"traceparent": "00-ab-cd-01"}])
    if kind == "request":
        members["target"] = {"plugin": "inventory", "action": rng.choice(["a", '"'])}
        if rng.random() < 0.5:
            members["tenant_id"] = "acme"
    if kind == "error":
        members["error"] = {"code": "timeout", "message": random_text(rng)}
    if rng.random() < 0.3:
        members["extra"] = random_value(rng)
    if kind in ("request", "response") or rng.random() < 0.2:
        payload = {
            random_text(rng): random_value(rng) for _ in range(rng.randint(0, 5))
        }
        if rng.random() < 0.4:
            # Assez gros pour le chemin qui analyse `payload` à part.
            payload["blob"] = "x" * rng.randint(900, 2500)
        if deep and rng.random() < 0.15:
            # L'enveloppe et `payload` font deux niveaux : 62 de plus en font 64.
            payload["deep"] = nested(rng.choice([61, 62, 63, 64, 90]))
        members["payload"] = payload
    if rng.random() < 0.25:
        names = list(members)
        rng.shuffle(names)
        members = {name: members[name] for name in names}
    style = rng.random()
    if style < 0.6:
        return json.dumps(members, separators=(",", ":"), ensure_ascii=False)
    if style < 0.8:
        return json.dumps(members)
    return json.dumps(members, indent=rng.choice([None, 1]), ensure_ascii=True)


_INSERTS = [
    '"kind":"cancel",',
    '"payload":{},',
    '"tenant_id":"evil",',
    '"plugin":"q",',
    '"k\\u0069nd":"cancel",',
    '"payload":',
    '"payload" :',
    "[",
    "]",
    "{",
    "}",
    '"',
    "\\",
    ",",
    ":",
    " ",
    "\n",
    "\\ud83d",
    "\\ude00",
    "\\ud83d\\ude00",
    "\\u00e9",
    "NaN",
    "Infinity",
    "1e400",
    "01",
    "\t",
    "\x00",
    "é",
    "x" * 1100,
    "[" * 70,
    "]" * 70,
    '{"a":' * 66,
    '"a":1,"a":2,',
]


def damaged(rng: random.Random, text: str) -> str:
    for _ in range(rng.randint(0, 3)):
        where = rng.randint(0, len(text))
        roll = rng.random()
        if roll < 0.55:
            text = text[:where] + rng.choice(_INSERTS) + text[where:]
        elif roll < 0.75:
            text = text[:where] + text[where + rng.randint(1, 3) :]
        elif roll < 0.85:
            text = text[:where]
        else:
            other = rng.randint(0, len(text))
            low, high = sorted((where, other))
            text = text[:low] + text[low:high] * 2 + text[high:]
    return text


def test_random_valid_messages_are_read_like_the_oracle_reads_them():
    rng = random.Random(20261224)
    for _ in range(1500):
        raw = random_wire(rng).encode("utf-8")
        assert E._parse(raw) == oracle(raw)
        decode(raw)  # et les champs sont ceux d'une enveloppe valide


def test_random_damaged_messages_are_judged_like_the_oracle_judges_them():
    rng = random.Random(1224)
    outcomes = {"accepted": 0}
    for _ in range(4000):
        text = damaged(rng, random_wire(rng, deep=True))
        raw = text.encode("utf-8", errors="surrogatepass")
        assert_same_as_oracle(raw)
        try:
            decode(raw)
            outcomes["accepted"] += 1
        except EnvelopeError as error:
            outcomes[error.reason] = outcomes.get(error.reason, 0) + 1

    # Le tirage couvre bien chaque issue, et `decode` ne lève rien d'autre.
    assert outcomes["accepted"] > 300
    assert set(outcomes) >= {"malformed", "too_deep", "duplicate_field"}


def test_short_paths_only_accept_what_the_reference_parse_accepts():
    """
    `_members` a deux chemins courts ; `_members_exact` fait foi. Même résultat
    ou même refus, sur des messages abîmés de toutes tailles.
    """
    rng = random.Random(7)
    for _ in range(4000):
        text = damaged(rng, random_wire(rng, deep=True))
        try:
            expected = E._members_exact(text, E._WS(text, 0).end())
        except (ValueError, RecursionError) as error:
            with pytest.raises(type(error)):
                E._members(text)
            continue
        assert E._members(text) == expected


def test_canonical_messages_never_need_the_reference_parse(monkeypatch):
    """Ce que `encode` émet passe par un chemin court, petit ou gros message."""
    calls = []
    exact = E._members_exact
    monkeypatch.setattr(
        E, "_members_exact", lambda *a: calls.append(a) or exact(*a), raising=True
    )
    small = Envelope("request", "r1", {"a": [1, {"b": 2}]}, "inventory", "reserve")
    large = small._replace(payload={"rows": [{"id": i} for i in range(400)]})
    blob = Envelope("response", "r1", {"blob": "x" * 20000})
    failure = Envelope("error", "r1", error_code="timeout", error_message="trop tard")

    for envelope in (small, large, blob, failure):
        raw = encode(envelope)
        assert decode(raw) == envelope

    assert len(encode(large)) > E._SPLIT_ABOVE > len(encode(small))
    assert calls == []


def test_a_large_message_does_not_pay_one_python_call_per_payload_object(monkeypatch):
    """Le crochet ne voit que les objets de l'en-tête, pas ceux de `payload`."""
    seen = []
    unique = E._unique
    strict = json.JSONDecoder(
        object_pairs_hook=lambda pairs: seen.append(1) or unique(pairs),
        parse_constant=E._reject_constant,
    ).raw_decode
    monkeypatch.setattr(E, "_STRICT", strict)
    raw = encode(
        Envelope(
            "request",
            "r1",
            {"rows": [{"id": i} for i in range(400)]},
            "inventory",
            "reserve",
            source_plugin="billing",
        )
    )

    decode(raw)

    assert len(seen) == 3  # l'enveloppe, `source`, `target`


# ── Profondeur et demi-couples, mesurés sur les octets ────────────────────────


def depth_of(value) -> int:
    if isinstance(value, dict):
        return 1 + max((depth_of(item) for item in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((depth_of(item) for item in value), default=0)
    return 0


def test_depth_measured_on_bytes_is_the_depth_of_the_document():
    rng = random.Random(64)
    for _ in range(1500):
        inner = random_value(rng)
        wraps = rng.choice([0, 3, 55, 58, 60, 61, 62, 63, 64, 70])
        value = inner
        for _ in range(wraps):
            value = [value] if rng.random() < 0.5 else {random_text(rng): value}
        document = {"pad": "[{" * 70, "v": value}
        style = rng.random()
        if style < 0.5:
            text = json.dumps(document, separators=(",", ":"), ensure_ascii=False)
        elif style < 0.8:
            text = json.dumps(document)
        else:
            text = json.dumps(document, indent=1)

        assert E._scan(text.encode("utf-8")) is (depth_of(document) > 64), text[:300]


@pytest.mark.parametrize(
    "inside, deep",
    [
        ('"]"', False),
        ('"["', False),
        ('"\\""', False),
        ('"\\"]"', False),
        ('"\\\\"', False),
        ('"\\\\", "]"', False),
        ('"\\\\\\""', False),
        ('"\\\\\\"]"', False),
        ('"\\\\\\\\"', False),
        ('"a\\nb"', False),
        ('"\\u005b"', False),
        ("[]", True),
        ('"\\\\", []', True),
        ('"\\"", {}', True),
        ('"]\\"[", [1]', True),
    ],
)
def test_depth_with_escapes_next_to_brackets(inside, deep):
    """64 niveaux autour de `inside` : seul un vrai conteneur en fait 65."""
    raw = ("[" * 64 + inside + "]" * 64).encode()

    json.loads(raw)
    assert E._scan(raw) is deep


_ESCAPE_PIECES = [
    "\\ud83d",
    "\\ude00",
    "\\uD800",
    "\\uDFFF",
    "\\udbff",
    "\\udc00",
    "\\\\",
    "\\u00e9",
    "\\n",
    '\\"',
    "a",
    " ",
    "\\ud7ff",
    "\\ue000",
    "u",
    "d83d",
]


def test_lone_surrogate_escapes_are_found_like_the_oracle_finds_them():
    rng = random.Random(0xD800)
    head = '{"protocol_version":1,"kind":"response","request_id":"r1","payload":{"t":"'
    verdicts = set()
    for _ in range(4000):
        body = "".join(rng.choice(_ESCAPE_PIECES) for _ in range(rng.randint(0, 7)))
        raw = (head + body + '"}}').encode()
        assert_same_as_oracle(raw)
        try:
            oracle(raw)
            verdicts.add(True)
        except Refused:
            verdicts.add(False)
    assert verdicts == {True, False}


# ── Encodage ──────────────────────────────────────────────────────────────────


def request(payload, **fields) -> Envelope:
    return Envelope("request", "r1", payload, "inventory", "reserve", **fields)


def test_encoding_is_compact_and_puts_the_payload_last():
    raw = encode(
        request(
            {"a": 1, "ville": "été"},
            source_plugin="billing",
            tenant_id="acme",
            deadline_unix_ms=5,
            traceparent="00-ab-cd-01",
        )
    )

    assert raw == (
        b'{"protocol_version":1,"kind":"request","request_id":"r1",'
        b'"source":{"plugin":"billing"},"trace_context":{"traceparent":"00-ab-cd-01"},'
        b'"target":{"plugin":"inventory","action":"reserve"},"deadline_unix_ms":5,'
        b'"tenant_id":"acme","payload":{"a":1,"ville":"\xc3\xa9t\xc3\xa9"}}'
    )


def test_absent_optional_fields_are_not_written():
    assert encode(Envelope("cancel", "r1")) == (
        b'{"protocol_version":1,"kind":"cancel","request_id":"r1"}'
    )
    assert b"deadline" not in encode(request({}))


def test_fields_of_another_kind_are_not_written():
    raw = encode(
        Envelope(
            "response",
            "r1",
            {"ok": True},
            target_plugin="inventory",
            tenant_id="acme",
            deadline_unix_ms=9,
            error_code="timeout",
        )
    )

    assert json.loads(raw) == {
        "protocol_version": 1,
        "kind": "response",
        "request_id": "r1",
        "payload": {"ok": True},
    }


class _NotJson:
    pass


def _circular() -> dict:
    loop: dict = {}
    loop["self"] = loop
    return loop


@pytest.mark.parametrize(
    "payload",
    [
        {"x": float("nan")},
        {"x": float("inf")},
        {"x": _NotJson()},
        {"x": {1, 2}},
        {"x": b"bytes"},
        {("a", "b"): 1},
        _circular(),
    ],
    ids=["nan", "inf", "object", "set", "bytes", "tuple_key", "circular"],
)
def test_a_payload_that_is_not_json_is_refused(payload):
    with pytest.raises(EnvelopeError) as refused:
        encode(request(payload))

    assert (refused.value.reason, refused.value.field) == ("invalid_field", "payload")


@pytest.mark.parametrize(
    "envelope, field",
    [
        (request({"t": "a\ud800"}), "payload"),
        (request({"\udfff": 1}), "payload"),
        (request({"l": [{"deep": "\ud83d"}]}), "payload"),
        (request({}, tenant_id="a\ud800"), "tenant_id"),
        (request({}, source_plugin="\udc00"), "source.plugin"),
        (
            Envelope("error", "r1", error_code="internal", error_message="é\ud83d"),
            "error.message",
        ),
        (Envelope("cancel", "r1", traceparent="\ude00"), "trace_context.traceparent"),
        (Envelope("cancel", "r1", tracestate="é\udfff"), "trace_context.tracestate"),
    ],
)
def test_a_lone_surrogate_is_refused_wherever_it_is(envelope, field):
    """UTF-8 ne sait pas l'écrire : refusé à l'émission, avec le champ en cause."""
    with pytest.raises(EnvelopeError) as refused:
        encode(envelope)

    assert (refused.value.reason, refused.value.field) == ("invalid_field", field)


def test_a_valid_surrogate_pair_is_one_character_and_is_written():
    envelope = Envelope("error", "r1", error_code="internal", error_message="😀")

    assert decode(encode(envelope)) == envelope


@pytest.mark.parametrize("payload", [[1], "x", 3, None, True, ()])
def test_a_payload_that_is_not_an_object_is_refused(payload):
    with pytest.raises(EnvelopeError) as refused:
        encode(request(payload))

    assert (refused.value.reason, refused.value.field) == ("invalid_field", "payload")


def test_a_payload_nested_beyond_the_interpreter_stack_is_refused_as_too_deep():
    value: list = []
    for _ in range(100_000):
        value = [value]

    with pytest.raises(EnvelopeError) as refused:
        encode(request({"v": value}))

    assert refused.value.reason == "too_deep"


def test_what_is_encoded_is_read_back_identically():
    rng = random.Random(3)
    for _ in range(600):
        payload = {
            random_text(rng): random_value(rng) for _ in range(rng.randint(0, 5))
        }
        if rng.random() < 0.3:
            payload["blob"] = "é[" * rng.randint(400, 1500)
        envelope = request(
            payload,
            source_node_id=rng.choice([None, "node-a"]),
            source_plugin=rng.choice([None, "billing"]),
            deadline_unix_ms=rng.choice([0, 1, 1798000000000]),
            tenant_id=rng.choice([None, "acme", "société"]),
            traceparent=rng.choice([None, "00-ab-cd-01"]),
            tracestate=rng.choice([None, "vendor=1"]),
        )

        raw = encode(envelope)

        assert decode(raw) == envelope
        assert oracle(raw)["payload"] == payload
        assert b"\n" not in raw


def test_the_refusal_says_why_and_where():
    with pytest.raises(EnvelopeError) as refused:
        decode(
            b'{"protocol_version":1,"kind":"request","request_id":"r1","payload":{}}'
        )
    error = refused.value

    assert (error.reason, error.field, error.code) == (
        "missing_field",
        "target",
        "invalid_argument",
    )
    assert str(error) == "missing_field (target)"
    assert isinstance(error, ValueError)


def test_decode_accepts_a_bytearray():
    raw = bytearray(encode(request({"a": "\\[x]"})))

    assert decode(raw).payload == {"a": "\\[x]"}


def test_the_normalised_form_lists_every_field_of_the_kind():
    assert Envelope("cancel", "r1").as_dict() == {
        "protocol_version": 1,
        "kind": "cancel",
        "request_id": "r1",
        "source": {"node_id": None, "plugin": None},
        "trace_context": {"traceparent": None, "tracestate": None},
    }
    assert set(request({}).as_dict()) == {
        "protocol_version",
        "kind",
        "request_id",
        "source",
        "trace_context",
        "target",
        "deadline_unix_ms",
        "tenant_id",
        "payload",
    }


# ── Module feuille ────────────────────────────────────────────────────────────


def test_the_module_imports_the_standard_library_only():
    tree = ast.parse(Path(E.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "import relatif"
            imported.add((node.module or "").split(".")[0])

    assert imported == {"__future__", "json", "re", "typing"}


def test_the_module_loads_from_its_file_without_importing_xcore():
    probe = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location('envelope_probe', sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "sys.modules['envelope_probe'] = module\n"
        "spec.loader.exec_module(module)\n"
        "raw = module.encode(module.Envelope('cancel', 'r1'))\n"
        "assert module.decode(raw).kind == 'cancel'\n"
        "print(','.join(n for n in ('xcore', 'fastapi', 'pydantic') if n in sys.modules))\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", probe, E.__file__],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""
