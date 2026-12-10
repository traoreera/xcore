---
title: Multi-Tenancy
description: Authenticated tenant binding and scoped resource isolation in Xcore.
icon: material/account-group
---

# Multi-Tenancy

Xcore provides tenant-aware service wrappers and request context propagation for multi-tenant applications. Isolation is enabled with `tenancy.enabled`; it depends on an authenticated tenant claim, correctly provisioned PostgreSQL schemas, and using the scoped service interfaces described below.

---

### Prerequisites

- [x] [Service Container](../services/services.md) overview understood
- [x] [PostgreSQL](../services/database.md) (required for schema-based isolation)

---

### Key Concepts

#### Scoped service interfaces
Tenant-aware wrappers apply the current request's scope to the supported database, cache, and scheduler operations. Application code must use those scoped interfaces; directly accessing host-level services is outside the wrapper guarantee.

#### Authenticated tenant binding
When tenancy is enabled, every HTTP request handled by the Xcore application must resolve to an authenticated principal with a valid `tenant` or `user.tenant` claim — except for the paths listed in `public_paths`. `X-Tenant-ID` and the optional subdomain are only requested-tenant selectors: if either selector is present, it must match the authenticated claim. They never establish identity by themselves.

An absent principal is rejected with `401`; a principal without a tenant claim or a selector mismatch is rejected with `403`; malformed tenant values are rejected with `400`. There is no implicit default-tenant fallback while tenancy is enabled.

If your identity provider names the claim differently — `tenant_id`, say — set `tenant_claim` instead of patching the provider. Without it, every request from such a provider is rejected with `403 tenant_claim_required`, because only `tenant` and `user.tenant` are read by default.

```mermaid
sequenceDiagram
    participant C as HTTP Client
    participant M as TenantMiddleware + AuthBackend
    participant S as Supervisor
    participant P as Plugin

    C->>M: GET /v1/data (authenticated principal + optional X-Tenant-ID)
    M->>M: Validate principal claim and requested tenant
    M->>S: call("plugin", "get_data", tenant_id=claim)
    S->>P: Inject wrapped services (Tenant: acme)
    P->>P: cache.get("key")
    Note right of P: Actually calls cache.get("acme:key")
```

The verified tenant and principal are held in request-scoped context for the complete HTTP request, including mounted plugin routes and host endpoints, and reset after success or failure. Nested IPC dispatch temporarily scopes the same context and restores the outer request values.

---

### Practical Guide

#### 1. Enabling Multi-Tenancy
Enable tenancy and configure how a requested tenant is selected in your `xcore.yaml`.

```yaml linenums="1" title="xcore.yaml"
tenancy:
  enabled: true
  header: "X-Tenant-ID"    # (1)!
  subdomain: true          # (2)!
  default_tenant: "default" # (3)!

  public_paths:            # (4)!
    - /auth/login
    - /auth/register
    - /desk/*

  tenant_claim: tenant_id  # (5)!

  isolate_db: true         # (6)!
  isolate_cache: true      # (7)!
  isolate_scheduler: false
```

1.  Treat `X-Tenant-ID` as an optional selector and require it to match the authenticated claim.
2.  Treat the subdomain (`acme.myapp.com` → `acme`) as another optional selector, not identity.
3.  Compatibility default used when tenancy is disabled; it is not a fallback when enabled.
4.  Paths that do **not** require identity, even with tenancy enabled: a sign-in endpoint (no token exists yet), static UI files, a signed download URL. Exact path, or a prefix ending in `/*` (`/desk/*` also covers `/desk`, never `/desktop`). Empty by default — nothing is public unless you say so.
5.  The claim holding the tenant. Omit it to keep the default (`tenant`, then `user.tenant`).
6.  Enable PostgreSQL `search_path` isolation.
7.  Enable automatic key prefixing for Redis/Memory cache.

#### 2. Writing Tenant-Aware Logic
In your plugin, you don't need to do anything special. The `db` and `cache` services are already wrapped for the current tenant.

```python linenums="1"
class Plugin(TrustedBase):
    async def handle(self, action, payload):
        # 1. Access the tenant ID directly
        current_tenant = self.ctx.tenant_id

        # 2. Database call (PostgreSQL search_path is set automatically)
        async with self.db.session() as session:
            await session.execute("INSERT INTO orders ...")

        # 3. Cache call (Key is automatically prefixed with tenant_id)
        await self.cache.set("last_order", 123)
```

---

### Isolation Strategies

#### Database (PostgreSQL Schema)
When `isolate_db` is `true`, Xcore verifies that the tenant schema exists and sets a transaction-local `search_path` containing only that schema.
- Provision and migrate each tenant schema before the tenant can use the database; Xcore does not create schemas automatically.
- A missing schema or a non-PostgreSQL adapter is an explicit error. There is no fallback to `public`.
- Access shared tables explicitly with a qualified name such as `public.catalogue`; ensure database permissions are appropriate. Do not rely on unqualified lookup to fall back to `public`.
- Setting `isolate_db: false` disables this automatic protection; only do so when the application supplies and tests another tenant-isolation mechanism.

#### Cache (Key Prefixing)
When `isolate_cache` is `true`, the `CacheService` wraps the backend and prefixes all keys:
- `cache.get("settings")` → `acme:settings`
- `cache.keys("*")` → Returns only keys starting with `acme:`, with the prefix removed.

#### Scheduler (Job ID Prefixing)
If `isolate_scheduler` is `true`, job IDs are prefixed with the tenant ID. This allows multiple tenants to schedule jobs with the same logical ID (e.g., `daily_report`) without collision.

#### Routes, IPC, and plugin trust
- By default, no HTTP route is exempt from tenant authentication while tenancy is enabled. This includes host endpoints and custom plugin routes. Never treat a header or subdomain as proof of identity.
- Routes that *cannot* require identity — a sign-in endpoint, static UI files, a signed URL — are declared in `tenancy.public_paths`. This is the only built-in exemption, it is empty by default, and it is a list of paths you write down: there is no automatic detection and no wildcard that opens everything.
  - A public path is **not** an authenticated path. With no usable token the request reaches the route with `request.state.tenant_id` set to `None` and `tenant_authenticated` false; it never falls back to `default_tenant`, which would serve one organisation's data to an anonymous caller. With a usable token the tenant is bound exactly as on any other route, so a public route can still know who is calling.
  - Matching is deliberately narrow: an exact path, or a prefix ending in `/*`. A `*` anywhere else is rejected when the configuration loads, as is a pattern containing `..`. A **request** path containing a `..` segment is never considered public, because ASGI servers hand over an already-decoded path and `/desk/..%2f..%2fadmin` would otherwise borrow the `/desk/*` exemption while routing elsewhere.
  - Prefer the narrowest prefix that works, and never list a path that reads or writes tenant data.
- IPC clients must send credentials accepted by the configured `AuthBackend`, yielding a principal with a tenant claim. `X-Plugin-Key` authenticates the plugin API key only; it does not bind a caller to a tenant.
- Trusted Python plugins execute as trusted application code. Tenant-aware wrappers reduce accidental bypasses but are not a sandbox; do not load untrusted Python plugins in-process or expose raw service handles to them.

---

### API Reference

#### `TenantMiddleware`
| Option | Default | Description |
|--------|---------|-------------|
| `enabled` | `false` | Requires an authenticated principal with a valid tenant claim when enabled. |
| `header` | `"X-Tenant-ID"` | Optional requested-tenant header, checked against the authenticated claim. |
| `subdomain` | `false` | If `true`, uses the first host label as a requested tenant, checked against the claim. |
| `public_paths` | `()` | Paths exempt from the identity requirement: exact path, or a prefix ending in `/*`. Empty by default. A request path containing a `..` segment is never public. |
| `tenant_claim` | `None` | Name of the claim holding the tenant, read at the root then under `user`. `None` keeps `tenant`, then `user.tenant`. Naming a claim does not fall back to the defaults. |
| `default_tenant`| `"default"` | Compatibility tenant when tenancy is disabled; never an enabled-mode identity fallback. |

---

### Common Errors & Pitfalls

!!! danger "PostgreSQL Schema Missing"
    If `isolate_db` is enabled but the schema for a tenant does not exist, Xcore rejects the database operation before running the plugin query. Xcore does not create or migrate schemas.
    **Fix**: Provision and migrate the tenant schema before accepting requests for that tenant.

!!! warning "Non-PostgreSQL Databases"
    `isolate_db` supports PostgreSQL only. With another dialect or an unsupported adapter, access fails explicitly rather than silently proceeding without isolation.
    **Fix**: Use a supported PostgreSQL adapter, or disable `isolate_db` only after implementing and testing a separate isolation strategy.

!!! warning "Principal without tenant claim"
    When tenancy is enabled, a principal without a valid tenant claim cannot access tenant routes, even if it supplies `X-Tenant-ID`.
    **Fix**: Configure the `AuthBackend` to return the authenticated tenant claim, or explicitly separate a genuinely public route from tenant middleware.

!!! failure "Shared Cache Corruption"
    If you disable `isolate_cache` but use the same Redis instance for all tenants, one tenant can overwrite or read another tenant's data.
    **Fix**: Always keep `isolate_cache: true` in production.

---

### Best Practices

!!! success "Qualify Shared Data"
    Address shared tables explicitly (for example, `public.catalogue`) and grant only the required database permissions. Never use `default_tenant` or an implicit `public` fallback to share data across tenants.

!!! tip "Provisioning Flow"
    Create a "Tenant Manager" plugin that handles the lifecycle of a tenant: creating the PostgreSQL schema, running migrations, and initializing default cache settings.
