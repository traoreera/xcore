---
title: Sandboxed Plugins
description: Developing secure, isolated plugins that run in a restricted subprocess.
icon: material/box-cutter
---

# Sandboxed Plugins

Sandboxed plugins are designed for untrusted or experimental code. They run in a separate subprocess with restricted imports, filesystem access, and resource limits. Unlike Trusted plugins, they are isolated from the main application's memory and services.

---

### Prerequisites

- [x] [Xcore Installation](../installation.md)
- [x] [C++ Scanner Build](../installation.md#3-compile-the-c-security-scanner) (Highly Recommended)
- [x] [Plugin Anatomy](./plugin-anatomy.md) understood

---

### Key Concepts

#### Total Isolation
A Sandboxed plugin does not have access to the `PluginContext`. It cannot directly use `self.get_service()` or emit events on the global bus. Instead, it acts as a "pure actor" that receives a payload and returns a JSON response.

```mermaid
graph LR
    K[Xcore Kernel] -- IPC (JSON) --> W[Sandbox Worker]
    W -- handle() --> P[Sandboxed Plugin]
    P -- result --> W
    W -- IPC (JSON) --> K
```

#### Security Layers
1.  **AST Scanning**: Before loading, Xcore scans the code for forbidden imports (`os`, `subprocess`, `ctypes`, etc.) and dangerous builtins.
2.  **Filesystem Guard**: Intercepts `open()` and `pathlib` calls. By default, only the `data/` directory is writable.
3.  **Resource Limits**: Enforces Memory (RSS/Data) and CPU time limits via Linux `resource` module.
4.  **Namespace Isolation**: Uses a custom `sys.meta_path` hook to ensure the plugin can only import its own local files or whitelisted standard modules.

---

### Practical Guide

#### 1. Implementation
Since you don't inherit from `TrustedBase`, your plugin class just needs to implement the `handle` method.

```python linenums="1"
class Plugin:
    async def on_load(self):
        print("Sandboxed plugin starting...")

    async def handle(self, action: str, payload: dict) -> dict:
        if action == "transform":
            text = payload.get("text", "")
            # Only allowed filesystem access
            with open("data/log.txt", "a") as f:
                f.write(f"Transforming: {text}\n")

            return {"status": "ok", "result": text.upper()}

        return {"status": "error", "msg": "Action not supported"}
```

!!! tip "Keep the worker light"
    A plugin written this way (no `xcore` import) runs in a worker that loads leaf modules only: about 25 MB of RSS and an 80 ms restart, against 47 MB and 330 ms for a plugin that imports `xcore` itself.

#### 2. Manifest Configuration
You must explicitly declare the `execution_mode` and resource limits in `plugin.yaml`.

```yaml linenums="1" title="plugin.yaml"
name: "text_transformer"
execution_mode: "sandboxed"
entry_point: "src/main.py"

filesystem:
  allowed_paths: ["data/"]
  denied_paths: ["src/"]

resources:
  max_memory_mb: 128
  max_disk_mb: 10
  timeout_seconds: 2.0
  max_concurrency: 1   # handlers running at once (default: 1, strictly serial)
```

---

### Concurrency

The kernel and the worker talk over a **multiplexed** channel: each request carries an id and the worker answers as handlers finish, in any order.

By default a sandboxed plugin stays **strictly serial** (`resources.max_concurrency: 1`): the kernel sends the next request only after the previous one has been answered, so `handle()` is never re-entered. Raise `max_concurrency` to let several handlers run at once in the same worker:

```yaml
resources:
  max_concurrency: 16
```

| Handler | 50 concurrent calls, serial | With `max_concurrency: 50` |
|---------|-----------------------------|----------------------------|
| Waits on I/O (2 ms) | each call waits for all the previous ones (≈ 66 ms per call) | waits overlap (≈ 3 ms per call) — about 20× the throughput |
| Trivial | bounded by the transport | about 2× the throughput |
| CPU-bound | no gain | no gain: one worker is one interpreter |

!!! warning "With `max_concurrency` above 1, `handle()` is re-entrant"
    Several calls can be suspended at an `await` at the same time. Any state your plugin keeps between two `await`s (instance attributes, module globals, files in `data/`) can be changed by another call in between. Guard it with an `asyncio.Lock`, or keep the default of 1.

!!! note "The CPU budget is shared"
    The per-request CPU budget is re-armed each time a handler starts. With several handlers in flight it bounds the CPU consumed since the *last* handler started, not per request.

Health checks are answered by the worker itself, outside this limit: a long call no longer makes the health probe time out.

!!! warning "A timed-out call still recycles the worker"
    When a call exceeds `resources.timeout_seconds` the kernel restarts the worker, as before. With several calls in flight, the others fail with it. Size `timeout_seconds` for your slowest action.

---

### Security Restrictions

#### Forbidden Modules
The following modules (and many others) are blocked by default:
- `os`, `sys`, `subprocess`
- `socket`, `ssl`, `http`, `urllib`, `requests`, `httpx`, `aiohttp`
- `ctypes`, `cffi`, `mmap`
- `threading`, `multiprocessing`
- `pickle`, `marshal`

#### Forbidden Builtins & Attributes
- `exec`, `eval`, `compile`, `input`
- `__subclasses__`, `__mro__`, `__globals__`, `__builtins__`

---

### API Reference

Sandboxed plugins are managed by the `SandboxProcessManager`.

| Action | Result |
|--------|--------|
| `ping` | Internal action used for health checks. Returns `{"status": "ok", "pong": true}`. |
| `shutdown` | Gracefully stops the worker process. |
| *custom* | Any action handled by your `handle()` method. |

---

### Common Errors & Pitfalls

!!! danger "PermissionError: [sandbox] BLOCKED"
    This occurs if your plugin tries to import a forbidden module or access a restricted file.
    **Check**: Look at the `stack` trace in the logs to see exactly where the violation occurred.

!!! warning "IPCTimeoutError"
    If your `handle` method takes longer than `resources.timeout_seconds`, the supervisor will kill the call and return an error.
    **Fix**: Optimize your code or increase the timeout in `plugin.yaml`.

!!! warning "`serialization_error`: the result is not JSON"
    Requests and responses cross the process boundary as JSON. A result holding a `set`, a `datetime`, a `Decimal`, `bytes` or any custom object cannot be sent: the caller receives `{"status": "error", "code": "serialization_error"}` at once, and the worker keeps running.
    **Fix**: Return plain JSON types only (`dict`, `list`, `str`, numbers, booleans, `None`) — `sorted(my_set)`, `value.isoformat()`, `str(amount)`.

!!! failure "DiskQuotaExceeded"
    The `data/` directory is monitored. If it exceeds `max_disk_mb`, further calls will be blocked.
    Its size is measured in the background, not on every call: an overrun is seen at most about one second late.
    **Fix**: Delete old files in `data/` or increase the quota.

---

### Best Practices

!!! success "Stateless Design"
    Treat your sandboxed plugins as stateless functions. While you can write to `data/`, assume the process can be restarted at any time by the supervisor.

!!! tip "Local Imports"
    You can import any `.py` file located within your plugin's `src/` directory. They are automatically added to your isolated namespace.

---

### See Also

[Security & Sandboxing](../security/security.md)
:   Deep dive into the `FilesystemGuard` and `ASTScanner` implementation.

[Permissions & Policies](./permissions.md)
:   How to request specific permissions in the manifest.
