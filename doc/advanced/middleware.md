---
title: Middleware Pipeline
description: Understanding the request flow and the compiled middleware pipeline in Xcore.
icon: material/graph-outline
---

# Middleware Pipeline

Xcore uses a **compiled middleware pipeline** to process every call to a plugin. This pipeline ensures that security, observability, and reliability features are applied consistently and efficiently across the entire ecosystem.

---

### Key Concepts

#### The Execution Flow
When `xcore.plugins.call()` is invoked, the request travels through a series of nested middlewares before finally reaching the plugin's `handle()` method.

```mermaid
graph TD
    A[Supervisor.call] --> M1[IPC Auth]
    M1 --> M2[Tracing]
    M2 --> M3[Rate Limit]
    M3 --> M4[Auth Resolver]
    M4 --> M5[Action Permissions]
    M5 --> M6[Permissions]
    M6 --> M7[Retry]
    M7 --> D[Final Dispatch]
    D --> P[Plugin.handle]
```

#### Compiled for Performance
To minimize overhead during high-frequency calls, Xcore **compiles** the pipeline at boot time into a single chain of nested closures. This avoids the overhead of iterating over lists or repeatedly resolving function names during the request flow.

#### The Fused Call Path
As long as the pipeline is exactly the seven standard middlewares below, in their default order, Xcore does not walk the chain at all: it runs the same seven stages, in the same order, inside **one coroutine** (`FusedCallPath`). Each stage is still decided by its own middleware — the fused path only removes the plumbing between them (one coroutine frame and one `**kwargs` dict per stage), which cost more than the checks themselves.

| Call to a trusted plugin | Generic chain | Fused path |
|--------------------------|---------------|------------|
| Handler that never suspends | 1× | about 0.43× |
| Handler that suspends once | 1× | about 0.62× |

The generic chain remains the reference and takes over automatically when:

- a middleware is added with `register_middleware()`;
- a standard middleware is replaced by a subclass or another factory;
- `plugins.fused_call_path: false` is set in the configuration.

Nothing observable differs between the two: a differential test runs 1,500 random scenarios through both and compares results, exceptions, what the plugin receives, tenant and principal context, metrics, spans, audit journals and log messages.

---

### Standard Middlewares

The following middlewares are active by default in the specified order:

#### 1. IPC Auth (`IPCAuthMiddleware`)
Ensures that the caller is authorized to invoke the target plugin.
- **Fail-closed**: If `tenancy.enforce_ipc` is `true`, calls from unauthorized plugins or untrusted sources are blocked.
- **Service Bypass**: Direct calls from the framework kernel (`xcore`) are always permitted.

#### 2. Tracing (`TracingMiddleware`)
Automatically starts an OpenTelemetry span for the call.
- Captures `plugin_name`, `action`, and `caller`.
- Records errors and execution duration as span attributes.

#### 3. Rate Limit (`RateLimitMiddleware`)
Enforces the quotas defined in the plugin's `plugin.yaml`.
- Uses a sliding window algorithm.
- Blocks calls once the `calls` per `period_seconds` threshold is exceeded.

#### 4. Auth Resolver (`AuthResolverMiddleware`)
Resolves the calling user (`principal`) via the registered `AuthBackend` — see [Auth: Resolving the current user on IPC calls](../sdk/api/auth.md#resolving-the-current-user-on-ipc-calls).
- If `principal` is already set in kwargs (propagated from a parent IPC call), passes it through unchanged — the backend is **not** contacted again.
- Otherwise, if a raw `token` kwarg is present and a backend is registered, calls `backend.decode_token(token)`.
- Best-effort only: never raises, never blocks a call. `principal` is simply `None` when no backend/token is available.

#### 5. Action Permissions (`ActionPermissionMiddleware`)
Enforces `@action(name, permissions=[...], permission_groups=[[...], ...])` against the `principal` resolved above — see [Auth: Enforcing action permissions](../sdk/api/auth.md#enforcing-action-permissions).
- Neither declared on the action → no-op, fully backward compatible.
- `permissions` (AND) → `principal`'s `roles`/`permissions` must cover all of them.
- `permission_groups` (OR of AND) → `principal` must fully cover at least one of the declared groups — for alternative roles that each grant sufficient access on their own.
- Both declared → both conditions apply. Either one unmet denies the call (`action_permission_denied`). No `principal` with a declared requirement is a denial (fail-closed).
- Reads the requirements via `handler.get_action_requirements(action)` when the handler type provides it (one lookup for both), otherwise via `handler.get_action_permissions(action)` / `handler.get_action_permission_groups(action)` — virtual/legacy handlers that expose none of them (e.g. the `xcore` kernel handler) are simply treated as declaring none.

#### 6. Permissions (`PermissionMiddleware`)
Evaluates the `resource` and `action` against the plugin's `PolicySet`.
- Replaces the generic `execute` action with a specific resource string if provided.
- Raises `PermissionDenied` on failure.
- Separate system from the user-role check above — this checks plugin-to-plugin resource ACLs, not user roles/permissions.

#### 7. Retry (`RetryMiddleware`)
Automatically retries failed calls to **Sandboxed** plugins if the worker process crashes or the IPC channel times out.
- Configurable via the `retry:` block in `plugin.yaml`.

---

### Practical Guide

#### Customizing the Pipeline
You can register custom middlewares to add behavior like logging, transformation, or custom authentication.

```python linenums="1"
from xcore.kernel.runtime.middlewares import Middleware

class AuditMiddleware(Middleware):
    async def __call__(self, plugin_name, action, payload, next_call, handler, **kwargs):
        print(f"Audit: {plugin_name} called {action}")
        # Call the next middleware in the chain
        return await next_call(plugin_name, action, payload, handler, **kwargs)

# Register dynamically after boot
xcore.plugins.register_middleware(AuditMiddleware())
```

!!! note "Custom middlewares use the generic chain"
    Registering a middleware switches every plugin call from the fused path back to the generic chain, so that your middleware sits exactly where the chain puts it. The behaviour is identical; a call to a trusted plugin then costs about 2.3 times what it costs on the fused path.

---

### API Reference

#### `Middleware` (Abstract Base Class)
| Parameter | Type | Description |
|-----------|------|-------------|
| `plugin_name`| `str` | Name of the target plugin. |
| `action` | `str` | Action string being invoked. |
| `payload` | `dict` | Input data for the call. |
| `next_call` | `Callable`| The next step in the pipeline (must be awaited). |
| `handler` | `Handler` | The supervisor handler for the target plugin. |
| `**kwargs` | `dict` | Contextual data: `caller`, `tenant_id`, `resource`, `token`, `principal`. |

---

### YAML Configuration

The pipeline behavior is influenced by both the global `xcore.yaml` and individual `plugin.yaml` files.

```yaml title="plugin.yaml"
resources:
  rate_limit:
    calls: 100
    period_seconds: 60

retry:
  max_attempts: 3
  backoff_seconds: 0.5
```

---

### Common Errors & Pitfalls

!!! danger "Forgetting to await next_call"
    If your middleware doesn't `await next_call(...)`, the pipeline stops immediately and the plugin is never executed.

!!! warning "Middleware Order"
    The order of registration matters. `IPCAuth` must always run first to protect the rest of the pipeline from unauthorized calls.

!!! failure "Blocking the Event Loop"
    Middlewares run in the main thread. Any synchronous, CPU-intensive logic inside a middleware will slow down every plugin call in the system.

---

### Best Practices

!!! success "Keep Middlewares Lean"
    Middlewares are executed on every single plugin call. Avoid complex logic or database queries inside them; use caching or local state instead.

!!! tip "Use kwargs for Context"
    If you need to pass data between middlewares, inject it into `kwargs`. The final `_dispatch` method and the plugin `handle` method can access these values.
