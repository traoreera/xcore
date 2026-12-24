---
title: Xcore Configuration
description: Full reference for the xcore.yaml (integration.yaml) configuration file.
icon: material/cog
---

# Xcore Configuration

The `xcore.yaml` (or `integration.yaml`) file is the central configuration point for your application. It uses a structured hierarchy to define system-wide settings, service connections, and security policies.

---

### Key Concepts

#### Resolution Order
Xcore loads configuration in the following order:
1.  **Default Values**: Hardcoded in the framework's dataclasses.
2.  **YAML / JSON File**: Loaded from `./xcore.yaml` or `./integration.yaml`.
3.  **Environment Overrides**: `XCORE__SECTION__KEY=value` (case-insensitive).
4.  **Substitution**: `${ENV_VAR}` placeholders are resolved at runtime.

#### Unknown keys
A key that nothing reads is reported at load time (`configuration: clé sans effet`, with its full path) instead of being dropped silently — a typo such as `observability.logging.levle` no longer goes unnoticed.

#### Secret Key Protection
In `production` mode, Xcore will refuse to boot if any `secret_key` matches the default value `b"change-me-in-production"`.

---

### `app` Section
General application and FastAPI settings.

| Key | Type | Default | Description |
|:--- | :--- | :--- | :--- |
| `name` | `str` | `"xcore-app"`| Application identifier. |
| `env` | `str` | `"development"`| `development` or `production`. |
| `debug` | `bool`| `false` | Enable/disable FastAPI debug mode. |
| `secret_key` | `str` | *Required* | Global secret for signing and encryption. |
| `plugin_prefix`| `str` | `"/plugin"` | Base path for all plugin HTTP routes. |
| `dotenv` | `str` | `null` | Path to a `.env` file to load at startup. |

---

### `plugins` Section
Configuration for the plugin supervisor and loader.

| Key | Type | Default | Description |
|:--- | :--- | :--- | :--- |
| `directory` | `str` | `"./plugins"`| Root directory for plugin discovery. |
| `secret_key` | `str` | *Required* | Secret used for HMAC plugin signatures. |
| `strict_trusted`| `bool`| `true` | Enforce signature check for Trusted plugins. |
| `interval` | `int` | `2` | Polling interval (seconds) for hot-reload. |
| `entry_point` | `str` | `"src/main.py"`| Default entry point filename. |
| `ephemeral` | `dict` | *See below* | Default warm pool config for Ephemeral plugins. |
| `gc_after_unload` | `bool` | `true` | Force one (debounced) GC pass after an unload/reload and report instances still referenced. |
| `gc_freeze_baseline` | `bool` | `true` | `gc.freeze()` the framework heap just before plugins load, so that forced pass only walks what plugins allocated (17 ms → 0.02 ms pause on 87k objects). |
| `check_dependencies` | `bool` | `true` | Warn (never block) when a loaded plugin imports packages it does not declare. |
| `fused_call_path` | `bool` | `true` | Run the standard middleware chain inside one coroutine — same stages, same order, same decisions (about 0.43× the cost of a trusted call). `false` forces the generic chain; it is used anyway as soon as a middleware is added with `register_middleware()`. See [Middleware Pipeline](../advanced/middleware.md#the-fused-call-path). |

#### `plugins.ephemeral`
Global defaults for [Ephemeral plugins](../plugins/ephemeral-plugins.md). Applied to every ephemeral plugin that does not declare its own `ephemeral:` block in `plugin.yaml`.

| Key | Type | Default | Description |
|:--- | :--- | :--- | :--- |
| `pool_size` | `int` | `0` | Warm instances pre-loaded at boot. `0` = cold boot per call. |
| `max_idle_seconds` | `int` | `60` | Seconds before an idle instance is unloaded. |
| `max_concurrent` | `int` | `10` | Max simultaneous instances (pool + cold boot). |
| `boot_timeout` | `float` | `5.0` | Seconds allowed for a single instance boot. |

```yaml
plugins:
  ephemeral:
    pool_size: 2
    max_idle_seconds: 60
    max_concurrent: 10
    boot_timeout: 5.0
```

---

### `services` Section
Manage databases, caches, and custom extensions.

#### `databases`
Map of connection names to adapter configurations.

```yaml
services:
  databases:
    main:                # Aliased as 'db' if first
      type: "postgresql+aio"
      url: "${DB_URL}"
      pool_size: 10
      echo: false
```

#### `cache`
| Key | Type | Default | Description |
|:--- | :--- | :--- | :--- |
| `backend` | `str` | `"memory"` | `memory` or `redis`. |
| `ttl` | `int` | `300` | Global TTL in seconds. |
| `max_size`| `int` | `1000` | Max entries (memory backend only). |
| `url` | `str` | `null` | Required for Redis backend. |

#### `scheduler`
| Key | Type | Default | Description |
|:--- | :--- | :--- | :--- |
| `enabled` | `bool`| `true` | Enable/disable the task scheduler. |
| `backend` | `str` | `"memory"` | `memory`, `redis` or `database` (lease in a SQL table). |
| `timezone`| `str` | `"UTC"` | Default timezone for jobs. |
| `url` | `str` | `redis://localhost:6379/0` | Redis URL (`backend: redis`). |
| `database` | `str` | `null` | Connection of `services.databases` holding the leases (`backend: database`); `null` = `db`. |
| `lock_min_hold_seconds` | `float` | `1.0` | Minimum lease duration (`backend: database`). |
| `misfire_grace_time` | `float` | `60` | Seconds a late trigger is still run. |

#### `keys` and `outbox`
Both disabled by default — see [Keys](../services/keys.md) and [Outbox](../services/outbox.md).

---

### `tenancy` Section
Configure multi-tenant isolation strategies.

| Key | Type | Default | Description |
|:--- | :--- | :--- | :--- |
| `enabled` | `bool`| `false` | Enable/disable multi-tenancy. |
| `header` | `str` | `"X-Tenant-ID"`| HTTP header for tenant extraction. |
| `subdomain`| `bool`| `false` | Extract tenant from subdomain. |
| `public_paths`| `list[str]`| `[]` | Paths exempt from the identity requirement (sign-in, static files, signed URLs): exact path, or a prefix ending in `/*`. See [Multi-Tenancy](../advanced/multi-tenancy.md). |
| `tenant_claim`| `str`| *(none)* | Claim holding the tenant. Unset reads `tenant`, then `user.tenant`. |
| `isolate_db`| `bool`| `true` | PostgreSQL schema isolation. |
| `isolate_cache`| `bool`| `true` | Key prefixing isolation. |
| `enforce_ipc`| `bool`| `true` | Verify caller authorization on every call. |

---

### `observability` Section
Logging, metrics, and tracing settings.

#### `logging`
| Key | Type | Default | Description |
|:--- | :--- | :--- | :--- |
| `enabled` | `bool` | `true` | `false` silences every `xcore.*` logger. |
| `level` | `str` | `"INFO"` | `DEBUG`, `INFO`, `WARNING`, `ERROR`. |
| `output`| `str` | `"text"` | `text` or `json`. |
| `file` | `str` | `null` | Path to log file (enables file rotation). |

---

### YAML Example with Substitution

```yaml linenums="1"
app:
  env: "production"
  secret_key: "${XCORE_APP_KEY}"

plugins:
  directory: "/var/lib/xcore/plugins"
  secret_key: "${XCORE_PLUGINS_KEY}"

services:
  databases:
    default:
      type: "postgresql+aio"
      url: "postgresql+asyncpg://${DB_USER}:${DB_PASS}@${DB_HOST}/xcore"

  cache:
    backend: "redis"
    url: "redis://${REDIS_HOST}:6379/0"

tenancy:
  enabled: true
  header: "X-Customer-ID"
```

!!! tip "Environment Variable Overrides"
    You can override any value using environment variables:
    `XCORE__SERVICES__CACHE__TTL=600` will set the cache TTL to 10 minutes, bypassing the YAML file.
