# tipsy-ab-config Python SDK

The Python SDK keeps a process-local configuration cache and resolves dynamic
configuration through the Tipsy AB-config service. It supports gRPC and HTTP,
uses Bearer authentication, and never connects directly to platform storage.

The package is asynchronous and requires Python 3.10 or newer.

## Install

Releases are published to [PyPI](https://pypi.org/project/tipsy-ab-config/)
as `tipsy-ab-config`. Pin an exact released version; installation needs no
GitHub access or token.

```text
tipsy-ab-config==X.Y.Z
```

Optional extras:

- `http`: installs `httpx`, required when `Config.transport="http"`.
- `fastapi`: installs Starlette for the ASGI middleware.

For example:

```text
tipsy-ab-config[http,fastapi]==X.Y.Z
```

The current package version is declared in `pyproject.toml` and
`tipsy_ab_config.__version__`; release changes are recorded in the SDK
`CHANGELOG.md`. Internal artifact mirrors can proxy or cache PyPI directly.

### Deprecated Git-URL install

Earlier instructions installed from a
`git+https://github.com/Lightspeed-Intelligence/tipsy-ab-config-sdk.git@python-sdk/vX.Y.Z#subdirectory=sdk/python`
URL, and pre-0.3.0 tags from the former `tipsy-ab-config` monorepo. Both
require read access to the GitHub repository. Migrate to the PyPI requirement
above; the Git URLs are not an installation method for current releases.

## Quick start

```python
import asyncio
import os

from tipsy_ab_config import Config, init


async def main() -> None:
    async with await init(Config(
        namespaces=["my-project"],
        config_service_addr="grpcs://config.example.com:443",
        abtest_service_addr="grpcs://abtest.example.com:443",
        token=os.environ["TIPSY_TOKEN"],
        default_namespace="my-project",
    )) as client:
        # Synchronous cache read; no experiment RPC.
        static_value = client.get_config_static(
            "my-project", "feature.enabled", "false"
        )

        # Create one context per logical request and reuse it. Construction
        # performs no RPC; the first dynamic lookup fetches the namespace result.
        ctx = client.new_abtest_context(
            "user-123",
            {"country": "US"},
            trace_id="upstream-request-id",
        )
        value = await client.get_config(
            ctx, "my-project", "feature.enabled", "false"
        )
        all_values = await client.get_all_configs(ctx, "my-project")

        print(static_value, value, all_values)


asyncio.run(main())
```

`new_abtest_context` is synchronous and side-effect free. Within one context,
the SDK memoizes at most one `GetExperimentResult` call per namespace. Call
`ctx.prefetch_config_version_flat_kv_for_namespace(ns)` when selected entry
points should start that request early; it is non-blocking and idempotent.

Call `await client.aclose()` when not using `async with`.

## Configuration

`init` accepts one `Config` object. Important fields are:

| Field | Default | Meaning |
|---|---:|---|
| `namespaces` | required | Namespaces loaded into the local cache. |
| `config_service_addr` | required | gRPC target or HTTP base URL. |
| `abtest_service_addr` | empty | Abtest endpoint; empty disables experiment RPCs and uses full-release values. |
| `token` / `token_provider` | required | Static Bearer token or async provider. The provider takes precedence. See the implementation note below before relying on rotation. |
| `transport` | env or `grpc` | `grpc` or `http`; an empty value reads `TIPSY_SDK_TRANSPORT`. |
| `pull_interval` | 10s | Fallback polling interval. It is the only update path in HTTP mode. |
| `pull_timeout` / `pull_retries` | 5s / 3 | Startup and periodic pull controls. |
| `abtest_timeout` | 1.5s | Per-compute timeout; failure falls back to the full release. |
| `startup_fail_open` | `False` | Continue with an empty cache when startup PullAll fails. |
| `default_namespace` | env | Empty reads `PROJECT_DEFAULT_NAMESPACE`. |
| `tls_root_certificates` | unset | PEM trust roots for a private CA on `grpcs://`. |
| `channel_options` / `channel_factory` | unset | gRPC customization and test injection. |
| `http_client` | unset | Caller-owned `httpx.AsyncClient` for HTTP mode. |

A static token and an async `token_provider` are both accepted. Do not embed
tokens in source or documentation; obtain their value and lifetime from the
deployment owner.

> **Pending human verification — dynamic token rotation.** The intended
> cross-language contract is that a provider can supply rotated tokens during
> the client lifetime. The current Python implementation calls
> `token_provider` while initializing `_TokenCache`, while RPC interceptors and
> HTTP requests subsequently read the cached value; `Client` exposes no public
> refresh operation. Until this is adjudicated or corrected, treat the Python
> provider as initialization-time token acquisition and recreate the client
> before that token expires. Evidence: `tipsy_ab_config/client.py`,
> `_TokenCache.refresh`, `_init_grpc`, `_init_http`, and the auth interceptors.

## Transports and addresses

gRPC is the default transport. It performs startup `PullAll`, maintains a
server-streaming `Subscribe`, and retains periodic PullAll as a safety net.
HTTP posts protojson to `/api/v1/config/pull_all` and
`/api/v1/abtest/experiment_result`; it does not open Subscribe, so update
latency is bounded by `pull_interval`.

In gRPC mode:

| Address | Behavior |
|---|---|
| `host:port`, `grpc://host:port` | Plaintext h2c. |
| `grpcs://host:port` | TLS using normal certificate verification. |
| `dns:///service.namespace.svc.cluster.local:50051` | Native DNS resolver and automatic `round_robin`; intended for a Headless Service returning pod IPs. |
| `unix:`, `passthrough:///`, `xds:///` | Passed to gRPC as native targets. |
| `http://` or `https://` | Rejected; select HTTP transport instead. |

`grpcs://` also supports `authority` and private trust roots for controlled
development environments. Certificate-verification bypasses are not production
settings.

## Resolution semantics

- `get_config_static(ns, key, default)` is a local full-release cache read.
- `get_config(ctx, ns, key, default)` resolves experiment/gray hit, then full
  release, then the caller default.
- `get_all_configs(ctx, ns)` applies the same rules to one immutable namespace
  snapshot and returns a new mutable `dict`; keys with no resolved value are
  omitted and an empty string remains a valid value.
- `get_config_default` and `get_all_configs_default` use the configured project
  default namespace.
- An empty user id, `None`, or `"0"` represents no user identity and bypasses
  experiment lookup, returning full-release values only.
- A context reuses one experiment result per namespace across all lookups.

When the server explicitly reports `has_dynamic_resolution=false`, a single
key—or all keys in a namespace for `get_all_configs`—can use the pure-full fast
path without waiting for an experiment RPC. If the field is absent, the SDK
safely follows the dynamic path. Servers must use `api/gen/go` v0.3.0 or newer
to emit the field; older servers remain functionally correct but do not provide
the optimization.

`trace_id` is an opaque correlation identifier. An omitted or empty value is
replaced with a UUID v4. Reuse an upstream request or trace id when available;
the SDK forwards it to the service.

`get_experiment_result(...)` exposes the raw service response for experiment
and group inspection, including historical custom parameters. Values in `config_flat_kv`,
`groups[].params_versions`, and `gray_hits[].key_versions` are global
`config_version` primary-key ids, not per-key `version_no` values.

### custom_params deprecation

`EXPERIMENT_TYPE_CUSTOM_PARAMS` is deprecated and retained for historical
experiments. The enum values, response fields, and public methods remain
available. This is a documentation notice, with no runtime warning. Omitting
`experiment_type` still sends `UNSPECIFIED` (0). After server-side retirement,
type 0 is equivalent to CONFIG_VERSION, explicit type 2 requests raise
the gRPC `FailedPrecondition` / HTTP 400 transport error, and `ALL` returns config
only. `custom_flat_kv` is retained but not populated. Older servers retain
historical custom behavior; the SDK does not rewrite defaults.
`get_config` continues to use `CONFIG_VERSION`. Until all server instances are
upgraded, raw config queries must select it explicitly; explicit selection is
also recommended for new integrations:

```python
from tipsy_ab_config import UserInfo
from tipsy_ab_config._proto.tipsy.abtest.v1 import abtest_pb2

result = await client.get_experiment_result(
    "my-project",
    user_info=UserInfo(experiment_hash_id="user-123"),
    experiment_type=abtest_pb2.ExperimentType.EXPERIMENT_TYPE_CONFIG_VERSION,
)
```

## FastAPI and ASGI

```python
from fastapi import FastAPI
from tipsy_ab_config.fastapi_middleware import AbtestMiddleware

app = FastAPI()


async def user_provider(request):
    return request.headers.get("X-User-Id", ""), {"country": "US"}


app.add_middleware(
    AbtestMiddleware,
    sdk=client,
    user_provider=user_provider,
    prefetch_paths=["/feed", "/recommend"],
)
```

The middleware stores an `AbtestContext` in a request-scoped `ContextVar`.
Prefetching is opt-in and exact-path matched. Trace selection is
`X-Trace-Id`, then `X-Request-Id`, then a generated UUID.

The middleware also installs a request-scoped `AbtestContextCache`. Read sites
that need their own user attributes ask for a context by uid and attributes;
attributes that encode identically on the wire share one context (and one
experiment RPC per namespace), different attributes get separate contexts:

```python
ctx = client.abtest_context_for(uid, {"country": "US"})
value = await client.get_config(ctx, "my-ns", "my-key", "")
```

Outside the middleware, install the cache per request or task with
`with abtest_context_cache(trace_id=...):`. Without a cache,
`abtest_context_for` creates a fresh context on every call.

A read site that only knows the uid, not the attributes of the other read
sites, can ask for the request's context by uid alone:

```python
ctx = client.abtest_context_for_uid(uid)
```

It returns the context that was created first for this uid in the request's
cache, whatever attributes that one carries; if there is none yet, it creates
the one for `(uid, no attributes)`. Without a cache it creates a fresh context
without attributes on every call. Because the returned context may carry
another read site's attributes, use it only for experiments that do not admit
users by attributes, i.e. that assign groups by uid percentage or whitelist
alone.

To install only the cache, without a user provider, a stored `AbtestContext`
or prefetching, use `AbtestContextCacheMiddleware`:

```python
from tipsy_ab_config.fastapi_middleware import AbtestContextCacheMiddleware

app.add_middleware(
    AbtestContextCacheMiddleware,
    trace_id_func=lambda request: request.headers.get("X-Trace-Id"),
)
```

`trace_id_func(request)` may be sync or async; passing one requires Starlette
(the `fastapi` extra). When it is omitted, returns `None` or `""`, or raises
(logged at WARNING), the SDK generates a UUID; the request is served either
way. A cache already installed on the current context is reused; when the
request ends the middleware removes only a cache it installed itself. Handlers
get their contexts with `abtest_context_for` / `abtest_context_for_uid`.

The middleware acts on HTTP requests only. In a WebSocket handler, install the
cache yourself per message or per task with
`with abtest_context_cache(trace_id=...):`.

## Compatibility and limitations

- Python 3.10–3.13.
- `grpcio>=1.66.2,<2`.
- `protobuf>=5.29.1,<7`.
- Distribution is through PyPI (`tipsy-ab-config`). Releases published before
  the PyPI move are backfilled from their GitHub Release assets.
- The package ships `py.typed` but no separate `.pyi` stubs.

## Troubleshooting

- Installation cannot find a version: confirm that the version is listed on
  [PyPI](https://pypi.org/project/tipsy-ab-config/#history) and that the
  consumer's package index (or mirror) can reach it.
- A Git-URL requirement fails with an authentication error: the GitHub
  repository is private. Replace it with `tipsy-ab-config==X.Y.Z`.
- `No module named 'tipsy'`: remove the stale installation and reinstall a
  current release from PyPI.
- Protobuf runtime mismatch: remove an incompatible application pin and resolve
  `protobuf>=5.29.1,<7`.
- Generated gRPC code requires a newer runtime: resolve
  `grpcio>=1.66.2,<2` and rebuild the lockfile.
- A minor `0.x` upgrade breaks a caller: review [CHANGELOG.md](./CHANGELOG.md).
  The SDK follows SemVer; pin an exact tag and validate upgrades.

For SDK development and publishing, see [RELEASING.md](./RELEASING.md).
The repository is licensed under [MIT](../../LICENSE).
