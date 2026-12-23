"""Chemin d'appel fusionné — mêmes étages, mêmes décisions que la chaîne générique.

`FusedCallPath` exécute les sept middlewares intégrés et le dispatch dans une
seule coroutine. La chaîne générique reste la RÉFÉRENCE : ce fichier compare les
deux sur des centaines de scénarios tirés au hasard, et vérifie que tout ce qui
est observable coïncide — résultats, exceptions, arguments reçus par le plugin,
contexte (tenant, principal), métriques, spans, journaux d'audit et messages de
log.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from types import SimpleNamespace

import pytest

from xcore.configurations.sections import PluginConfig, ServicesConfig, TenancyConfig
from xcore.kernel.api.auth import (
    get_current_principal,
    register_auth_backend,
    unregister_auth_backend,
)
from xcore.kernel.context import KernelContext
from xcore.kernel.events.bus import EventBus
from xcore.kernel.events.hooks import HookManager
from xcore.kernel.middlewares.middleware import Middleware
from xcore.kernel.observability.health import HealthChecker
from xcore.kernel.observability.metrics import MetricsRegistry
from xcore.kernel.observability.tracing import Tracer
from xcore.kernel.runtime.fused_call import BUILTIN_CHAIN, FusedCallPath
from xcore.kernel.runtime.middlewares import MiddlewarePipeline, TracingMiddleware
from xcore.kernel.runtime.supervisor import PluginSupervisor
from xcore.kernel.sandbox.limits import RateLimitConfig
from xcore.kernel.tenancy.services import _current_tenant_id
from xcore.registry.index import PluginRegistry
from xcore.services.container import ServiceContainer

# ── Banc : deux supervisors identiques, l'un fusionné, l'autre non ──────────


async def _boot(tmp_path, *, fused: bool, tenancy: TenancyConfig | None = None):
    directory = tmp_path / ("fused" if fused else "generic")
    directory.mkdir(parents=True, exist_ok=True)
    config = PluginConfig(
        directory=str(directory),
        secret_key=b"k",
        strict_trusted=False,
        fused_call_path=fused,
    )
    config.tenancy = tenancy or TenancyConfig()
    ctx = KernelContext(
        config=config,
        services=ServiceContainer(ServicesConfig()),
        registry=PluginRegistry(),
        events=EventBus(),
        hooks=HookManager(),
        metrics=MetricsRegistry(),
        tracer=Tracer("diff"),
        health=HealthChecker(),
    )
    supervisor = PluginSupervisor(ctx)
    await supervisor.boot()
    return supervisor


class FakeHandler:
    """Un plugin scripté : chaque appel consomme le comportement suivant."""

    def __init__(self, name: str, spec: dict) -> None:
        self.manifest = SimpleNamespace(
            name=name,
            runtime=SimpleNamespace(
                retry=SimpleNamespace(
                    max_attempts=spec["max_attempts"], backoff_seconds=0.0
                )
            ),
            allowed_callers=spec["allowed_callers"],
            permissions=spec["permissions"],
        )
        self._script = list(spec["script"])
        self._action_perms = spec["action_perms"]
        self._action_groups = spec["action_groups"]
        self.seen: list[tuple] = []

    async def call(self, action: str, payload: dict):
        self.seen.append(
            (action, dict(payload), _current_tenant_id.get(), get_current_principal())
        )
        step = self._script.pop(0) if self._script else ("dict", {"status": "ok"})
        kind, value = step
        if kind == "raise":
            raise value
        if kind == "yield":
            await asyncio.sleep(0)
        return value

    def get_action_permissions(self, action: str) -> list[str]:
        return list(self._action_perms.get(action, []))

    def get_action_permission_groups(self, action: str) -> list[list[str]]:
        return [list(g) for g in self._action_groups.get(action, [])]


def _install(supervisor: PluginSupervisor, name: str, spec: dict) -> FakeHandler:
    handler = FakeHandler(name, spec)
    supervisor._loader._handlers[name] = handler
    supervisor._permissions.load_from_manifest(name, spec["permissions"])
    supervisor._rate.register(
        name, RateLimitConfig(calls=spec["rate_calls"], period_seconds=60)
    )
    return handler


# ── Générateur de scénarios ─────────────────────────────────────────────────

ACTIONS = ["read", "write", "admin", "open"]
ROLES = ["viewer", "editor", "owner", "root"]


def _random_step(rng: random.Random):
    return rng.choice(
        [
            ("dict", {"status": "ok"}),
            ("dict", {"status": "ok", "data": [1, 2]}),
            ("yield", {"status": "ok", "after": "yield"}),
            ("dict", {"status": "error", "code": "timeout", "msg": "slow"}),
            ("dict", {"status": "error", "code": "timeout"}),
            ("dict", {"status": "error", "code": "business", "msg": "no"}),
            ("dict", "a-string"),
            ("dict", None),
            ("dict", [1, 2, 3]),
            ("raise", ValueError("boom")),
            ("raise", RuntimeError("plugin in state failed")),
            ("raise", KeyError("missing")),
        ]
    )


def _random_spec(rng: random.Random) -> dict:
    permissions = rng.choice(
        [
            [{"resource": "*", "actions": ["*"], "effect": "allow"}],
            [{"resource": "*", "actions": ["*"], "effect": "allow"}],
            [{"resource": "read", "actions": ["execute"], "effect": "allow"}],
            [{"resource": "res.*", "actions": ["*"], "effect": "allow"}],
            [
                {"resource": "*", "actions": ["*"], "effect": "allow"},
                {"resource": "admin", "actions": ["*"], "effect": "deny"},
            ],
            None,  # aucun bloc permissions : deny all
        ]
    )
    return {
        "max_attempts": rng.choice([1, 1, 1, 1, 2, 3, 0]),
        "allowed_callers": rng.choice(
            [["*"], [], ["billing"], ["Billing", "crm"], None, "not-a-list", [1, 2]]
        ),
        "permissions": permissions,
        "rate_calls": rng.choice([1000, 1000, 1000, 1, 2]),
        "script": [_random_step(rng) for _ in range(12)],
        "action_perms": rng.choice(
            [{}, {}, {"write": ["editor"]}, {"admin": ["owner", "root"]}]
        ),
        "action_groups": rng.choice(
            [
                {},
                {},
                {"admin": [["owner"], ["root", "editor"]]},
                {"write": [["viewer"]]},
            ]
        ),
    }


def _random_call(rng: random.Random) -> dict:
    principal = rng.choice(
        [
            None,
            None,
            {"sub": "u1", "roles": ["viewer"]},
            {"sub": "u2", "roles": ["editor"], "permissions": ["owner"]},
            {"sub": "u3", "permissions": ["root", "editor"]},
            {},
        ]
    )
    return {
        "action": rng.choice(ACTIONS),
        "payload": rng.choice([{}, {"k": 1}, {"nested": {"a": [1]}}]),
        "resource": rng.choice([None, None, "res.item", "admin", "read"]),
        "caller": rng.choice([None, None, "billing", "crm", "intruder"]),
        "tenant_id": rng.choice(["default", "acme", None]),
        "token": rng.choice([None, None, "good-token", "bad-token"]),
        "principal": principal,
    }


class _Backend:
    """AuthBackend minimal : un jeton connu, un jeton qui fait échouer le décodage."""

    async def decode_token(self, token: str):
        if token == "good-token":
            return {"sub": "from-token", "roles": ROLES[:2], "tenant": "acme"}
        raise ValueError("token illisible")

    async def extract_token(self, request):
        return None

    async def has_permission(self, payload, permission: str) -> bool:
        return False


# ── Ce que l'on compare ─────────────────────────────────────────────────────


_RETRY_IN = re.compile(r"Réessaie dans [0-9.]+s")


def _without_clock(result):
    """
    Le refus du limiteur de débit annonce un délai calculé sur l'horloge
    (« Réessaie dans 59.99s ») : deux exécutions du même scénario ne
    l'arrondissent pas pareil dès que la machine met quelques millisecondes de
    plus entre deux appels. Ce n'est pas une différence entre les deux chemins.
    """
    if isinstance(result, dict) and result.get("code") == "rate_limit_exceeded":
        return {**result, "msg": _RETRY_IN.sub("Réessaie dans <t>s", result["msg"])}
    return result


async def _run(supervisor, name, calls) -> list:
    outcomes = []
    for call in calls:
        try:
            result = await supervisor.call(
                name,
                call["action"],
                call["payload"],
                resource=call["resource"],
                caller=call["caller"],
                tenant_id=call["tenant_id"],
                token=call["token"],
                principal=call["principal"],
            )
            outcomes.append(("ok", _without_clock(result)))
        except Exception as e:  # noqa: BLE001 - type et message sont comparés
            outcomes.append(("raise", type(e).__name__, str(e)))
        # rien ne doit fuir d'un appel au suivant
        assert get_current_principal() is None
        assert _current_tenant_id.get() == "default"
    return outcomes


def _observe(supervisor, name: str, handler: FakeHandler | None, logs: list) -> dict:
    metrics = supervisor._metrics.snapshot()
    return {
        "seen_by_plugin": handler.seen if handler else None,
        "counters": {
            k: v for k, v in metrics["counters"].items() if f"'plugin': '{name}'" in k
        },
        "latency_count": metrics["histograms"]["plugin_latency_seconds"]["count"],
        "spans": [
            (s["name"], s["status"], s["attributes"])
            for s in supervisor._tracer.export()
            if s["name"].startswith(f"{name}.")
        ],
        "permission_audit": [
            e
            for e in supervisor._permissions.audit_log(limit=100_000)
            if e["plugin"] == name
        ],
        "ipc_audit": [
            (
                e["plugin"],
                e["action"],
                e["caller"],
                e["tenant_id"],
                e["status"],
                e["code"],
            )
            for e in supervisor.ipc_audit(name, limit=100_000)
        ],
        "rate": supervisor._rate.stats(name),
        "logs": logs,
    }


def _logs(caplog) -> list:
    records = [
        (r.name, r.levelname, r.getMessage())
        for r in caplog.records
        if r.name.startswith("xcore")
    ]
    caplog.clear()
    return records


async def _compare(generic, fused, name, spec, calls, caplog) -> None:
    observed = []
    for supervisor in (generic, fused):
        handler = _install(supervisor, name, spec) if spec is not None else None
        caplog.clear()
        outcomes = await _run(supervisor, name, calls)
        observed.append((outcomes, _observe(supervisor, name, handler, _logs(caplog))))

    (out_generic, obs_generic), (out_fused, obs_fused) = observed
    assert out_fused == out_generic
    for key in obs_generic:
        assert obs_fused[key] == obs_generic[key], key


# ── Le différentiel ─────────────────────────────────────────────────────────

TENANCY_CASES = {
    "tenancy-off": None,
    "tenancy-on-enforce-ipc": TenancyConfig(enabled=True, enforce_ipc=True),
    "tenancy-on-no-ipc-check": TenancyConfig(enabled=True, enforce_ipc=False),
}


@pytest.mark.parametrize("case", list(TENANCY_CASES))
@pytest.mark.parametrize("with_backend", [False, True])
async def test_fused_path_matches_the_generic_chain(
    tmp_path, caplog, case, with_backend
):
    if with_backend:
        register_auth_backend(_Backend())
    try:
        tenancy = TENANCY_CASES[case]
        generic = await _boot(tmp_path, fused=False, tenancy=tenancy)
        fused = await _boot(tmp_path, fused=True, tenancy=tenancy)
        assert generic._fused is None
        assert fused._fused is not None and fused._fused.matches(fused._pipeline)

        rng = random.Random(f"{case}-{with_backend}")
        with caplog.at_level(logging.DEBUG, logger="xcore"):
            for i in range(250):
                spec = _random_spec(rng)
                calls = [_random_call(rng) for _ in range(rng.randint(1, 5))]
                await _compare(generic, fused, f"plugin{i}", spec, calls, caplog)
    finally:
        if with_backend:
            unregister_auth_backend()


async def test_unknown_plugin_is_answered_the_same_way(tmp_path, caplog):
    generic = await _boot(tmp_path, fused=False)
    fused = await _boot(tmp_path, fused=True)
    rng = random.Random(7)
    calls = [_random_call(rng) for _ in range(5)]
    await _compare(generic, fused, "ghost", None, calls, caplog)


# ── Exceptions qui traversent la chaîne ─────────────────────────────────────


async def _both(tmp_path):
    return await _boot(tmp_path, fused=False), await _boot(tmp_path, fused=True)


def _spec(**overrides) -> dict:
    spec = {
        "max_attempts": 1,
        "allowed_callers": ["*"],
        "permissions": [{"resource": "*", "actions": ["*"], "effect": "allow"}],
        "rate_calls": 1000,
        "script": [],
        "action_perms": {},
        "action_groups": {},
    }
    spec.update(overrides)
    return spec


CALL = {
    "action": "read",
    "payload": {},
    "resource": None,
    "caller": None,
    "tenant_id": "default",
    "token": None,
    "principal": None,
}


@pytest.mark.parametrize("stage", ["rate", "permissions", "action_permissions"])
async def test_an_unexpected_error_in_a_stage_propagates_identically(
    tmp_path, caplog, stage
):
    """Une erreur inattendue dans un étage traverse le span et sort telle quelle."""
    outcomes = []
    for supervisor in await _both(tmp_path):
        handler = _install(supervisor, "p", _spec())
        if stage == "rate":
            supervisor._rate.check = lambda name: (_ for _ in ()).throw(
                RuntimeError("rate store down")
            )
        elif stage == "permissions":
            supervisor._permissions.check = lambda *a: (_ for _ in ()).throw(
                RuntimeError("policy store down")
            )
        else:
            handler.get_action_permissions = lambda action: (_ for _ in ()).throw(
                RuntimeError("action map broken")
            )
        outcome = await _run(supervisor, "p", [CALL])
        spans = [(s["name"], s["status"]) for s in supervisor._tracer.export()]
        outcomes.append((outcome, spans, len(supervisor._ipc_audit)))

    assert outcomes[0] == outcomes[1]
    assert outcomes[0][0][0][0] == "raise"
    assert outcomes[0][1] == [("p.read", "error")]


async def test_cancellation_goes_through_both_paths(tmp_path):
    results = []
    for supervisor in await _both(tmp_path):
        started = asyncio.Event()

        class _Slow(FakeHandler):
            async def call(self, action, payload):
                started.set()
                await asyncio.sleep(60)

        handler = _Slow("p", _spec())
        supervisor._loader._handlers["p"] = handler
        supervisor._permissions.load_from_manifest("p", _spec()["permissions"])
        task = asyncio.create_task(supervisor.call("p", "read", {}))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        results.append(
            (
                get_current_principal(),
                _current_tenant_id.get(),
                [(s["name"], s["status"]) for s in supervisor._tracer.export()],
            )
        )

    assert results[0] == results[1] == (None, "default", [("p.read", "ok")])


# ── Quand le chemin fusionné s'efface ───────────────────────────────────────


class _Marker(Middleware):
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, plugin_name, action, payload, next_call, handler, **kw):
        self.calls += 1
        return await next_call(plugin_name, action, payload, handler, **kw)


class TestFallbackToTheGenericChain:
    async def test_it_is_built_for_the_default_chain(self, tmp_path):
        supervisor = await _boot(tmp_path, fused=True)
        assert [type(m) for m in supervisor.get_active_middlewares()] == list(
            BUILTIN_CHAIN
        )
        assert isinstance(supervisor._fused, FusedCallPath)

    async def test_the_configuration_can_turn_it_off(self, tmp_path):
        supervisor = await _boot(tmp_path, fused=False)
        assert supervisor._fused is None
        _install(supervisor, "p", _spec())
        assert (await supervisor.call("p", "read", {}))["status"] == "ok"

    @pytest.mark.parametrize("first", [False, True])
    async def test_a_registered_middleware_brings_the_generic_chain_back(
        self, tmp_path, first
    ):
        supervisor = await _boot(tmp_path, fused=True)
        _install(supervisor, "p", _spec())
        marker = _Marker()

        supervisor.register_middleware(marker, first=first)

        assert supervisor._fused is None
        assert (await supervisor.call("p", "read", {}))["status"] == "ok"
        assert marker.calls == 1

    async def test_a_pipeline_changed_behind_its_back_is_noticed(self, tmp_path):
        """`add_middleware` appelé directement sur la pipeline, sans passer par le supervisor."""
        supervisor = await _boot(tmp_path, fused=True)
        _install(supervisor, "p", _spec())
        marker = _Marker()

        supervisor._pipeline.add_middleware(marker)

        assert not supervisor._fused.matches(supervisor._pipeline)
        await supervisor.call("p", "read", {})
        assert marker.calls == 1

    async def test_a_replaced_pipeline_is_noticed(self, tmp_path):
        supervisor = await _boot(tmp_path, fused=True)
        _install(supervisor, "p", _spec())
        marker = _Marker()

        supervisor._pipeline = MiddlewarePipeline([marker], supervisor._dispatch)

        await supervisor.call("p", "read", {})
        assert marker.calls == 1

    async def test_a_subclassed_builtin_is_not_fused(self, tmp_path):
        class _MyTracing(TracingMiddleware):
            async def __call__(self, *args, **kwargs):
                return {"status": "ok", "by": "subclass"}

        supervisor = await _boot(tmp_path, fused=True)
        mws = supervisor.get_active_middlewares()
        mws[1] = _MyTracing(supervisor._tracer, supervisor._metrics)
        pipeline = MiddlewarePipeline(mws, supervisor._dispatch)

        assert FusedCallPath.build(supervisor, pipeline) is None

    async def test_a_replaced_dispatch_is_not_fused(self, tmp_path):
        supervisor = await _boot(tmp_path, fused=True)

        async def other_dispatch(plugin_name, action, payload, handler=None, **kw):
            return {"status": "ok", "by": "other"}

        pipeline = MiddlewarePipeline(
            supervisor.get_active_middlewares(), other_dispatch
        )

        assert FusedCallPath.build(supervisor, pipeline) is None

    async def test_a_shorter_chain_is_not_fused(self, tmp_path):
        supervisor = await _boot(tmp_path, fused=True)
        pipeline = MiddlewarePipeline(
            supervisor.get_active_middlewares()[1:], supervisor._dispatch
        )
        assert FusedCallPath.build(supervisor, pipeline) is None


# ── Briques du chemin d'appel ───────────────────────────────────────────────

ACTION_PLUGIN_SRC = """
from xcore.kernel.api.contract import TrustedBase
from xcore.sdk.decorators import action
from xcore.sdk.mixin.ipc import AutoDispatchMixin


class Plugin(AutoDispatchMixin, TrustedBase):
    @action("open")
    async def open_(self, payload):
        return {"status": "ok"}

    @action("write", permissions=["editor", "audit"])
    async def write(self, payload):
        return {"status": "ok"}

    @action("report", permission_groups=[["owner"], ["admin", "ops"]])
    async def report(self, payload):
        return {"status": "ok"}

    @action("both", permissions=["editor"], permission_groups=[["owner"]])
    async def both(self, payload):
        return {"status": "ok"}
"""


PLAIN_PLUGIN_SRC = """
from xcore.kernel.api.contract import TrustedBase


class Plugin(TrustedBase):
    async def handle(self, action, payload):
        return {"status": "ok"}
"""


async def _action_manager(tmp_path, src: str = ACTION_PLUGIN_SRC):
    from xcore.kernel.runtime.lifecycle import LifecycleManager

    plugin_dir = tmp_path / "ap"
    (plugin_dir / "src").mkdir(parents=True)
    (plugin_dir / "src" / "main.py").write_text(src)
    manifest = SimpleNamespace(
        name="ap",
        plugin_dir=plugin_dir,
        entry_point="src/main.py",
        resources=SimpleNamespace(timeout_seconds=10),
        env={},
        requires=[],
        extra={},
    )
    ctx = KernelContext(
        config=SimpleNamespace(tenancy=None),
        services=ServiceContainer(ServicesConfig()),
        registry=PluginRegistry(),
        events=EventBus(),
        hooks=HookManager(),
        health=HealthChecker(),
    )
    lm = LifecycleManager(manifest, ctx)
    await lm.load()
    return lm


class TestActionRequirements:
    """`get_action_requirements` : les deux exigences d'une action, en une recherche."""

    @pytest.mark.parametrize("name", ["open", "write", "report", "both", "unknown"])
    async def test_it_returns_what_the_two_getters_return(self, tmp_path, name):
        lm = await _action_manager(tmp_path)

        required, groups = lm.get_action_requirements(name)

        assert list(required) == lm.get_action_permissions(name)
        assert [list(g) for g in groups] == lm.get_action_permission_groups(name)

    async def test_declared_requirements(self, tmp_path):
        lm = await _action_manager(tmp_path)
        assert lm.get_action_requirements("write") == (["editor", "audit"], [])
        assert lm.get_action_requirements("report") == (
            [],
            [["owner"], ["admin", "ops"]],
        )
        assert lm.get_action_requirements("both") == (["editor"], [["owner"]])

    async def test_nothing_is_required_when_unavailable(self, tmp_path):
        from xcore.kernel.runtime.lifecycle import LifecycleManager

        lm = await _action_manager(tmp_path)
        assert lm.get_action_requirements("unknown") == ((), ())

        lm._instance = None
        assert lm.get_action_requirements("write") == ((), ())

        plain = await _action_manager(tmp_path / "plain", PLAIN_PLUGIN_SRC)
        assert isinstance(plain, LifecycleManager)
        assert plain.get_action_requirements("write") == ((), ())

    async def test_the_caller_cannot_alter_the_declared_requirements(self, tmp_path):
        lm = await _action_manager(tmp_path)
        required, groups = lm.get_action_requirements("both")
        required.append("tampered")
        groups.append(["tampered"])

        assert lm.get_action_requirements("both") == (["editor"], [["owner"]])

    @pytest.mark.parametrize(
        "name, principal, allowed",
        [
            ("open", None, True),
            ("write", None, False),
            ("write", {"roles": ["editor"]}, False),
            ("write", {"roles": ["editor"], "permissions": ["audit"]}, True),
            ("report", {"roles": ["owner"]}, True),
            ("report", {"roles": ["admin"]}, False),
            ("report", {"permissions": ["admin", "ops"]}, True),
            ("both", {"roles": ["editor"]}, False),
            ("both", {"roles": ["editor", "owner"]}, True),
        ],
    )
    async def test_the_middleware_decides_the_same_with_either_lookup(
        self, tmp_path, name, principal, allowed
    ):
        """Avec le handler réel (une recherche) comme avec un handler qui n'a que les deux getters."""
        from xcore.kernel.middlewares import ActionPermissionMiddleware

        lm = await _action_manager(tmp_path)
        legacy = SimpleNamespace(
            get_action_permissions=lm.get_action_permissions,
            get_action_permission_groups=lm.get_action_permission_groups,
        )
        mw = ActionPermissionMiddleware()

        fast = mw.refuse("ap", name, lm, principal)
        slow = mw.refuse("ap", name, legacy, principal)

        assert fast == slow
        assert (fast is None) is allowed


class TestIpcAuditJournal:
    """Le journal est stocké en tuples et rendu en dicts : ce que rend `ipc_audit()` ne change pas."""

    async def test_entries_keep_their_shape(self, tmp_path):
        supervisor = await _boot(tmp_path, fused=True)
        _install(
            supervisor,
            "p",
            _spec(script=[("dict", {"status": "error", "code": "business"})]),
        )

        await supervisor.call("p", "read", {}, caller=None, tenant_id="acme")
        await supervisor.call("p", "write", {}, tenant_id="acme")

        first, second = supervisor.ipc_audit("p")
        assert list(first) == [
            "plugin",
            "action",
            "caller",
            "tenant_id",
            "status",
            "code",
            "duration_ms",
            "timestamp",
        ]
        assert (first["plugin"], first["action"], first["status"], first["code"]) == (
            "p",
            "read",
            "error",
            "business",
        )
        assert (second["action"], second["status"], second["code"]) == (
            "write",
            "ok",
            None,
        )
        assert first["tenant_id"] == "acme" and first["caller"] is None
        assert first["duration_ms"] == round(first["duration_ms"], 2)
        assert first["timestamp"] <= second["timestamp"]

    async def test_filter_limit_and_order(self, tmp_path):
        supervisor = await _boot(tmp_path, fused=True)
        _install(supervisor, "a", _spec())
        _install(supervisor, "b", _spec())
        for i in range(5):
            await supervisor.call("a", f"act{i}", {})
            await supervisor.call("b", f"act{i}", {})

        assert [e["action"] for e in supervisor.ipc_audit("a", limit=3)] == [
            "act2",
            "act3",
            "act4",
        ]
        assert len(supervisor.ipc_audit(limit=100)) == 10
        assert supervisor.ipc_stats()["by_plugin"]["a"]["calls"] == 5
        assert supervisor.ipc_stats()["entries"] == 10


# ── Configuration ───────────────────────────────────────────────────────────


class TestConfigurationKey:
    """`plugins.fused_call_path` : lue par le loader, pas signalée comme inconnue."""

    def _load(self, tmp_path, body: str):
        from xcore.configurations.loader import ConfigLoader

        cfg = tmp_path / "integration.yaml"
        cfg.write_text(body)
        return ConfigLoader.load(str(cfg))

    def test_it_is_on_by_default(self, tmp_path):
        assert self._load(tmp_path, "plugins: {}\n").plugins.fused_call_path is True

    def test_it_can_be_turned_off(self, tmp_path):
        config = self._load(tmp_path, "plugins:\n  fused_call_path: false\n")
        assert config.plugins.fused_call_path is False

    def test_it_is_a_known_key(self):
        from xcore.configurations.loader import unknown_config_keys

        assert unknown_config_keys({"plugins": {"fused_call_path": False}}) == []

    async def test_the_loaded_value_reaches_the_supervisor(self, tmp_path):
        on = await _boot(tmp_path / "on", fused=True)
        off = await _boot(tmp_path / "off", fused=False)
        assert on._fused is not None
        assert off._fused is None
