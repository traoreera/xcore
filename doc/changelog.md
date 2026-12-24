# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **V3 — versioned logical envelope: Python reference implementation and shared corpus (ADR-005).** `xcore/kernel/protocol/envelope.py` encodes and decodes the envelope settled for V3 — `protocol_version`, `kind`, `request_id`, `source`, `target`, `deadline_unix_ms`, `tenant_id`, `trace_context`, `payload` — as strict JSON. Refused: more than 512 KiB, more than 64 nesting levels, invalid UTF-8, `NaN`/`Infinity`, a lone `\uD800`–`\uDFFF` escape, and a duplicate member name in the header (a router and a receiver must never read two different `tenant_id` values in the same message). Every refusal carries one of seven reasons and, when there is one, the offending field.
    - **Nothing changes at runtime.** The module is not wired anywhere and the sandbox channel format is unchanged. It is the first piece of V3 Phase 1, laid before the Rust codec so that both implementations share the same reference.
    - **Shared corpus** `tests/fixtures/envelope/corpus.json`: 283 messages to decode (73 accepted, 210 refused), 24 envelopes to emit and 7 deadline comparisons, in JSON any language can read (format and rules in the `README.md` next to it). The Rust codec will have to return the same verdict case by case; a rule changes in the corpus first. The tests replay the corpus, check it against a second parser written independently, then compare the two on thousands of random, damaged messages. 92 bugs injected one at a time into the module are all caught.
    - **Measured cost** of the reference codec against the current format of a channel message (CPU on one core, interleaved variants; only the ratios matter): 3× on encode and 5× on decode for a small message, 1.6× at 1 KiB, 1.2× to 1.4× from 16 KiB to 256 KiB. That is the price of strictness done in Python, and the reference the native codec has to beat: wiring this codec as is would slow the sandbox channel down, which is not done here.
    - **Decisions recorded in `roadmap/V3_DECISIONS.md`.** ADR-005 settled and gap E1 closed: specification §15 is amended (`kind`, `target`, `deadline_unix_ms`, no `flags` field — an addition a receiver must understand requires a new `protocol_version`). ADR-021 settled: a single key `runtime.native: auto | on | off`, overridden by `XCORE__RUNTIME__NATIVE`, active path visible at boot and in a health check. That key is **not** in the configuration yet: it will come with the native extension.
- **`plugins.fused_call_path`** (default `true`): `false` forces the generic middleware chain instead of the fused call path. A fallback switch; it does not change behaviour.
- **Multiplexed sandbox IPC channel, and `resources.max_concurrency`.** Several requests can be in flight on the same pipe: each carries its `ipc_id`, the worker runs every handler in its own task and answers as they finish, and the kernel hands each response to the request waiting for it. The same framing will carry node-to-node links in V3. **Nothing changes by default**: `max_concurrency: 1`, a sandboxed plugin stays strictly serial and `handle()` is never re-entered. A plugin declaring `resources.max_concurrency: N` accepts N handlers at once in the same worker. Measured on the real worker, serial against `max_concurrency: 50` in the same process, median of 5 runs: with a handler waiting 2 ms on I/O, throughput is 7× at 10 concurrent calls and 22× at 50 (per-call latency 65.7 ms → 3.0 ms); with a trivial handler, about 2×; unchanged at one call at a time. Measured on a moderately loaded machine (load 4–5): the serial/multiplexed ratios are what matters, not the absolute values. **Cost on the serial path**: the handler starts eagerly in the worker, without waiting for an event-loop turn. Multiplexing alone added about 5 % to the transport hop of a trivial handler — the price of one task per handler, which is what lets the worker answer the probe during a call; the channel's direct reading (see *Changed*) more than won it back. With `max_concurrency` above 1, `handle()` is re-entrant and state kept between two `await`s must be guarded; the per-request CPU budget then bounds the CPU consumed since the last handler started; a call exceeding `timeout_seconds` still recycles the worker and fails the other calls in flight. No gain for CPU-bound handlers: one worker is one interpreter.
- **`sandbox` benchmark suite** (`scripts/benchmarks.py --suite sandbox`): measures the sandbox IPC path (subprocess + newline-delimited JSON), which the existing baseline never covered — it only measured the in-process *trusted* call, while V3's Phase 2 scope ("local high-frequency IPC paths") targets the sandbox path. Every sandbox measurement is paired with its trusted equivalent in the same boot and the same process, and the JSON codec cost is measured separately from the process-boundary cost. Reference: `roadmap/sandbox-ipc-baseline-2026-12-22.json` (5 independent runs). Headline, on medians of per-run p50, measured after the fix on an idle machine (1-minute load recorded before and after every run): sandbox costs 5.5× a trusted call with an empty payload, 19.8× at 56 KiB and 63× at 256 KiB; the JSON codec accounts for ~3 % of the hop at 1 KiB, ~20 % at 56 KiB and ~37 % at 256 KiB; per-call latency under concurrency is 0.10 / 0.59 / 2.06 ms for 1 / 10 / 50 calls — roughly linear, the signature of the single IPC lock and the unmultiplexed pipe. This suite is what surfaced the 64 KiB ceiling below.
- **Scheduler lock without Redis** (`services.scheduler.backend: database`, #317): a lease per job in `xcore_scheduler_leases`, decided by the database on its own clock — conditional acquisition, renewal while the job runs, owner-checked release, `lock_min_hold_seconds`. Connection chosen with `services.scheduler.database` (default `db`); without a usable SQL connection the service is `DEGRADED`, never a silent fallback. Tested on SQLite (including real concurrent processes); the PostgreSQL test runs when `XCORE_TEST_PG_URL` is set; MySQL/MariaDB is not exercised by the suite.
- **Service contract in the manifest** (`requires_services` / `provides_services`, #311): a plugin whose required service is missing or does not satisfy the version constraint is refused at load time, with a message naming both plugins; providers load before their consumers.
- **Plugin dependency check** (#313): `xcore-plugin-check` (and `check_plugin_dependencies()`) compares a plugin's imports with its declared dependencies (`pyproject.toml`, `requirements.txt`, new manifest key `dependencies:`); non-blocking warning at load time (`plugins.check_dependencies`).
- **`keys` service** (#312): one encryption key per organisation and purpose, HKDF-derived from a master key, with versions (`v<n>:<ciphertext>`), on-demand rotation with plugin-registered reseal handlers, and master-key rotation. Disabled by default.
- **`outbox` service** (#309): intentions deposited in the caller's transaction and executed after the commit, at least once, with idempotency keys, exponential backoff and a dead letter queue. Disabled by default.
- `plugins.gc_freeze_baseline` (default `true`, #315): the framework heap is frozen just before plugins load, so the forced collection after an unload/reload pauses the loop 0.02 ms instead of 17 ms (87k objects). The release check is unaffected.
- `observability.logging.enabled`; `xcore` now exports `ok` and `error` (the documentation already imported them from there).

### Changed
- **A sandbox round trip costs less than half the CPU it used to.** Profiling the sandbox hop showed that the transport weighed more than JSON and the plugin put together: on both sides of the pipe every message went through a `StreamReader` (buffer, future, wake-up, one more event-loop turn), and every call armed then cancelled a timer.
    - **Worker: requests are served from the read.** `worker.py` no longer loops on `await reader.readline()`: an asyncio protocol (`_IPCServer`) receives the bytes of the pipe, splits the lines and starts the handler within the same loop turn. The CPU budget is re-armed only when its value changes — once per second of CPU consumed, instead of `getrusage` + `getrlimit` + `setrlimit` on every request.
    - **Kernel: the channel reads the worker's stdout itself.** `open_worker_channel` starts the worker with a pipe that `IPCChannel` reads directly, instead of the subprocess `StreamReader`: one event-loop turn fewer per response. A single timer watches every request of the channel (before: one `wait_for` per line read); the request id is a per-channel counter, authentication still being the token; the trace context is no longer injected when it is empty; a JSON line is parsed without the two regex passes of `json.loads`.
    - **Still nothing read outside a call.** What a plugin writes to fd 1 while no request is waiting is neither interpreted nor read beyond one chunk (256 KiB at most, against about 1 MiB of buffer before): reading is paused, the pipe fills up and the plugin is the one that blocks. Stray lines are still counted against the next call.
    - **Measurements.** CPU consumed per call, kernel + worker, both pinned to one core, old and new versions alternating in blocks within the same process (control, same code on both sides: within 1 %, 3 % at 56 KiB). Channel alone, kernel under uvloop — the production loop —, five series: trivial handler **0.40–0.47×** (64.8 → 27.7 µs at about 4 GHz), handler that suspends 0.42–0.56×, 1 KiB echo 0.41–0.52×, 56 KiB echo 0.68–0.86× (at that size JSON is what weighs, and the measurement is more scattered). Same order under the standard asyncio loop, three series (0.43–0.52× for small messages; 0.81–0.92× at 56 KiB). Full call through the supervisor (`plugins.call`), alternating processes normalised by a calibration workload: **about 0.6×** (0.58–0.64; control 1.00–1.03). The measuring machine swings between 0.4 and 4.5 GHz: the ratios are what matters, not the microseconds.
    - **What changes for anyone touching the channel.** The channel owns the stdout pipe: the worker's `process.stdout` is `None`, and `SandboxProcessManager` closes the channel together with the process (a restart used to replace the old channel without closing it). An `IPCChannel` built directly on a process whose `stdout` is a `StreamReader` still reads on demand, as before; that is also the fallback on Windows, where an anonymous pipe cannot be attached to the event loop. The worker stays on the standard asyncio loop: under uvloop, subprocesses and sockets would go through libuv, outside the sandbox guards.
- **A call to a trusted plugin is 4 times faster.** Ablating the call chain (every stage measured in the same process) showed where the time went: a third in the tracing layer, even when disabled; 16 % in the timeout wrapper; the rest in the plumbing between the seven middlewares. Three changes, none of them behavioural:
    - **Fused call path** (`kernel/runtime/fused_call.py`). As long as the chain is exactly the original one, its seven stages and the dispatch run inside **one coroutine**, in the same order. Every decision still belongs to its middleware (`refuse()`, `resolve()`, `policy()`…), which the generic chain uses too: only the plumbing goes away (one coroutine frame and one `**kwargs` dict per stage). The generic chain remains the reference and takes over as soon as a middleware is added with `register_middleware()`, a standard middleware is replaced, or `plugins.fused_call_path: false` is set. A differential test runs 1,500 random scenarios through both paths (results, exceptions, what the plugin receives, tenant and principal, metrics, spans, audit journals, log messages); a mutation test checks that it catches 17 of 18 injected defects, the last one being an equivalent mutant.
    - **No timer for a handler that never suspends.** A timeout can only fire at a suspension: for a handler that finishes without yielding, arming a timer and cancelling it was pure work, and every cancelled timer stayed in the loop's queue until its next clean-up. The handler's first step now runs directly; if it suspends, everything resumes as before, with the deadline still counted from the start of the call.
    - **Cheap local span**: 2.5 µs → 0.4 µs. `Span` is no longer a dataclass (constructor, attributes, methods, equality and `repr` unchanged), its ids are drawn on first read only, and it is its own context manager.
    - **Measurements.** Before/after the branch, alternating processes, every measurement normalised by a fixed calibration workload (8 pairs): handler that never suspends, **0.25×** the previous time (0.23–0.26); handler that suspends, **0.55×** (0.47–0.57); sandbox call, **~0.70×** (0.59–0.92, noisy: two processes). Best raw value seen for a trusted call: 25.4 µs → 6.1 µs. Deterministic counter: 143 → 78 function calls per kernel call.
    - **Scope.** These figures are for the kernel call (`supervisor.call`). Behind HTTP it is only a few percent of a request; the gain shows on plugin-to-plugin calls and on anything calling the kernel in a loop.
    - The IPC audit journal stores a tuple per call instead of a dict (`ipc_audit()` returns the same dicts): its 100,000 entries weigh about three times less.
- **OpenTelemetry tracing: a traced call costs 15 % less, 27 % less when the span is not sampled.** With `tracing.backend: opentelemetry`, most of a call's cost is inside the SDK; xcore's wrapper added its own. The span is now opened with `start_span` and made current by hand, instead of `start_as_current_span` and its generator-based context manager; its attributes are passed at creation rather than one by one under a lock; its ids are only formatted if someone reads them. Same span, same context, same handling of an exception: the tests compare what an exporter receives with what `start_as_current_span` produces for the same scenario.
    - **Measurements** (CPU per kernel call, `BatchSpanProcessor`, five pairs of alternating processes per setting): every span recorded, **0.85×** the previous cost (0.79–0.93); 10 % sampling, 0.79×; nothing sampled, 0.73×. Relative to a call without tracing: ×4.6 instead of ×5.4, and ×2.7 instead of ×3.5 at 10 %.
    - **Sample on a hot service.** The SDK reads the standard OpenTelemetry variables (`OTEL_TRACES_SAMPLER=parentbased_traceidratio`, `OTEL_TRACES_SAMPLER_ARG=0.1`): no xcore setting is needed, and the decision propagates to the services called. The observability documentation gives the cost per setting; it wrongly advised sampling at the collector, which does not lighten the call path.
- **Sandbox disk quota: `data/` is no longer walked on every IPC call.** `DiskWatcher.check()` walked the plugin's whole `data/` directory before EVERY call, synchronously on the kernel's event loop: the cost of a sandbox hop depended on how many files the plugin had, and every other plugin waited during the walk. Full sandbox hop, p50: 0.151 ms → 0.103 ms with an empty directory, 1.012 ms → 0.099 ms with 200 files (10×), 8.843 ms → 0.090 ms with 2,000 files (99×). The size is now cached; once the measurement is older than one second (`SandboxConfig.disk_refresh_seconds`) a new one runs in the background, in a thread, one at a time. **Behaviour change**: a quota overrun is detected at most one second after the offending write instead of on the next call — the check has always run before a call, never during a write. A first measurement is taken when the worker starts, so a plugin already over quota is still refused on its first call.
- **Leaner plugin call hot path**: 159 → 143 Python function calls per kernel call (−10 %), no behaviour change. Middleware chain steps are no longer intermediate coroutines (eight fewer frames per call); the `plugin_calls_total` / `plugin_errors_total` counters are resolved once per (plugin, action) instead of rebuilding labels and key on every call; local span ids (OpenTelemetry tracing disabled) no longer read `os.urandom` twice per call; a trusted plugin's timeout uses `asyncio.timeout` directly. Measured wall-clock gain is about 10 % on a trusted call — an order of magnitude only, the measuring machine's clock varying more than that between processes.
- **Unknown configuration keys are reported** at load time instead of being dropped silently (#315). `services.scheduler.url`, `services.scheduler.misfire_grace_time` and `observability.tracing.max_local_spans` existed in the dataclasses but were never read by the loader: they now are.
- **Sandbox worker loads leaf modules only** (#316): starting the worker no longer imports fastapi, pydantic and OpenTelemetry — 295 ms / 43 MB → 45 ms / 20 MB at import; a sandboxed plugin in its documented form goes from 47 MB to 25 MB per worker and a restart from 330 ms to 78 ms. A plugin that imports `xcore` itself still pays the full import.
- `scripts/benchmarks.py`: real p95/p99 for `concurrent_*_calls` (they were multiples of the mean). `scripts/profile_runtime.py workers` measures both plugin styles and the cost of a restart.
- **An HTTP request to a plugin action costs less than half the server CPU.** On `POST {prefix}/ipc/{plugin}/{action}`, the plugin call itself was only a few percent of the request: about 60 % went into FastAPI's generic machinery (dependency resolution, field-by-field body validation, `Content-Type` parsing through `email.message`, re-validation of the response) and nearly 20 % into finding the route.
    - **Fast path.** The route keeps its FastAPI declaration — OpenAPI schema, dependencies and response model unchanged — but its nominal case (valid key, JSON body `{"payload": {…}}`) is served directly, with the same functions: same key check, same pydantic model for the body, same tenant and principal resolution, same pydantic serialiser for the response. A request outside the nominal case — missing, empty or wrong key, unusual `Content-Type`, unreadable or invalid body — is handed to the original route, which produces the error: no error message is rewritten.
    - **The fast path steps aside by itself** whenever it cannot guarantee the same result: dependencies added by the application (`include_router(dependencies=…)`, `FastAPI(dependencies=…)`), `dependency_overrides`, another default response class, a route class given to `build_router(route_class=…)`, a router served outside a FastAPI application. The original route then serves, as before. This is also the case **when OpenTelemetry tracing is active**: FastAPI then follows every request, and its own route is what feeds that telemetry — no HTTP gain in that configuration.
    - **Call route tried first.** FastAPI tries the routes of an included router in order, twice per request, and the call route was the sixth. It is declared first and leaves the administration routes their paths (`enable`, `disable`, `reload`, `load`). The only visible effect: in the OpenAPI documentation it is listed first among the kernel routes — same schema, only the order of paths changes.
    - **`app.fast_call_route: false`** turns it all off: the router is then exactly the previous one, route order included. A fallback switch, with no effect on behaviour — to be turned off in particular if an APM agent instruments FastAPI's internal functions (`solve_dependencies`, `serialize_response`…), which are not called for a request served by the fast path.
    - **Measurements.** Server CPU per request, old and new routers mounted in the same process and alternating in blocks, three series: trusted plugin **0.45–0.47×** (287 → 130 µs on one series), sandboxed plugin 0.47–0.49×, 16 KiB echo 0.50–0.54×. Two instances of the same router differ by ±5 % on this machine, which was loaded during the measurement. Measured with the kernel and sandbox channel of PRs #338 and #340. What remains — about twice the floor of a bare Starlette endpoint — is FastAPI's routing and wrappers.
    - **Equivalence checked.** 1,500 randomly drawn requests, valid or not, receive byte for byte the same response (status, headers, body, exception if any) with and without the fast path, including non-JSON results (dates, decimals, sets, models) and a body stream that fails while being read.

### Changed
- **Leaner core install**: the unconditional dependency set of `pip install XCoreRuntime` is down to six packages (`fastapi`, `uvicorn[standard]`, `pydantic`, `pyyaml`, `apscheduler`, `opentelemetry-sdk`). `fastapi[standard]` was replaced by plain `fastapi` + an explicit `uvicorn[standard]`, dropping the `fastapi-cli`/`fastapi-cloud-cli` cluster (`sentry-sdk`, `typer`, `rich-toolkit`, `rignore`, `fastar`, `agent-detector`, `detect-installer`) plus `jinja2`, `python-multipart`, `email-validator`, `pydantic-settings`, `pydantic-extra-types` and `dnspython` — none of which `xcore` imports. The explicit `opentelemetry-api` was dropped too (it is pulled transitively by `opentelemetry-sdk`, pinned `==1.45.1`). `poetry.lock` shrinks from 146 to 133 packages; `import xcore` and the zero-config boot still work with none of the optional packages installed (see `tests/unit/test_optional_dependencies.py`).
- **Scanning a plugin's code costs less than half.** Without the C++ extension, the scanner read, parsed (`ast.parse`) and walked every file TWICE — once for imports, once for forbidden builtins and attributes — and walked the `src/` directory twice. It now makes a single pass per file, with its own tree walk instead of `ast.walk` (same order, without the two stacked generators per node), and a single directory walk. This scan runs on every plugin load, in every worker.
    - **Same findings, same order.** The new scan is compared with the old one — copied verbatim into the tests — on the whole xcore code base dropped in as a plugin (141 files, 503 errors and 138 warnings, identical) and on files written to trap it (relative imports with misleading names, unreadable files, recent syntax).
    - **Measurements** (CPU, old and new scanner in alternating processes, three series): large plugin of 21,700 lines, **0.39×** (0.33–0.49); plugin of a few lines, 0.65× — on such a small file filesystem access dominates.
    - At boot, the frozen heap is no longer recounted (`gc.get_freeze_count()`, several milliseconds) when the DEBUG log line showing it is not written.

### Fixed
- **Sandbox: a result that cannot be serialised made the caller wait for its whole timeout.** A sandboxed handler returning a `set`, a `datetime`, a `Decimal`, `bytes` or any object JSON cannot write: the worker's fallback response (`serialization_error`) carried neither the `ipc_id` nor the token of its request, so the kernel discarded it as a stray line. The caller waited `timeout_seconds` (30 s by default), the call failed with a timeout and the worker was recycled — for an error that was known at once. The fallback response now carries the identity of its request: `{"status": "error", "code": "serialization_error"}` comes back immediately and the worker is left alone. A result nested too deeply to serialise (`RecursionError`) takes the same path.
- **Sandbox: a JSON line nested too deeply raised `RecursionError` instead of being discarded.** `[[[[…` 200,000 levels deep fits in the 512 KiB of an IPC line and makes the JSON decoder raise `RecursionError`, not `ValueError`. On the kernel side — a line written to fd 1 by a plugin during a call — the exception went straight up to the caller; it is now a stray line like any other, counted against `MAX_STRAY_LINES`. On the worker side such a request is answered with `json_error`.
- **Sandbox: a large response was truncated when the worker stopped right after it.** Recycling (cumulative CPU ceiling), `shutdown` or end of input: the worker exited while the end of the response was still waiting in its output buffer — everything beyond the capacity of the pipe that the kernel had not read yet. The caller received "unexpected EOF" for a handler that had completed: 0 responses out of 6 delivered at 400 KiB, random from 200 KiB up. The worker now waits for its responses to leave (2 s at most) before exiting: 6 out of 6 at every size, up to 500 KiB.
- **Sandbox: a call whose request could not be written never timed out.** The timeout covered waiting for the response only, not the write: with a worker that no longer reads its stdin and a request larger than the pipe, `drain()` waited without bound — the call never returned and the stuck worker was never recycled. Write and response now share a single deadline (`timeout_seconds` in total). Likewise, closing the channel of such a worker waited for it to read again: what was left to write is dropped, and stopping the plugin can no longer hang on a stuck worker.
- **Sandbox: under uvloop, a call waiting for its turn got `RuntimeError` when the worker died** instead of `IPCProcessDead`: uvloop refuses to write to a closed transport, where asyncio ignores the write. The state of the channel is checked again after the wait, and the write error is translated.
- **Sandbox: "Future exception was never retrieved" when the worker died while a request was being written.** The channel-wide failure set on the request (worker gone, flood of stray lines) was never read if the write to stdin raised in turn; it is now retrieved.
- **Memory leak in the default metrics registry.** `Histogram.observe()` appended every value to a list that was never trimmed, and `plugin_latency_seconds` receives one observation per plugin call: the in-memory registry (the default) therefore kept one float per call, forever. Measured: 200,000 calls, 200,000 observations retained, i.e. ~32 bytes per call without bound — ~2.7 GB a day at 1,000 calls per second. `sum` and `mean` also re-walked the whole list on every read. State is now O(1) (a counter and a compensated sum); `count`, `sum` and `mean` return exactly the same values.
- **Sandbox: the health probe recycled the worker in the middle of a long call.** The IPC channel was serialised by a lock: the probe's `ping` queued behind the call in progress, timed out after `health_check.timeout_seconds` (3 s by default), and the kernel recycled a worker that was not faulty. Reproduced: a **non-blocking** 4-second sandbox call failed with `all_retries_failed` after 3 s. With default settings, any sandbox call longer than 3 s that overlapped the probe (every 30 s) was killed. The worker now answers `ping` itself, outside the handler queue: the probe measures whether the worker responds, not whether the plugin is busy.
- **Sandbox IPC: the 512 KiB limit only held in the response direction.** Any request of 64 KiB or more got **no response at all**. `process_manager._spawn` did raise the kernel's stdout reader to 512 KiB + 4096, but `worker.py` read stdin through an `asyncio.StreamReader()` left at asyncio's 64 KiB default. `readline()` raised, the worker logged `ipc line too long, skipped` and moved on to the next message **without answering**; the caller then waited out its full `timeout_seconds` (30 s by default) before an `IPCTimeoutError`, which additionally recycled a perfectly healthy worker. A request size that was legal under the documented limit therefore failed as a 30-second hang.
    - Measured before the fix: 56 KiB and 60 KiB answered, 64 KiB did not. Past roughly 128 KiB the trailing fragment of the oversized line was re-read as a fresh IPC line — it cannot carry a valid `ipc_id`/`ipc_token` pair, so the 2.11.0 message authentication held and this was **not** an authentication bypass, but it desynchronised the channel.
    - The worker's stdin reader now gets the same limit as the kernel's stdout reader, passed through `_SANDBOX_MAX_IPC_BYTES` from the new `ipc.STREAM_READER_LIMIT` constant rather than duplicated: `worker.py` is a leaf module and cannot import `ipc.py`, and a silent divergence between the two sides of the channel is precisely what the bug was.
    - A request that genuinely exceeds the limit is now refused **before anything is written to stdin** (`IPCMessageTooLarge`) and surfaced as `{"status": "error", "code": "ipc_message_too_large"}`, following the existing disk-quota pattern. The worker never saw it, so it is no longer recycled and the channel stays usable for the next call — an immediate, explicit failure instead of a 30-second timeout.
    - `IPCChannel` now separates `max_input_size` (requests) from `max_output_size` (responses): conflating the two directions is the original mistake, and restricting the response must not restrict the request.
- **An HTTP request to a plugin goes from ~17 ms to ~0.4 ms.** Profiling `POST /…/ipc/{plugin}/{action}` showed the kernel call itself was only ~0.02 ms: the time went elsewhere. Measured in memory with the same client before and after, trusted plugin: 16.9 ms → 0.42 ms; sandboxed plugin: 17.7 ms → 0.67 ms; refused key (401): 17.4 ms → 0.33 ms.
    - **The API key is no longer derived with PBKDF2 on every request.** `_check_key` recomputed a 100,000-iteration PBKDF2-HMAC-SHA256 over the incoming key, valid or not, synchronously on the event loop: ~15 ms of CPU per request. A process topped out around 60 requests per second on these routes, every plugin was frozen during each derivation, and a wrong key cost as much as a good one before its 401 — so any client could saturate the server. The incoming key is now compared directly with the expected key, with no hashing at all, in constant time and over a fixed width: the response time depends neither on how many bytes are correct nor on the length of the expected key. PBKDF2 protects a weak secret of which only the hash is stored; the expected key sits in clear text in the server's configuration, so deriving it on every request protected nothing.
    - **Note**: that derivation incidentally capped online key guessing at ~60 attempts per second per process. That accidental brake is gone: `app.secret_key` and `app.admin_key` must be high-entropy secrets, not passwords.
    - **`TraceContextMiddleware` and `TenantMiddleware` are pure ASGI middlewares**, no longer `BaseHTTPMiddleware`, which creates a task group and memory streams on every request to run the application in a child task; together they accounted for ~70 % of a request (PBKDF2 aside) and now account for 1–6 %. `TenantMiddleware`'s decision logic is unchanged (`dispatch()` was not modified); the body is still replayed to the application when an auth backend has read it.
    - **`app.server_key` and `app.server_key_iterations` have no effect.** They were the salt and the iteration count of that derivation (the latter was read by the loader but never passed to the router: always 100,000). Both keys are still accepted in the configuration, and the boot check is unchanged: in production, `app.server_key` must still differ from its default value.
- **`xcorecli` (extra `[xcli]`) and `xcdk` (extra `[sdk]`) are optional again**: they were promoted to unconditional core dependencies in 2.8.0, so `pip install XCoreRuntime` dragged in the CLI and the full plugin-authoring SDK. Neither is imported by `xcore` (`xcdk` is only resolved inside a `try/except` in `xcore/sdk/__init__.py`). Both remain installable via their extras and are kept in the dev group so `poetry run xcli` and the CI "xcdk installed" path keep working.
- **Security — `strict_trusted`: the signature was only checked at activation, not when the code was read again.** A plugin's code is read from disk again after startup: on the `reload` of a trusted plugin, and for every instance an ephemeral plugin starts. None of these loads re-checked the signature — code modified after boot ran inside the kernel process, although `verify_plugin` refused it and a restart would not have loaded it (reproduced: a signed plugin, modified then reloaded, answered with the unsigned code; an ephemeral plugin served it as soon as its pool was renewed, without even a reload). The signature is now verified on every code load (`LifecycleManager.load` and `reload`), for the same modes as at activation. A refused `reload` leaves the already loaded instance in service; a plugin modified and signed again reloads normally. Without `strict_trusted`, nothing changes.
    - Cost, in strict mode only: one digest of the plugin per load — 0.2 ms for a one-file plugin, about 3 ms for 30 files of 8 KiB. For an ephemeral plugin, that is per instance started.
    - The signature still relies on `hash_dir`, which does not cover `__pycache__` (a limit already documented in `hashing.py`): this fix does not lift it.

### Security
- **Sandbox: the IPC channel token no longer leaves with the result.** The kernel returned the worker's response as it was, stamps included: every result of a sandboxed plugin carried `ipc_id` and `ipc_token`, and the token — the secret that authenticates the worker's responses — reached every caller, down to the HTTP client of `POST {prefix}/ipc/{plugin}/{action}`. Both stamps are now removed on reception. A sandboxed plugin's result therefore no longer contains these two keys: they are names reserved for the transport (a value the plugin put there was already overwritten).
- **Sandbox: the IPC channel token no longer goes through the plugin's objects.** The response was stamped (`ipc_id`, `ipc_token`) in the very dict the handler had returned: a plugin keeping a reference to it, or returning a `dict` subclass, could read the token meant to authenticate its worker's responses. Limited reach — a channel only links the kernel to that one plugin, which could therefore forge nothing but its own responses — but the token is documented as unknown to the plugin, and the request id is now a plain counter. The worker stamps a copy.

## [2.9.1] - 2026-10-15

### Fixed
- **Root `tenancy:` section now reaches the plugin supervisor** (`XcoreConfig.__post_init__` shares it with `plugins.tenancy`). Before, `tenancy.enabled`/`enforce_ipc` were always read as defaults there. **Behavior change**: with `tenancy.enabled: true` and `enforce_ipc: true`, `allowed_callers` is now really enforced (deny-by-default): a plugin without `allowed_callers` (or with an empty list) refuses every incoming plugin-to-plugin call (`ipc_denied`); a boot warning lists these plugins. Also now effective at runtime: tenant ContextVar propagation in dispatch and the tenant-aware service wrappers (`isolate_cache`/`isolate_db`/`isolate_scheduler`).
- **PostgreSQL `search_path` isolation actually works now**: `TenantAwareDB` sent `SET search_path` as a raw string, which raised `ArgumentError` under SQLAlchemy 2.x — silently swallowed in debug, so `isolate_db` isolated nothing with no alert. The search_path is now set via `set_config(..., true)` with a bound parameter on a validated identifier (fullmatch, 1–63 chars), transaction-scoped (no leak to the pool's next request), and re-applied after an intermediate commit (`after_begin`). Errors propagate on PostgreSQL; SQLite, MySQL and MongoDB are explicitly skipped (dialect detection). A re-read within the same transaction verifies the value persisted; if not (e.g. AUTOCOMMIT), a `RuntimeError` is raised (fail-closed).
- **Reserved tenants are rejected** for DB, cache and scheduler: `public`, `information_schema`, `pg_*` (case-insensitive). `TenantMiddleware` returns 400 JSON (`invalid_tenant`) as soon as the header or subdomain is invalid; a missing header keeps the default tenant, and nothing changes when tenancy is disabled.
- **`TenantAwareScheduler`**: `@scheduler.cron` / `@scheduler.interval` are now prefixed and tenant-bound like `add_job`, so a plugin's cron jobs are released on unload/reload when `isolate_scheduler: true`.
- **`TenantAwareCache.get_or_set`** no longer leaks values between tenants (key was not prefixed).
- **Distributed scheduler lock now has an owner token**: the lock was set with `"1"` and deleted without checking, so after TTL expiry one worker could delete another's lock. Uses `SET NX PX` with a unique token, a compare-and-delete Lua script at release, and periodic TTL renewal while the job runs.
- **`POST /ipc/{plugin}/reload` and `/load` routes are reachable again**: they were shadowed by the catch-all `call_plugin` route declared before them.
- **`pool_reset_on_return` is passed to `create_async_engine`**: assigning the chain directly to `pool._reset_on_return` matched no `ResetStyle`, so the pool performed no reset on connection return (neither rollback nor commit). The native option is now passed to the engine, which converts it and rejects invalid values at startup (sync and async adapters; case/`none`/`null`/`false`/`true` normalized).
- **`allowed_callers` restored in `PluginManifest`**: a previous commit removed the field when moving the manifest, so `IPCAuthMiddleware` read `manifest.allowed_callers` as absent — the `plugin.yaml` value ended up in `manifest.extra` and, with `enforce_ipc=true`, every inter-plugin IPC call was refused even with `allowed_callers: ['*']`.
- **Missing `${VAR}` environment variables log a readable warning again**: `_resolve` passed the variable as a positional argument to a message with no format marker, producing a `Logging error` (TypeError swallowed by logging) instead of the intended warning. The variable is now a structured field; resolution behavior unchanged (absent → empty string).
- **`RoutedPlugin.RouterIn()`**: restored as a deprecated alias of `get_router()` (`DeprecationWarning`); the rename in 2.5.x broke plugins still calling `self.RouterIn()`.
- **`TrustedBase.call_plugin()`**: propagates the current request tenant (`_current_tenant_id` ContextVar) instead of the frozen `ctx.tenant_id`, so nested plugin calls keep their tenant when `tenancy.enabled=true`. Falls back to `ctx.tenant_id` when no tenant is set.

### CI
- **Tenant isolation tests run against a real PostgreSQL** (service `postgres:16` + `XCORE_TEST_PG_URL` in the test job; `asyncpg` installed on demand). Integration tests updated to assert `set_config` with a bound value instead of the old raw `SET search_path` SQL.

## [2.9.0] - 2026-10-12

### Added
- **`@action(permission_groups=[[...], [...]])`** — alternative permission groups (OR of AND): satisfied if the principal fully covers at least one declared group, for role hierarchies where several distinct permissions each grant sufficient access on their own (e.g. a tenant owner *or* a platform admin) — `permissions` alone would require both at once. Independent and combinable with `permissions`. Enforced by `ActionPermissionMiddleware` the same way as `permissions` (fail-closed). New `LifecycleManager.get_action_permission_groups()`.
- **`@action(side_effect="read"|"write"|"outbound")`** — orthogonal to `permissions`: declares how consequential an action is once a call is authorized, rather than who's authorized to make it. Purely informational — the kernel enforces nothing on it; it's for an external consumer (e.g. a bridge exposing actions as LLM tools) to decide whether an action can be a direct tool or needs approval first. Raises `ValueError` at decoration time for any value outside the three.
- **`ActionSchema.input_json_schema` / `.output_json_schema`** — the real JSON Schema (nested fields, defaults, constraints) from the pydantic `Model` that `@schema` now builds once and reuses for both validation and this export, instead of `@schema` and `@validate_payload` each building their own `Model` from the same `input` dict. The existing flat `{field: type_name}` `input`/`output` dicts are unchanged — still what `BreakingChangeDetector` compares.
- **`ActionSchema.permissions` / `.permission_groups` / `.side_effect`** — mirrored from the function attributes so external tooling can read schema *and* authorization/risk metadata for every action from `schema_registry` alone, without instantiating each plugin's `LifecycleManager`.

### Changed
- **`AutoDispatchMixin._register_schemas()` now registers an `ActionSchema` entry for every `@action`**, not only those with `@schema` also stacked underneath. Before this, an action declaring only `permissions`/`permission_groups` (no `@schema`) never reached `schema_registry` at all — silently invisible to anything reading that registry instead of going through each plugin's `LifecycleManager`.

## [2.8.1] - 2026-10-07

### Added
- **Action permissions middleware** (`ActionPermissionMiddleware`): enforces `@action(name, permissions=[...])` declarations against the resolved principal. Fail-closed: explicit permissions without principal are denied. Separate from `PermissionEngine/PolicySet` (plugin-to-plugin ACL). New `get_action_permissions()` method on `LifecycleManager`.

### Changed
- Middleware pipeline updated: `tracing → rate_limit → auth_resolver → action_permissions → permissions → retry`
- Version bump to 2.8.1 across `__version__.py`, `pyproject.toml`, and `CLAUDE.md`

## [2.7.1] - 2026-10-02

Maintenance release — **no runtime change**: `xcore/` and the dependency ranges in `pyproject.toml` are identical to 2.7.0, so the published wheel behaves exactly like 2.7.0. It ships the repository-side security refresh and test/CI fixes below.

### Security
- **`poetry.lock` refreshed to close 11 Dependabot alerts** (1 critical, 6 high, 4 medium) by a targeted update of four packages, with no change to `pyproject.toml` constraints: `anyio` 4.14.1 → 4.15.1 (fixed in 4.14.2), `urllib3` 2.7.0 → 2.8.0, `virtualenv` 21.6.0 → 21.14.3 (fixed in 21.7.13) with its dependency `python-discovery` 1.4.3 → 1.6.1, and `mkdocs-material` 9.7.6 → 9.7.7. This matters for anything that installs from the lock — development, CI, Docker builds based on it; users who `pip install XCoreRuntime` resolve their own dependency versions and are not pinned by it.
- CodeQL alert #29 (`py/clear-text-logging-sensitive-data`) reviewed and dismissed as a false positive: the flagged "secret" is the enum literal `ExecutionMode.TRUSTED = "trusted"`, logged by `ActivatorRegistry.register()`. No code change.

### Fixed
- **A test permanently lowered the pytest process's address-space limit**: `TestMemoryLimiter.test_apply_positive` really called `MemoryLimiter.apply(512)` in the test process. `RLIMIT_AS` is irreversible (the hard limit drops) and applies to the rest of the session: each thread created afterwards reserves ~72 MB of address space, and after about eight `threading.Thread.start()` raised `RuntimeError: can't start new thread` — which failed the `TestClient`-based tests placed later in the run on Python 3.14 (never on 3.12/3.13, depending on the interpreter's memory footprint). The test now asserts the `setrlimit` call with `resource.setrlimit` patched, and an autouse fixture in `tests/conftest.py` fails any test that changes `RLIMIT_AS`/`RLIMIT_DATA`/`RLIMIT_CPU` of the process.

### Changed
- **CI now also tests on Python 3.14** (matrix `3.12`, `3.13`, `3.14`): 3.14 is inside the supported range (`requires-python >=3.12,<4.0`) and is the development version, but was never exercised by the matrix.

### Notes
- On non-`main` branches the `Tests & Coverage` jobs run with `STRICT=0` (`make test-cov STRICT=0 || echo …`), so a failing test does not turn them red; only `Quick Test` and the strict run on `main` do. Unchanged here.

## [2.7.0] - 2026-10-01

### Changed
- **BREAKING (packaging): most backend-specific dependencies moved from hard requirements to opt-in extras.** A plain `pip install XCoreRuntime` no longer pulls in SQLAlchemy, database drivers, Redis, Celery, Alembic, the OTLP exporter, or `python-dotenv`. Each one was audited against actual usage in `xcore/` — `ServiceContainer`'s per-service providers (`xcore/services/container.py`) already import these lazily, only when the matching `services.*` config entry is present — and moved into a matching extra if it isn't needed for `import xcore` or the zero-config boot path:
  - `XCoreRuntime[postgres]` — SQLAlchemy (`[asyncio]`) + `psycopg2`, for `postgresql://` URLs in `services.databases`
  - `XCoreRuntime[sqlite]` — SQLAlchemy (`[asyncio]`) + `aiosqlite`, for `sqlite+aiosqlite://` URLs
  - `XCoreRuntime[db]` — both of the above combined
  - `XCoreRuntime[migrations]` — Alembic, only used by `MigrationRunner` (already imported on demand, with a clear `ImportError` message if missing)
  - `XCoreRuntime[redis]` — for `services.cache`/`services.scheduler` `backend: redis` or `tiered` (the default `memory` backend needs none of it)
  - `XCoreRuntime[worker]` — Celery, only instantiated when `services.xworker.enabled: true` (`False` by default)
  - `XCoreRuntime[tracing]` — the OTLP/HTTP exporter, only imported when `observability.tracing.endpoint` is set (console export, already in core, is the default)
  - `XCoreRuntime[dotenv]` — `.env` loading, already gracefully optional in the code (`try`/`except ImportError`)
  - `XCoreRuntime[metrics]` — `prometheus-client`, for `observability.metrics.backend: prometheus`. This closes a real gap: the package was imported by core runtime code (`kernel/observability/metrics.py`, `xcore/__init__.py`) but previously only listed under dev dependencies — a production install could never actually get it.
  - `XCoreRuntime[all]` — everything above, plus `sdk`/`xcli`/`cpp`

  **If you relied on a bare `pip install XCoreRuntime` for a working database, Redis cache/scheduler, Celery worker, migrations, OTLP export, `.env` loading, or Prometheus metrics, add the matching extra(s).** `apscheduler` stays in core: `SchedulerConfig.enabled` defaults to `True`, so the scheduler runs out of the box (in-memory backend) even with zero configuration — same for `opentelemetry-api`/`-sdk`, imported unconditionally at module load by `kernel/observability/tracing.py`.
- **Dependency versions refreshed**: `fastapi[standard]` 0.135→0.141, `pydantic` 2.11→2.13, `sqlalchemy` 2.0→2.1 (now pinned with `[asyncio]` in every DB extra — it was previously relying on `aiosqlite` to pull in `greenlet` transitively, which silently broke a Postgres-only install), `redis[hiredis]` upper bound raised 8→9, `apscheduler` →3.11.3, `opentelemetry-api`/`-sdk`/`-exporter-otlp-proto-http` 1.27→1.45, `alembic` →1.20, `python-dotenv` →1.2, `psycopg2` →2.9.13, `prometheus-client` 0.25→0.26 (dev dependency and new `metrics` extra aligned to the same constraint — `poetry lock` rejects mismatched ones for the same package). All backend extras are duplicated into `[tool.poetry.group.dev.dependencies]` so `poetry install --with dev` (what CI runs, without `--extras`) still exercises every backend in tests.

### Fixed
- **`import xcore` crashed on a plain `pip install XCoreRuntime`**: the extras split above was not exercised against a minimal install (CI installs the dev group, which still carries every backend). `xcore/sdk/__init__.py` imported `BaseAsyncRepository`/`BaseSyncRepository` — and therefore SQLAlchemy — at import time, and `xcore.kernel.security` pulls `xcore.sdk` in, so `import xcore` raised `ModuleNotFoundError: No module named 'sqlalchemy'` and nothing could boot. Found by building the wheel and installing it in a clean virtualenv before release. The two SQL adapters are now resolved on demand (PEP 562 `__getattr__`): `from xcore.sdk import BaseAsyncRepository` behaves exactly as before when SQLAlchemy is installed, and raises an explicit `ImportError` (`pip install 'XCoreRuntime[db]'`) otherwise; they are listed in `xcore.sdk.__all__` only when SQLAlchemy is importable, so `from xcore.sdk import *` never fails for a dependency the user does not need. Verified in a clean venv with only the base dependencies: `import xcore`, zero-config boot, a trusted and a sandboxed plugin loaded and called, and repeated reloads.
- New regression tests (`tests/unit/test_optional_dependencies.py`) simulate that minimal install in a subprocess (`sys.modules[<pkg>] = None` for SQLAlchemy, Redis, Celery, Alembic, the DB drivers and prometheus-client): `import xcore`, the explicit adapter error, and a zero-config boot.

## [2.6.8] - 2026-10-01

### Fixed
- **A healthy sandboxed worker was killed after 10 cumulative CPU-seconds, then the plugin went `FAILED`**: `RLIMIT_CPU` counts the process's *total* CPU time since it started, but the worker set it once at startup (soft 10 s / hard 15 s, from a hardcoded `_SANDBOX_MAX_CPU_SEC=10`). The kernel's default `SIGXCPU` action terminates the process, and no handler exists (`signal` is forbidden to plugins) — so any plugin doing real work was killed after a few minutes of ordinary requests, restarted, killed again, and marked `FAILED` after `max_restarts` (3). Since `sandboxed` is the default execution mode (2.6.2), this hit every plugin that doesn't declare `execution_mode`. The limit is now two-level:
  - **soft limit = CPU budget per request** (`SandboxConfig.max_cpu_seconds`, default 10): the worker re-arms it to "CPU already consumed + budget" before every call (`_arm_cpu_budget`, `resource` is imported before the import guards go up). A request that burns more than its budget is still killed by `SIGXCPU`.
  - **hard limit = lifetime ceiling of a worker generation** (`SandboxConfig.max_cpu_lifetime_seconds`, default 3600, +5 s grace). A hard limit can never be raised without privilege, so it stays a kernel-enforced backstop a plugin cannot lift. Before reaching it the worker **recycles itself** between two requests (exit code `RECYCLE_EXIT_CODE`, 75) instead of being killed mid-request; `SandboxProcessManager` restarts it without counting a crash.
  Verified end-to-end with the real worker process: 8 requests of 0.5 s CPU each under a 1 s per-request budget all succeed (4 s cumulative — the old behavior killed the worker after the first couple); with a 4 s lifetime ceiling the worker exits with code 75 after 3 requests, not `-24` (`SIGXCPU`).
  **Behavior change to be aware of**: the kernel-enforced CPU backstop moves from 15 CPU-seconds per worker to 3600 per worker generation. Runaway requests are still bounded by the 10 s per-request soft limit and by the manager's wall-clock IPC timeout (`resources.timeout_seconds`, which kills and restarts a stuck worker); both settings are configurable.
- **A sandboxed plugin that crashed rarely still ended up `FAILED` for good**: `SandboxProcessManager._restarts` was only reset in `start()`, so three crashes spread over weeks exhausted `max_restarts`. If the subprocess ran at least `SandboxConfig.restart_reset_after` (60 s) before crashing, the restart sequence now starts over; a crash loop is still capped.

### Added
- **The event loop being frozen by synchronous plugin code is now visible and attributable.** A Trusted plugin runs on the application's single event-loop thread: CPU work, `time.sleep()` or a blocking call between two `await`s suspends every request, `asyncio.wait_for(timeout=...)` cannot interrupt it (measured: a `handle()` burning 1 s of CPU with `timeout_seconds: 0.2` returned `status: ok` after 1000 ms), and under the GIL threads do not help CPU-bound work. `LifecycleManager.call()` now times each synchronous *step* of `handle()` (`xcore.kernel.observability.blocking.watch_blocking`, transparent to results, exceptions, cancellation and timeouts) and logs `plugin blocked the event loop` with the plugin, the action and the blocked time when a step exceeds `plugins.loop_block_warn_ms` (default `250`, `0` disables; one warning per plugin per 10 s). `status()` gains `max_loop_block_ms`.
- Same detection for scheduler jobs (`scheduler job blocked the event loop` — a synchronous job runs entirely on the loop) and for synchronous hooks that exceed their `timeout` (`sync hook timed out, its worker thread keeps running`: `wait_for` stops waiting, not the thread).
- `SandboxConfig.max_cpu_seconds`, `max_cpu_lifetime_seconds`, `restart_reset_after`; `plugins.loop_block_warn_ms`.

### Documentation
- `doc/plugins/trusted-plugins.md`: why `timeout_seconds` cannot interrupt synchronous code and what the new warning means; a "Reload, Unload and Memory" section (`ctx.spawn_task` vs bare `asyncio.create_task`, what the kernel releases, `plugin instance still referenced after unload`, namespaced scheduler job ids); and the known limitation that **a reload only affects the server worker that handled the request** — there is no cross-worker reload broadcast yet.
- `CLAUDE.md`: version synced (it still said 2.5.3) and the plugin lifecycle/reload pitfalls fixed in 2.6.4–2.6.8 recorded.

### Not changed (deliberately)
- Synchronous scheduler jobs are **not** moved to `asyncio.to_thread` here: it would silently change the threading model for existing jobs (no running loop in the thread, non-thread-safe state). They are reported instead; moving them is a decision for a minor release.

## [2.6.7] - 2026-10-01

### Fixed
- **A plugin's HTTP routes were never removed on unload or reload — the old code kept serving**: `Xcore._unmount_plugin_router()` did `app.routes = [...]`, but `routes` is a read-only property in Starlette (`AttributeError: property 'routes' ... has no setter`, swallowed by the `EventBus` as an `event handler error`), and even with a working setter it filtered on `route.path`, an attribute FastAPI ≥ 0.14x's `_IncludedRouter` does not have. A reload therefore kept the previous router mounted (the old closures served requests and pinned the old plugin generation in memory) and `unload`/`disable` left a disabled plugin's endpoints reachable. Mounting now goes through a single `_mount_plugin_router()` that records the route objects `include_router()` added; unmounting removes exactly those (in place, invalidating FastAPI's route cache) plus any route whose `path` is the plugin prefix or below it. The prefix match is now segment-exact: unmounting `/plugins/shop` no longer removes `/plugins/shop2`. Boot and reload now share the same mount logic — the reload path used to always wrap the router in a second `/plugins/<name>` prefix while boot only did so when the router wasn't already prefixed — and the "plugin routes mounted" log no longer reads an undefined `wrapper` for a router that is already prefixed.
- **Unloading one instance of an Ephemeral plugin broke its sibling instances and unregistered the plugin**: every pooled instance of the same manifest shared one `sys.modules` namespace (`xcore_plugin_<name>`), and every instance's unload purged it and called `registry.unregister(<plugin>)`. Unloading or evicting one warm-pool instance made the others' lazy relative imports fail with `ModuleNotFoundError: No module named 'xcore_plugin_<name>'`, and removed the still-active plugin from the registry until the next instance happened to re-register it. Pooled instances (`LifecycleManager(..., pooled=True)`, used by `WarmPool` and `EphemeralHandler`) now get their own module namespace and leave the registry alone; `EphemeralHandler.stop()` unregisters the plugin once, when the plugin itself stops.
- **A plugin that exports a service could not be reloaded after boot**: `PluginSupervisor.boot()` step 5 registered the entire `ServiceContainer` as kernel-protected services — including the services plugins had just propagated into it — so the exporting plugin's next reload failed with `Impossible d'écraser le service protégé '<name>' (propriétaire actuel: kernel)`. Services already owned by a plugin in the registry (`PluginRegistry.service_owner()`) are now left with their owner.

### Added
- **Forced garbage collection after unload/reload, with a leak report**: a plugin instance lives in reference cycles (class, module, context, tasks), so reference counting never frees it and Python's automatic collector only reaches it after a full collection — measured on 3.14.7: a dead cycle promoted to the old generation was still alive after 11.5 million allocations on a 3-million-object heap (0 full collections ran), and the old generation of a reloaded plugin (module, state, buffers) stayed resident all that time. `LifecycleManager` now schedules one `gc.collect()` shortly after a persistent plugin is unloaded or reloaded (`_GC_DELAY_S`, 1 s; several unloads within the window share a single collection), then checks via a `weakref` that the old instance is gone. If it is not, it logs `plugin instance still referenced after unload` with the types of its referrers — the signature of a raw `asyncio.create_task`, a callback registered outside `ctx`, or a service held elsewhere. Ephemeral pool instances are exempt (short-lived young cycles; a full collection per call would cost more than it frees).
  A full collection is stop-the-world: ~15 ms on a 300 000-object heap, ~850 ms on 3 million. It happens once per unload/reload burst, never on the request path. Opt out with `plugins.gc_after_unload: false` in `integration.yaml` (default `true`).
- `PluginRegistry.service_owner(name)`; `LifecycleManager(..., pooled=...)`.
- Regression tests: `tests/unit/test_xcore_plugin_routes.py` (mount/unmount/remount against a real FastAPI app), `tests/unit/kernel/test_ephemeral_isolation.py`, `tests/unit/kernel/test_supervisor_exported_services.py` (real supervisor boot + reload), `tests/unit/kernel/test_plugin_release_watcher.py`.

## [2.6.6] - 2026-10-01

### Fixed
- **Unloading a plugin left its exported services callable in the shared container**: `PluginRegistry.unregister()` only cleans the registry, but `propagate_services()` also writes a plugin's exported services into the `ServiceContainer`'s shared dict — where they stayed after unload, reachable by every other plugin through `ctx.services` and pinning the dead plugin (instance, module, state) in memory. `LifecycleManager` now remembers what *it* wrote and removes exactly those entries at unload — never one that another plugin has since replaced.
- **A plugin's HTTP router and middlewares survived unload and reload**: `plugin_router`/`plugin_middlewares` were never reset in `_do_unload()`, so an unloaded handler kept the old router (and, through its closures, the old module), and a reload whose new code no longer exposed a router kept serving the previous one. `_collect_middlewares()` also *merged* the new `add_state()` result into the old dict (`.update`), so removed middlewares lived on. Both are now cleared at unload and replaced, not merged, on load.
- **Cancelled background tasks were not awaited before the plugin's module was dropped**: `_do_unload()` called `task.cancel()` and moved on, so the tasks' `finally` blocks ran *after* `sys.modules` had been purged. Tasks created with `ctx.spawn_task()` are now awaited after cancellation (bounded by `_TASK_CANCEL_TIMEOUT_S`, 2 s; a task that swallows `CancelledError` is logged and no longer blocks the unload). An unload triggered from inside one of those tasks no longer cancels itself.
- **`ctx.spawn_task()` leaked every finished task**: the tracking list only ever grew for the lifetime of the plugin. Finished tasks are now dropped as they complete, and a task that fails logs `spawned task failed` instead of surfacing as an unretrieved exception at garbage-collection time.

### Added
- `tests/unit/kernel/test_lifecycle_unload_cleanup.py`: router/middleware reset and replacement, exported-service removal (and respect for a service another plugin took over), cancelled-task cleanup ordering, tracking-list hygiene, unload from inside a spawned task.

## [2.6.5] - 2026-10-01

### Fixed
- **After boot, the scheduler's forced cleanup silently stopped working — and so did tenant isolation for `get_service()`**: `PluginContext.get_service()` consulted the `PluginRegistry` first. During `load_all()` the registry is still empty of core services, so it fell back to the plugin's own `ctx.services` — where the kernel had put the plugin's `_ScopedScheduler` tracker proxy (and the tenant-aware `db`/`cache` wrappers when tenancy is on). But once `supervisor.boot()` finished and ran `register_core_service()`, the registry started answering with the *raw* core objects. Any plugin loaded or reloaded after boot that did `self.get_service("scheduler").add_job(...)` therefore bypassed the tracker: the job stayed in `_JOB_REGISTRY` and APScheduler after unload, kept firing against a dead plugin, and pinned the unloaded instance, its module and its state in memory forever (verified: instance still alive after `gc.collect()`). The same bypass handed out the raw `db`/`cache` instead of `TenantAwareDB`/`TenantAwareCache`, so a plugin reloaded after boot escaped tenant isolation.
  `get_service()` now serves **kernel** services from the plugin's own context (new `PluginRegistry.is_core_service()` tells kernel services from plugin exports) and keeps resolving plugin-exported services — with their `public`/`private` scoping — through the registry.
- **Scheduler job ids collided across plugins**: `_JOB_REGISTRY` and APScheduler are global and keyed by the bare job id (`fn.__name__` by default), so two plugins that both register a `cleanup` job overwrote each other, and unloading one removed the other's job. `_ScopedScheduler` now namespaces ids as `<plugin>:<job_id>` for `add_job`, `cron` and `interval`; plugins keep using their own unprefixed ids (`remove_job`/`pause_job`/`resume_job` translate). Visible side effect: job ids shown by `scheduler.jobs()` and in the Redis job store are now prefixed with the plugin name.

### Added
- `PluginRegistry.is_core_service(name)`.
- `tests/unit/kernel/test_plugin_gc_scheduler.py`: job released and instance garbage-collectable after unload *after boot*, no job accumulation across reloads, no collision between plugins, `interval` decorator, tenant wrapping preserved by `get_service()` after boot.

## [2.6.4] - 2026-10-01

### Fixed
- **After boot, the second plugin reload/load of the whole process failed and left the plugin stuck in `FAILED`**: `LifecycleManager.propagate_services(is_reload=True)` ran `self._services.update(instance_services)`, but `self._services` *is* the `ServiceContainer`'s shared dict and `instance_services` is the plugin's `ctx.services` copy — which holds the plugin's own garbage-collection proxy (`_ScopedScheduler`) in place of the real scheduler (and tenant wrappers in place of `db`/`cache` when tenancy is on). The first reload therefore replaced the kernel's real `scheduler` in the shared container with that plugin's proxy; the next reload/load of *any* plugin then received a proxy-of-a-proxy, which the one-level `_real` unwrapping could not match against the kernel-protected service, raising `PermissionError: Impossible d'écraser le service protégé 'scheduler'`. The proxy chain also grew by one level per reload. Reproduced against a real `PluginRegistry` + `ServiceContainer` (the existing tests mocked the registry, so none of this was visible): `reload(A)` OK, then `reload(B)`, `load(C)` and `reload(A)` all failed.
  `LifecycleManager` now snapshots the services it injected (`_injected_services`, taken after tenant/GC wrapping, before `on_load`) and `propagate_services()` ignores any entry that is still *exactly* that injected object — it is received, not exported — in the registry loop, in the shared-container update and in the no-registry fallback check. Only services the plugin actually exported are written back; an attempt to replace a core service with a *different* object is still rejected. The proxy unwrapping fallback now strips every proxy level instead of one.
- **A plugin in `FAILED` could never be unloaded or reloaded**: the state machine only allowed `reset` from `FAILED`, and nothing in the kernel ever calls `reset` — so `_do_unload()` never ran for a plugin that failed mid-reload and its jobs, subscriptions, tasks and `sys.modules` entries stayed registered forever. `FAILED` now also accepts `unload` (forced cleanup) and `reload` (retry).
- **A failed `load()`/`reload()` left everything the plugin had already registered in place**: scheduler jobs, event/hook subscriptions, health checks, spawned tasks and `sys.modules` entries of a half-initialized plugin were never released. Both paths now run the forced cleanup (without calling the plugin's own hooks, whose state is inconsistent) before raising `LoadError`.

### Added
- `tests/unit/kernel/test_lifecycle_reload.py`: regression suite for reload/load *after* boot with a real registry and container (repeated reloads, cross-plugin reload, hot-load after a reload, exported services still propagated, core-service override still rejected, failed-load cleanup, unload/reload from `FAILED`).

## [2.6.3] - 2026-09-30

### Fixed
- **Sandboxed plugin logs never reached the console or `log/app.log`**: `xcore/kernel/sandbox/worker.py` hardcoded the subprocess `LOG_LEVEL` to `WARNING` when the env var wasn't set, and `SandboxProcessManager._spawn()` never set it — so a sandboxed plugin's `self.logger.info(...)` calls were dropped at the source regardless of `integration.yaml`'s `observability.logging.level`. Separately, `_watch_loop()` only ever read subprocess stderr once, in the crash path — so even `WARNING`/`ERROR`-level output from a healthy running plugin sat in the OS pipe buffer and was never drained during normal operation. Since `sandboxed` is now the default execution mode (2.6.2), this affected any plugin that doesn't explicitly declare `execution_mode`.
  Fixed by threading the real configured level through a new `KernelContext.log_level` field (set from `observability.logging.level` at boot) → `SandboxedActivator` → the subprocess `env` in `SandboxProcessManager._spawn()`, and by replacing the one-shot crash-time stderr read with a `_stderr_pump()` task that drains stderr continuously for the subprocess's whole lifetime and relays each line through the main process's logger (`xcore/kernel/sandbox/process_manager.py`).

## [2.6.2] - 2026-09-28

### Security
- **BREAKING: a plugin whose `plugin.yaml` omits `execution_mode` now defaults to `sandboxed` instead of `legacy`.** `legacy` is functionally a pure alias of `trusted` (`PluginLoader` registers the same `TrustedActivator()` for both) — meaning an unspecified plugin was silently getting full in-process trust (no AST scan restrictions, no filesystem guard, direct access to every service) rather than the safer, more restrictive default. Flagged in `reports/sandbox_dynamic_security_analysis_2026-09-28.md` / `roadmap/ROADMAP_PROGRESS.md` as a fail-open default worth a deliberate decision; the decision is fail-closed. Changed in `xcore/kernel/security/validation.py` (`ManifestValidator.load_and_validate`, the actual resolution path for a loaded plugin.yaml), `xcore/sdk/plugin_base.py` (`PluginManifest.execution_mode` dataclass default), and `xcore/sdk/manifest_schema.json` (schema default + adds the previously-missing `ephemeral` to the documented enum).
  **Migration**: any existing plugin relying on the implicit in-process default must now declare `execution_mode: trusted` (or `legacy`) explicitly in its `plugin.yaml`, or it will load as `sandboxed` and may fail on blocked imports/filesystem access it previously took for granted.
- `ExecutionMode.LEGACY` itself is unchanged and still resolves to `TrustedActivator()` when explicitly requested — only the *implicit* default moved.

## [2.6.1] - 2026-09-28

### Security
- **3 confirmed sandbox-escape techniques let a `sandboxed` plugin run arbitrary commands on the host**, found via dynamic testing (real plugins executed against a real `Xcore` instance, not static code review — see `reports/sandbox_dynamic_security_analysis_2026-09-28.md`):
  - `asyncio.create_subprocess_exec`/`_shell` — `asyncio` was on neither of the two forbidden-module lists.
  - `().__class__.__bases__[0].__subclasses__()` walking to an already-loaded `subprocess.Popen` — defeats both the static AST scan (no literal `__subclasses__`/`import subprocess` in source) and the runtime import guard (no `import` statement is ever executed; the class is already resident in memory before the guard installs).
  - Dynamic `import posix` — listed in the static scanner's `DEFAULT_FORBIDDEN` but missing from the runtime guard's `_FORBIDDEN_MODULES`; `posix` is the module `os` is built on and exposes near-equivalent primitives (`fork`, `execve`, ...).
  - Fixed in `xcore/kernel/sandbox/worker.py`: `pwd`/`grp`/`posix` added to `_FORBIDDEN_MODULES`, and a new guard layer patches the dangerous objects directly wherever they're reached from — `subprocess.Popen.__init__`, `subprocess.call`/`run`/`check_call`/`check_output`, the full `os.fork`/`os.exec*`/`os.spawn*`/`os.posix_spawn*`/`os.system`/`os.popen` family, and `asyncio.create_subprocess_exec`/`_shell` — rather than only gating imports by name. This closes the `__subclasses__()` bypass too, which a name-based fix alone cannot. Legitimate non-subprocess `asyncio` usage (`asyncio.sleep`, etc.) is unaffected — verified.
- Memory limits (`RLIMIT_DATA`/`RLIMIT_RSS`) and the filesystem guard (`allowed_paths`/`denied_paths`, directory traversal) were verified effective by the same dynamic testing — no change needed there.

## [2.6.0] - 2026-09-28

### Added
- **Persistent plugin enable/disable state** (`PluginStateStore`, `xcore/registry/state_store.py`): until now there was no way to disable a plugin short of deleting its folder — the manifest schema's `enabled` field lived under `runtime.health_check`, not on the plugin itself. `PluginLoader.load_all()` now consults a JSON file (`<plugins_dir>/../.xcore/plugins_state.json`) and skips disabled plugins at boot; `PluginSupervisor.enable()`/`disable(reason=...)` toggle the state live *and* persist it, so a process restart honors the same active/inactive set.
- **Forced garbage collection on unload/disable** (`PluginResourceTracker`, `xcore/kernel/runtime/plugin_gc.py`): `LifecycleManager._do_unload()` used to trust only the plugin's own `on_stop`/`on_unload` hooks plus `sys.modules` cleanup — no scheduler job, health check, or event/hook subscription was ever unregistered, and `PluginRegistry.unregister()` existed but was never called. The kernel now wraps scheduler/health/events/hooks at load time to track what a plugin registers, and forces their release on unload regardless of how well the plugin's own hooks behave. New `ctx.spawn_task()` for background tasks that are tracked and cancelled automatically.
- **HTTP routes unmounted on unload**: `xcore/__init__.py` only stripped a plugin's FastAPI routes from `app.routes` on reload — never on unload/disable, leaving a disabled plugin's endpoints reachable indefinitely. Extracted into `_unmount_plugin_router()`, now also subscribed to `plugin.*.unloaded`.
- **HTTP control center** on `/plugins/ipc/*`: `GET /registry` (the full plugin truth table — including disabled or never-loaded plugins, which `status()` never exposed), `POST /{name}/enable`, `POST /{name}/disable`.
- **IPC call supervision**: `PluginSupervisor.ipc_audit()`/`ipc_stats()` log every call (`plugin`, `action`, `caller`, `tenant_id`, status, duration) to a bounded audit trail, mirroring the existing `PermissionEngine.audit_log()` pattern. Exposed via `GET /plugins/ipc/audit`.
- **Event/hook supervision**: `EventBus.recent_emissions()`/`.stats()` and `HookManager.recent_emissions()` keep a record of recent emissions (event, handlers/hooks matched, errors, duration) — `EventBus` previously had no metrics at all. Exposed via `GET /plugins/ipc/events`.

### Fixed
- **`propagate_services()` broke reload/re-enable of a `TrustedBase` plugin**: `self._services` exposes the entire `ctx.services` dict for backward compatibility (including db/cache/scheduler), and `propagate_services()` tried to re-register those as the plugin's own exports. This passed on first boot (the registry doesn't protect core services until after `load_all()` runs), but any later reload raised `PermissionError: Impossible d'écraser le service protégé`. A collision on an object identical to the one already protected (received via injection, not exported) is now ignored; a genuinely different object (an actual override attempt) still raises.
- **Sandboxed subprocess wasn't recycled on IPC timeout**: `SandboxProcessManager.call()` only caught `IPCProcessDead`, not `IPCTimeoutError` — a subprocess that stopped responding without actually dying stayed unusable until the next periodic `_health_loop` check caught up with it. `call()` now recycles the subprocess immediately on either exception, on the failing request's own path, instead of waiting for the next health-check interval.
- **`PermissionEngine` audit log had no way to skip cache-hit entries**: every `allows()`/`check()` cache hit still appended to `_audit_log` unconditionally — the expensive part (event emission) was already skipped on cache hits, but the log append wasn't. New optional `PermissionEngine(audit_cache_hits=False)` skips it; default (`True`) keeps the existing behavior (complete audit trail) unchanged.
- **Stray temp directories from crashed test runs**: `tests/conftest.py`'s `plugins_dir`/`temp_dir` fixtures already clean up via `yield` + `shutil.rmtree`, but that teardown never runs if a test crashes hard (e.g. `SIGKILL`) before reaching it. `temp_dir` now uses the same distinguishing `xcore_test_` prefix as `plugins_dir`, and a new session-scoped autouse fixture sweeps any `xcore_test_*` directories left behind in the system temp dir at the end of the run — scoped to that exact prefix only, never a broader temp-dir sweep.

### Changed
- **Trimmed unused core dependencies**: `uvicorn` and `pydantic-settings` were never imported anywhere in `xcore` — both are already pulled in transitively by `fastapi[standard]` (confirmed against its own metadata) for anyone who needs them. `rich` had zero usage in the core package (it belongs to `xcorecli`, a separate install). `pydantic[email]` is now plain `pydantic` — `EmailStr`/`email-validator` were never used, and `fastapi[standard]` already brings in `email-validator` regardless. No behavior change; `poetry.lock` regenerated to match.

## [2.5.3] - 2026-09-09

### Fixed
- **`PluginLoader.shutdown()`**: `_stop_one` coroutine was defined but never awaited — `self._handlers.clear()` was called immediately, bypassing all plugin cleanup (`on_unload` hooks, resource release). Now uses `asyncio.gather` with timeout per handler before clearing.
- **`AutoDispatchMixin.handle()`**: Scanned `dir(self)` on every dispatch (O(N) per call). Added lazy `_build_action_map()` that pre-computes a `dict[action_name → method]` for O(1) dispatch.
- **`RoutedPlugin`**: Method named `RouterIn()` but `lifecycle.py` looks for `get_router()` — renamed to `get_router()` for consistency.
- **`PermissionEngine` cache**: Unbounded `dict` grew forever within process lifetime. Replaced with `OrderedDict`-based LRU cache (max 10,000 entries) with automatic eviction of oldest entries.
- **TenantAware wrappers** (`TenantAwareCache/DB/Scheduler`): `__getattr__` proxy hid API surface from IDEs and mypy. Added explicit method declarations for `mget`, `mset`, `disconnect`, `ping`, `stats` (Cache), `connect`, `disconnect`, `ping`, `status`, `engine` (DB), `start`, `shutdown`, `health_check`, `status` (Scheduler).
- **Version mismatch**: `__version__.py` was `2.3.3`, `pyproject.toml` was `2.5.2`, README badge was `v2.3.5`. Synced all to `2.5.2`.
- **Dead code**: Removed unused `__TenancyConfig` dataclass in `configurations/sections.py`.
- **`_is_db_adapter()`**: Fragile class-name-suffix detection replaced with `isinstance()` checks against actual adapter classes, with fallback for missing imports.
- **`RedisCacheBackend.clear()`**: Called `flushdb()` which deleted the entire Redis database (not just cache keys). Now uses `SCAN + DELETE` to only remove matching keys.
- **`TenantAwareDB._set_tenant_schema()`**: Used unquoted f-string in `SET search_path TO {tenant}, public`. Now quotes the identifier with double quotes (`"{tenant}"`) for PostgreSQL defense-in-depth against injection.

### Changed
- **Version synced to 2.5.3** across `__version__.py`, `pyproject.toml`, and README badge.

## [2.5.1] - 2026-08-20

### Fixed
- **`[cpp]`/`[all]` extras removed (urgent)**: `2.5.0` shipped `cpp = ["xscanner>=0.1.0"]`, but `xscanner` on PyPI is an unrelated third-party package — we never owned that name. `pip install XCoreRuntime[cpp]` would have silently installed a stranger's package instead of failing. Dropped both extras until the real accelerator package (`xcorescanner`) is published; `[sdk]` and `[xcli]` are unaffected.

## [2.5.0] - 2026-08-20

### Added
- **Optional extras** (`[project.optional-dependencies]`): `pip install XCoreRuntime[sdk]` (full plugin-author SDK, [`xcdk`](https://pypi.org/project/xcdk/)) and `pip install XCoreRuntime[xcli]` ([`xcorecli`](https://pypi.org/project/xcorecli/), the `xcli` command). `[cpp]`/`[all]` were part of this release but immediately broken — see `2.5.1`.

## [2.4.4] - 2026-08-20

First release actually published to PyPI as **`XCoreRuntime`** — `pip install XCoreRuntime` now works. `2.4.0`–`2.4.3` were cut while the release pipeline itself was still being fixed and never successfully reached PyPI (see `Fixed` below); no functional difference to document for those beyond what's already in `2.4.0`.

### Changed
- **PyPI distribution renamed to `XCoreRuntime`**: the registered PyPI project isn't `xcore` — `pyproject.toml`'s `name` didn't match, so the project-scoped `PYPI_TOKEN` was rejected with `403 Invalid API Token`. The **import name is unaffected**: `import xcore` still works, only `pip install <name>` changes.
- **`xcoresdk`/`xcoreCli` git dependencies dropped**: PyPI rejects any package whose metadata declares a direct VCS dependency (`xcoresdk @ git+https://...`). Removing them broke `import xcore` itself (`ModuleNotFoundError: No module named 'sdk'` — `xcore/kernel/security/section.py` and `validation.py` imported `PluginDependency` from the external `sdk` package unconditionally, not just as an SDK convenience). Fixed by vendoring the pre-extraction SDK source (`xcore/sdk/plugin_base.py`, `decorators.py`, `routers.py`, `mixin/ipc.py`, `adapter/*.py`) back locally: the kernel now depends on nothing external, and `xcore.sdk`'s newer features (`EventMixin`, `HookMixin`, `ObservabilityMixin`, `ScheduledMixin`, `cached`/`cron`/`interval`/`health_check`, `AutoMixin`, Mongo/Redis repositories) are picked up automatically if the `xcdk` package happens to be installed (`[sdk]` extra), and simply absent otherwise — no fake no-op fallbacks.
- **`xcore/kernel/security/{section,validation}.py`**: `PluginDependency` now imported from `...sdk.plugin_base` (local) instead of the external `sdk` package.

### Fixed
- **Release pipeline couldn't actually release**: `release.yml` only triggered on `push: tags:`, but the version-bump commit + tag pushed by `release-manual.yml` use the default `GITHUB_TOKEN` — GitHub deliberately never cascades a `push` event triggered by `GITHUB_TOKEN` into other workflow runs (anti-loop protection). `v2.3.5`(era) tags were pushed with no build/publish/release ever firing. `release.yml` now also accepts `workflow_dispatch` with a `tag` input, and `release-manual.yml` explicitly calls `gh workflow run release.yml -f tag=vX.Y.Z` after pushing the tag.
- **`pypa/gh-action-pypi-publish` token wiring**: the PyPI API token was passed via `env: PYPI_TOKEN`, which the action never reads (it only reads the `password:` input) — publish step silently no-op'd on auth. Fixed to `with: password: ${{ secrets.PYPI_TOKEN }}`.
- **`.github/workflows/labeler.yml`**: contained the label-mapping *config* (`"core": - changed-files: ...`) instead of a workflow definition — GitHub tried to parse it as a workflow and failed on every push. Moved the mapping to `.github/labeler.yml` (where `pr.yml`'s existing `🏷️ Auto Label` job already expected it) and deleted the broken duplicate workflow file.
- **`docs.yml`**: missing `permissions:` block meant the Netlify PR-preview comment step failed with `Resource not accessible by integration`. Added `contents: read` / `pull-requests: write`.
- **`xcore/kernel/security/validation.py`** isort ordering (introduced by the SDK-vendoring fix above).

### New tooling
- **`.github/workflows/release-manual.yml`**: `workflow_dispatch`-only release trigger — bump `pyproject.toml` (explicit version or `patch`/`minor`/`major`/pre-release), commit, tag, push, and dispatch `release.yml`. Supports `dry_run`.

## [2.4.0] - 2026-08-20

### Added
- **Real OpenTelemetry SDK integration and distributed trace propagation** (W3C `traceparent`, HTTP + sandbox IPC) — completes the tracing work started in `2.3.5`. See `doc/observability/observability.md`.
- **Tiered cache backend** follow-up work, and general V2 Industrialization roadmap close-out (PR #271).

## [2.3.5] - 2026-08-10

Closes out the V2 Industrialization roadmap: the two remaining ⚠️ items (Full OpenTelemetry, Distributed Tracing) are now implemented, and Advanced Hot Cache gets a tiered backend. V2 is now maintained in patch-release mode through December while running in production — see `ROADMAP_PROGRESS.md` for the V3 timeline decision.

### Added
- **Real OpenTelemetry SDK integration**: `Tracer`/`Span` (`xcore/kernel/observability/tracing.py`) now back onto a real `TracerProvider` when `observability.tracing.backend: opentelemetry` — console export (`SimpleSpanProcessor`, immediate) by default, OTLP/HTTP export (`BatchSpanProcessor`) when `endpoint` is set. Public API unchanged, fully backward compatible with the previous noop implementation.
- **Distributed trace propagation (W3C TraceContext)**: a single `trace_id` now survives across process boundaries. `TraceContextMiddleware` (new, `xcore/kernel/observability/http_middleware.py`) extracts the incoming `traceparent` HTTP header before any span opens; the sandbox IPC channel (`sandbox/ipc.py` / `sandbox/worker.py`) injects/parses `traceparent` across the hop to a sandboxed subprocess. New `inject_trace_context()` / `extract_trace_context()` helpers, and `span(..., context=...)` to parent a span explicitly.
- **`Tracer.shutdown()`**: flushes and stops the `TracerProvider`, wired into `Xcore.shutdown()`. Without it, spans still sitting in the `BatchSpanProcessor` buffer at process exit were silently dropped.
- **Tiered cache backend** (`backend: tiered` in `services.cache`): `TieredCacheBackend` (`xcore/services/cache/backends/tiered.py`) — memory L1 in front of Redis L2, read-through with backfill, write-through. No cross-node invalidation push (bounded by `ttl`) — documented trade-off, see `doc/services/cache.md`.
- New dependencies: `opentelemetry-api`, `opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-http`.

### Changed
- **`ServerConfig.host` default**: `0.0.0.0` → `127.0.0.1`. Deployments that need to bind all interfaces (containers, LB in front) now do so explicitly via `app.server.host` in `integration.yaml` or `XCORE__APP__SERVER__HOST`.

### Fixed
- **Silent exception swallowing**: 3 bare `except: pass` blocks now log at debug level instead of discarding the error — `sandbox/ipc.py` (`IPCChannel.close`), `sandbox/worker.py` (`plugin.on_unload`), `tenancy/services.py` (`_set_tenant_schema` cleanup).
- **`sandbox/ipc.py`**: replaced `logging.getLogger()` with the project's `get_logger()`.

### Documentation
- `doc/observability/observability.md`: documented the real tracing backend, distributed propagation (HTTP + IPC), exporter selection table, and a new gotcha — `self.tracer`/`self.metrics`/`self.health` are `None` inside ephemeral/sandboxed plugins (no `PluginContext` injected there); automatic supervisor-level tracing still covers those calls without any plugin code.
- `doc/services/cache.md`: documented the `tiered` backend and its cross-node staleness trade-off.

## [2.3.4] - 2026-08-04

### Added
- **Ephemeral documentation**: New `doc/plugins/ephemeral-plugins.md` guide covering what Ephemeral mode is, when to use it, the warm pool lifecycle, configuration (per-plugin + global), plugin authoring, monitoring, and tuning advice. Registered in `mkdocs.yml`. Updated `execution-modes.md` (3-mode comparison table + Ephemeral section), `plugin-anatomy.md` (manifest reference), and `xcore-config.md` (`plugins.ephemeral` section).
- **CI/CD Netlify**: `docs.yml` now deploys MkDocs to Netlify instead of GitHub Pages. Production deploy on push `main` / tags / manual, deploy preview on PR. Requires `NETLIFY_AUTH_TOKEN` + `NETLIFY_SITE_ID` secrets. Build is now strict (`mkdocs build --strict`).

### Fixed
- **Doc links**: Fixed 6 broken relative links (`quickstart.md`, `advanced/multi-tenancy.md`, `sdk/examples/demo-plugin.md`) that made the strict MkDocs build fail.

### Fixed
- **Ephemeral per-plugin config**: `EphemeralActivator` now reads the `ephemeral:` block from `manifest.extra` when the manifest has no `ephemeral` attribute (the SDK's `PluginManifest` does not parse it as a field). Per-plugin config in `plugin.yaml` now works as documented, with global fallback preserved.
- **warm_pool.py**: Replaced `logging.getLogger()` with `get_logger()` from `xcore.kernel.observability` to comply with project logging conventions. Converted all 11 logger calls from `%s` stdlib style to structured kwargs logging.

### Documentation
- **ROADMAP_PROGRESS.md**: Updated V2 progress from 70% to 85% — Ephemeral mode and Warm Pool were already implemented but marked as not done. Corrected status for Hot Cache (now ⚠️). Added "Points d'Attention" section noting duplicate `kernel/middlewares/` directory.

## [2.3.3] - 2026-06-08

### Added
- **Mode Éphémère (Ephemeral Mode)**: Introduced a new execution mode for plugins that optimizes RAM usage on the host machine during hot reloads. This enables fully stateless plugins and reduces resource footprints.
- **Plugin Warm Pool**: Implemented a warm pool mechanism to accelerate plugin activation and lifecycle transitions.

### Changed
- **Event Bus Performance**: Optimized the `EventBus` for single-handler dispatch, reducing overhead for simple event flows.
- **Hot Reloading**: Optimized the hot reloading process to be more memory-efficient by leveraging ephemeral handlers.
- **Runtime Supervisor**: Updated the supervisor to manage ephemeral plugin instances and warm pools efficiently.
- **Internalization**: Updated RBAC error messages to English for better consistency.

### Fixed
- **Resource Management**: Addressed potential memory leaks during repeated hot reloads by implementing strict ephemeral lifecycle management.

## [2.3.2] - 2026-06-05

### Added
- **Python 3.12 Support**: Upgraded codebase and CI pipelines to support Python 3.12.
- **C++ Security Scanner**: Integrated high-performance `scanner_core` C++ extension for deeper security analysis.
- **Event Bus Singleton**: Implemented a global `EventBus` singleton available at configuration time, injected directly into middleware parameters.
- **Enhanced CI/CD**: Added comprehensive test coverage reporting and PR size validation to GitHub Actions.
- **CORS Configuration**: Centralized CORS configuration in `integration.yaml`.

### Changed
- **Modularization**: Decoupled core runtime from SDK and CLI.
    - `xcoreCli` is now an external dependency (`git+https://github.com/xcore-team/xcoreCli.git`).
    - `xcoresdk` is now an external dependency (`git+https://github.com/xcore-team/xcoreSDK.git`).
- **Internal Refactoring**:
    - Complete overhaul of the middleware pipeline for better performance and extensibility.
    - Improved database container connection handling with explicit session verification.
- **Documentation**: Migrated documentation system to MkDocs for better maintainability and rich search capabilities.

### Fixed
- **Plugin Sandbox**: Fixed a bug where environment variables were not correctly injected into the plugin context if missing from the manifest.
- **Database Reliability**: Resolved an issue where database connections could fail due to unverified sessions; added automatic verification before usage.
- **Plugin CLI**: Fixed various bugs in plugin-related CLI commands.

## [2.3.1] - 2026-05-29

### Fixed

- **database/session**: Connections were failing silently because the session was not verified before use. Added an explicit check on the session state (`is_active`) before each operation, with automatic reconnection if the session is expired or closed.
- **database/async_sql**: `pool_pre_ping=True` raised `ping() missing 1 required positional argument: 'reconnect'` when using the `aiomysql` driver. Pre-ping is now disabled automatically for `aiomysql` and `cymysql`, and is compensated by a pessimistic event listener (`engine_connect`) and `pool_recycle`.
- **database/async_sql**: Improved handling of dead connections — `OperationalError` and `DisconnectionError` errors during rollback are now caught and logged instead of crashing the worker.
- **database/_utils**: The `read_timeout` and `write_timeout` parameters are exclusive to `pymysql`. `sanitize_connect_args()` now filters them out for `aiomysql` with an explicit warning, avoiding a silent connection error.
- **database/migrations**: `MigrationRunner._is_async()` did not recognize the `+aiomysql` and `+asyncmy` suffixes, forcing the synchronous path on async connections. Both drivers are now included in `async_markers`.
- **database/container**: The `DatabaseConfig` configuration did not expose certain production parameters (`pool_timeout`, `pool_reset_on_return`, `connect_args`, `isolation_level`, `execution_options`). These fields are now read from `integration.yaml` and passed to the adapters.

### Improved

- **CI/CD**: Updated `ci.yml` workflow — refined the coverage step, reviewed PR labels, and added the `pr.yml` workflow to validate PR titles (conventional commits) and PR sizes.
- **CI/CD**: `security.yml` workflow — restricted Bandit scans to existing folders (`xcore/`, `tests/`) to eliminate false positives on `extensions/` and `plugins/`.
- **Tests**: Fixed `test_tenancy.py` test — aligned assertion with actual `ContextVar` behavior after reset.
- **Documentation**: Complete overhaul of the CLI section (`doc/cli/`) with detailed guides for installation, configuration, and the `worker`, `plugin`, `sandbox`, `manager`, and `migration` commands. Added the SDK API reference (`doc/sdk/api/`).
- **Observability**: Enriched `XcoreLogger` with structural support for contextual fields; extended `MetricsCollector` with documented `memory` and `prometheus` backends.

## [2.3.0] - 2026-05-14

### Added
- **Multi-tenancy Native (Axe 1)**:
    - `TenantMiddleware`: Extracts `tenant_id` from HTTP header (`X-Tenant-ID`) or subdomain; injects `request.state.tenant_id`.
    - `TenantAwareCache`: Wraps cache and automatically prefixes all keys with `{tenant_id}:`.
    - `TenantAwareDB`: Wraps SQL adapters and executes `SET search_path TO {tenant_id}, public` (PostgreSQL) before each query.
    - `TenantAwareScheduler`: Prefixes APScheduler `job_id` with `{tenant_id}:`.
    - `wrap_services_for_tenant()`: Replaces services in plugin context at each call; zero code changes for existing plugins.
- **IPC Authorization (allowed_callers)**:
    - `IPCAuthMiddleware`: First middleware in the pipeline; checks `allowed_callers` declared in `plugin.yaml`.
    - **Deny-by-default**: IPC calls are denied if the list is empty or missing. Direct HTTP calls (caller=None) still pass.
    - `PluginLoader.get_manifest(name)`: Added method to retrieve manifest from middleware.
- **@schema Decorator (Axe 3)**:
    - Versioned decorator with built-in validation (Pydantic).
    - `SchemaRegistry`: Singleton storing all schemas declared via `@schema`.
    - `BreakingChangeDetector`: Detects breaking changes between two registry versions.
    - CLI: `xcore plugin validate --check-breaking schemas_v1.json`.
- **Configuration**:
    - `tenancy:` section in `integration.yaml` with 8 flags: `enabled`, `header`, `subdomain`, `default_tenant`, `isolate_cache`, `isolate_db`, `isolate_scheduler`, `enforce_ipc`.
    - `TenancyConfig` dataclass in `configurations/sections.py`.
    - `allowed_callers: list[str]` added to `PluginManifest`.
- **Testing**:
    - 58 new tests: `tests/unit/kernel/test_tenancy.py` (41) and `tests/integration/test_tenancy_integration.py` (17).
- **Documentation**:
    - `doc/guides/tenancy.md`: Complete multi-tenant guide.
    - `doc/guides/plugin-manifest.md`: `plugin.yaml` reference.
    - `doc/reference/configuration.md`: Documented `tenancy:` section.
    - `doc/reference/sdk.md`: Documented `@schema`.
    - `doc/guides/security.md`: IPC and `allowed_callers` section.
    - `doc/architecture/decisions.md`: Decisions 7 (location), 8 (IPC deny-by-default), 9 (@schema source of truth).

## [2.2.1] - 2026-05-24

### Fixed
- **database/async_sql**: `pool_pre_ping=True` caused `ping() missing 1 required positional argument: 'reconnect'` with aiomysql. Pre-ping is now disabled automatically for aiomysql/cymysql and compensated by a pessimistic event listener + `pool_recycle`.
- **database/migrations**: `MigrationRunner._is_async()` did not recognize `+aiomysql` and `+asyncmy` drivers, forcing synchronous path on async connections.
- **database/_utils**: `read_timeout` and `write_timeout` are pymysql-only parameters. `sanitize_connect_args` now filters them for aiomysql with an explicit warning.

## [2.2.0] - 2026-05-24

### Added
- **DatabaseConfig**: New configurable pool parameters in `xcore.yaml`: `pool_pre_ping`, `pool_recycle`, `pool_timeout`, `pool_reset_on_return`, `connect_args`, `isolation_level`, `execution_options`.
- **database/adapters/_utils.py**: New module for driver detection and connection argument sanitization.

### Fixed
- **database/async_sql**: Fixed stale connections (MySQL/MariaDB) after `wait_timeout`.
- **database/async_sql**: Added missing `@asynccontextmanager` on `session()`.
- **database/async_sql + sql**: Added missing `disconnect()`.
- **database/async_sql + sql**: Improved error handling during rollback on dead connections.

## [2.2.0] - 2026-05-14

### Changed
- **Security**: Removed `python-jose` and `python-ecdsa` to eliminate vulnerability to Minerva timing attacks (CVE-2024-23342).
- **Cleanup**: Removed 7 unused dependencies (`pillow`, `watchdog`, `user-agents`, `aiocache`, `toml`, `mysql-connector-python`).
- **Optimization**: Moved `psutil` to dev dependencies and `markdown` to docs dependencies.

## [2.1.3] - 2026-05-13

### Added
- **XWorker (Native Celery)**: Full Celery integration in `ServiceContainer`.
- **CLI xcore worker**: Command to manage FastAPI and Celery processes (`start`, `stop`, `status`, `logs`, etc.).
- **Extended Configuration**: FastAPI constructor parameters and uvicorn parameters configurable via YAML.
- **Declarative Middleware System**: Automatic loading from `integration.yaml`.

## [2.1.2] - 2026-04-29

### Fixed
- 13 critical test failures resolved (kernel, permissions, sandbox).
- AST Scanner: detection of bypasses via import aliases.

### Improved
- **Performance**:
    - LRU Cache on `PermissionEngine`: +34% throughput.
    - Native `mset`/`mget` on Redis: up to 77x faster on batch operations.
    - Pre-compiled regex in `Policy.matches()`: short-circuit in 0.4 µs.
- **Quality**:
    - `pytest-benchmark` integration.
    - Pre-commit hooks for black, isort, and flake8.
    - `pyproject.toml` migrated to PEP 621.

## [2.0.0] - 2026-04-15

### Added
- **Plugin-First Architecture**: Modular kernel, separation of Kernel / Services / Plugins.
- **Advanced Sandboxing**: OS subprocess isolation, JSON-RPC 2.0 communication.
- **ServiceContainer**: Dependency injection for DB (SQLAlchemy 2.0), Cache (Redis/Memory), Scheduler (APScheduler).
- **MiddlewarePipeline**: Pre-compiled pipeline (Tracing → RateLimit → Permissions → Retry).
- **SDK**: `@action`, `@router`, `@validate_payload`, `AutoDispatchMixin`, `RoutedPlugin`.
- **RBAC**: Pluggable `AuthBackend` + declarative `RBACChecker`.
- **StateMachine**: FSM per plugin with validated transitions.
- **PluginRegistry**: Metadata, dependencies, semver versioning.

## [1.x] - Legacy

### Added
- Initial stable release based on FastAPI.
- Monolithic plugin system without isolation.
- Limited support for asynchronous services.
