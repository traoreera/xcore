# 🗺️ XCore Roadmap Progress

This document outlines the current state of the XCore framework relative to the goals defined in the V1 to V5 roadmap.

## 📊 Global Summary

| Version | Focus | State | Progress |
| :--- | :--- | :--- | :--- |
| **V1** | Kernel Foundation | **Completed** | 100% |
| **V2** | Industrialization | **Completed** | 100% |
| **V3** | Distribution (installation option — ADR-029) | **Preparation** | 0% of distributed-runtime scope (reference envelope aside) |
| **V4** | Cloud Native | **Conceptual** | 5% |
| **V5** | AI Native Intelligence | **Conceptual** | 0% |

---

## 🚀 V1 — Kernel Foundation
**Goal: Build a solid plugin-first framework.**

| Feature | State | Location / Note |
| :--- | :---: | :--- |
| Plugin Loader | ✅ | `xcore/kernel/runtime/loader.py` |
| Lifecycle Manager | ✅ | `xcore/kernel/runtime/lifecycle.py` |
| Service Container (DI) | ✅ | `xcore/services/container.py` |
| Plugin Manifest (`plugin.yaml`) | ✅ | `xcore/kernel/security/validation.py` |
| Trusted Plugins | ✅ | `xcore/kernel/runtime/activator.py` |
| Sandbox Plugins | ✅ | `xcore/kernel/sandbox/` |
| Internal IPC | ✅ | `xcore/kernel/sandbox/ipc.py` |
| Event Bus (XBus) | ✅ | `xcore/kernel/events/bus.py` |
| Centralized Configuration | ✅ | `xcore/configurations/` |
| System Permissions | ✅ | `xcore/kernel/permissions/` |
| Hooks & Middleware | ✅ | `xcore/kernel/runtime/middlewares/` |
| AST Security Scanner | ✅ | `xcore/kernel/security/validation.py` |

---

## ⚡ V2 — Industrialization
**Goal: Harden the runtime and prepare for distributed architectures.**

| Feature | State | Location / Note |
| :--- | :---: | :--- |
| ExecutionMode.EPHEMERAL | ✅ | `xcore/kernel/runtime/ephemeral_handler.py` |
| Warm Pool Plugins | ✅ | `xcore/kernel/runtime/warm_pool.py` |
| Schema Registry | ✅ | `xcore/kernel/schema/registry.py` |
| Automatic Contract Validation | ✅ | `xcore/kernel/schema/checker.py` |
| Full OpenTelemetry | ✅ | Real `TracerProvider` (console/OTLP-HTTP) — `xcore/kernel/observability/tracing.py` |
| Distributed Tracing | ✅ | W3C traceparent propagated across HTTP entry + sandbox IPC — `http_middleware.py`, `sandbox/ipc.py` |
| Prometheus Metrics | ✅ | `xcore/kernel/observability/metrics.py` |
| Private Plugin Registry | ✅ | `xcore/registry/index.py` |
| Advanced Hot Cache | ✅ | Tiered backend (memory L1 + Redis L2) — `xcore/services/cache/backends/tiered.py` |
| Loader Optimizations | ✅ | Topological sort by waves implemented |

**V2 maintenance — continuous since 2026-12-31 (ADR-029)**: the window that was to close on 2026-12-31 is replaced by maintenance with no end date. V2 remains **the** runtime and the `2.x` line keeps receiving regular updates (fixes, performance, security, documentation); V3 is an installation option on top of it, not its successor. Production issues are still handled in `2.x` releases; see `CHANGELOG.md` for the patch history.

---

## 🌐 V3 — Distribution
**Goal: Scale out beyond a single process.**

**Status snapshot (2026-12-31): design, plus the reference envelope; distributed-runtime implementation has not started.** The previous 25% estimate is withdrawn because no denominator or completion criteria supported it. **One piece of V3 is written**: the versioned logical envelope settled in ADR-005 has its Python reference implementation (`xcore/kernel/protocol/envelope.py`) and its shared corpus (`tests/fixtures/envelope/`) — and it is **not wired**: no message travels in that form yet and the sandbox channel format is unchanged. Everything else is absent: no Rust crate, no native build chain, no cluster transport. A Rust build scaffold was briefly added and then **removed** — it carried no capability and made it look like Phase 1 had started. Since **2026-12-31** (ADR-029), V3 is an **installation option**: `2.x` maintenance is continuous, Phase 1 no longer waits for a window to close, and no phase removes the Python path.

**V3 design documentation is three files, no more**: the normative [`V3_NATIVE_RUNTIME_SPEC.md`](V3_NATIVE_RUNTIME_SPEC.md) is the source for the intended architecture; [`V3_DESIGN.md`](V3_DESIGN.md) derives the target (rationale for Rust, architecture, Python↔Rust boundary, distributed semantics, security, threat model, plugin compatibility); [`V3_DECISIONS.md`](V3_DECISIONS.md) is the single source for anything with a status (ADR register, assumed deviations from the specification, open questions per phase, phases and exit criteria, performance baseline). The [MkDocs overview](../doc/advanced/v3-runtime.md) is a public introduction.

**Technical specification (2026-09-28)**: `roadmap/V3_NATIVE_RUNTIME_SPEC.md` defines Python as the control plane (plugins, SDK, API, orchestration) and a Rust native runtime (`xcore-runtime`, embedded via PyO3) for cluster membership, inter-node transport, routing, distributed XBus, circuit breaking, and failover. The table below separates existing single-node foundations from the still-unimplemented distribution scope.

| Feature | State | Location / Note |
| :--- | :---: | :--- |
| Versioned logical envelope (ADR-005) | ⚠️ | Python reference implementation `xcore/kernel/protocol/envelope.py` + shared corpus `tests/fixtures/envelope/` (283 decode cases, 24 encode, 7 deadline). **Not wired**: the sandbox channel format is unchanged; wiring it as-is would slow the V2 default path down (×3 encode / ×5 decode on a small message) |
| Wire codec and transport | ❌ | Open — ADR-006; the logical envelope does not presume the codec |
| Protocol version format | ❌ | Open — ADR-025, gap **E2**; `protocol_version: 1` is provisional |
| Static Federation | ❌ | Not implemented |
| FederatedHandler | ❌ | Not implemented |
| Inter-node Routing | ❌ | Not implemented |
| Cluster IPC | ❌ | Not implemented |
| Distributed Event Bus | ❌ | Not implemented |
| Local tenant-isolation foundation | ✅ | Authenticated request context and tenant-aware wrappers in `xcore/kernel/tenancy/`; local scope only |
| Tenant context across nodes | ❌ | Required by spec §§9 and 38; no inter-node transport yet |
| AgentBase IA | ❌ | Not implemented |
| Hot Reload Plugins | ✅ | Existing Python capability via `PluginLoader.reload`; not a distributed V3 milestone |
| Service Hot-Swap | ⚠️ | Partially supported via reload and dynamic Registry; not a distributed V3 milestone |
| Circuit Breaker | ❌ | Not implemented |
| Failover | ❌ | Not implemented |

---

## ☁️ V4 — Cloud Native Platform
**Goal: Transform XCore into a full platform.**

| Feature | State | Location / Note |
| :--- | :---: | :--- |
| Public Marketplace | ⚠️ | Basic client present (`xcore/marketplace/`) |
| Cluster Manager | ❌ | Planned |
| Auto-scaling | ❌ | Planned |
| Plugin Store | ❌ | Planned |
| XCore Hub | ❌ | Planned |

---

## 🤖 V5 — AI Native Intelligence
**Goal: Make XCore an AI-native platform.**

| Feature | State | Location / Note |
| :--- | :---: | :--- |
| Integrated Kernel XMind | ❌ | Conceptual |
| Distributed Agents | ❌ | Conceptual |
| Native MCP | ❌ | Conceptual |
| AI Service Discovery | ❌ | Conceptual |

---

## 🔍 Technical Analysis (Snapshot 2026-12-09)

### Strengths
- **Advanced Runtime (V2)**: Support for ephemeral plugins with Warm Pool is a major technical achievement, enabling minimal "cold start" latency.
- **Security & Performance**: Recent optimizations on the EventBus and the permission engine have successfully reduced latency on the critical path.
- **Observability (V2)**: Real OpenTelemetry SDK + end-to-end W3C trace propagation (HTTP → plugin calls → sandbox IPC) now closes out V2's last two ⚠️ items.
- **Local tenant isolation (foundation for V3)**: HTTP requests are bound to an authenticated tenant claim, request context is propagated and reset, and tenant-aware service wrappers provide local isolation. Cross-node tenant propagation remains unimplemented and is a V3 requirement.
- **Plugin lifecycle hardening (V2, v2.6.0)**: persistent enable/disable state (`PluginStateStore`) that survives restarts, forced resource cleanup on unload (scheduler jobs, health checks, event/hook subscriptions, exported services — previously leaked silently), and an HTTP control surface (`/plugins/ipc/registry|enable|disable|audit|events`) with an IPC-call and event/hook audit trail. See `CHANGELOG.md` [2.6.0].
- **Dependency hygiene (v2.7.0)**: core `dependencies` reduced to what `import xcore` and the zero-config boot path actually need; backend-specific packages (DB drivers, Redis, Celery, Alembic, OTLP exporter) moved to opt-in extras, closing a gap where `prometheus-client` was imported by core runtime code but only ever available via dev dependencies. See `CHANGELOG.md` [2.7.0].
- **Sandbox hardening (v2.6.1/v2.6.2)**: 3 confirmed sandbox-escape techniques (`asyncio.create_subprocess_exec`/`_shell`, `__subclasses__()` walk to an already-loaded `subprocess.Popen`, dynamic `import posix`) found via dynamic testing and fixed by patching the dangerous objects directly rather than only gating imports by name — see `reports/sandbox_dynamic_security_analysis_2026-09-28.md`. Separately, an unspecified `execution_mode` in `plugin.yaml` now defaults to `sandboxed` instead of the `trusted`-equivalent `legacy` — fail-closed instead of fail-open. See `CHANGELOG.md` [2.6.1]/[2.6.2].
- **Full security audit + remediation (v2.9.x, PRs #321–#327)**: deep review of kernel, sandbox, tenancy and services (`AUDIT.md` tracker). Closed several sandbox escape vectors (`__main__`/worker imports exposing `builtins_open`, `asyncio.*` attribute access to `os`/`socket`/`subprocess`, unfiltered `manifest.env`, unsigned plugin `venv/bin/python` interpreter), require a valid authenticated tenant claim and reject a conflicting `X-Tenant-ID`, added optional `app.admin_key` scoping for IPC admin routes, and introduced per-request `ipc_id`/`ipc_token` echo so forged worker responses written directly on fd 1 are dropped. The IPC message-authentication pattern implemented here is the same mechanism V3's wire protocol (§15/§25 of `V3_NATIVE_RUNTIME_SPEC.md`) will need for node-to-node trust — it is a proven in-repo precedent, not a new design problem.
- **Tenant isolation follow-up (current source tree)**: request-wide tenant/principal context, strict tenant-aware service wrappers, PostgreSQL-only DB isolation with schema checks, and tenant validation for explicit `KeyService` operations are covered in the current implementation and tests. These are single-node guarantees, not evidence that V3's inter-node tenant propagation is done.

### Known limitations to track in `2.x` maintenance
- **`self.tracer` / `self.metrics` / `self.health` are `None` inside ephemeral/sandboxed plugins** — no `PluginContext` is injected in `sandbox/worker.py`. Automatic supervisor-level tracing still covers those calls; only plugin-authored custom spans/metrics inside ephemeral code are affected. See `doc/observability/observability.md`.
- **Tiered cache has no cross-node invalidation push** — L1 staleness is bounded by `ttl`, not eliminated. Acceptable trade-off, documented in `doc/services/cache.md`.
- **`ExecutionMode.LEGACY` is still functionally a pure alias of `TRUSTED`**, and can still be requested explicitly (`execution_mode: legacy` in `plugin.yaml`) — only the *implicit* default changed (v2.6.2), the enum value itself was not retired. `LagacyActivator` (note the typo) remains dead code, raising `NotImplementedError` unconditionally — harmless (never instantiated: `PluginLoader` maps `ExecutionMode.LEGACY` to `TrustedActivator()`) but worth deleting in a future cleanup pass.
- **Trusted Python plugins are not sandboxed by tenant wrappers** — the wrappers no longer publicly delegate to raw DB/cache/scheduler APIs, and unsupported DB isolation fails closed; internal Python attributes are still accessible to trusted code, which remains within the process trust boundary. V3 must separately authenticate nodes and propagate tenant context across the wire.
- **`app.admin_key` is opt-in** — deployments that don't set it keep the historical single-key behavior for IPC admin routes. Set it to separate call credentials from administration credentials.

### High-Priority Workstreams (V3, alongside `2.x` maintenance)
1. **Phase 1 — Native Core**: deliver the Rust runtime crate, Python bindings, native IPC abstraction, serialization and benchmark baseline as an installable option (ADR-029), the Python path staying the default.
2. **Transport and federation**: implement node identity, connection management, remote calls, static federation and inter-node routing.
3. **Distributed behavior**: propagate authenticated tenant context and XBus events across nodes; then add circuit breaking, retry, failover and backpressure.
4. **Production gate**: complete the spec's integration, failure, chaos, compatibility, security, observability and load tests before calling V3 production-ready.
