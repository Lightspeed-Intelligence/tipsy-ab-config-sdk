"""Tipsy AB-config Python SDK.

This package mirrors the Go SDK 1:1:

- :class:`Client` (returned by :func:`init`) maintains a per-process
  :class:`~tipsy_ab_config.cache.ConfigCache` populated by a startup
  ``PullAll``, a long-lived server-streaming ``Subscribe``, and a 10-second
  fallback ``PullAll`` safety net.
- :func:`Client.get_config_static` is a pure cache read — no abtest call.
- :func:`Client.get_config` resolves the namespace (explicit > project
  default > :class:`NamespaceRequired`), awaits the per-request
  :class:`~tipsy_ab_config.abtest_context.AbtestContext`, and resolves the
  value (abtest hit > full release fallback).
- :func:`Client.new_abtest_context` purely creates the per-request context and
  issues no RPC; each namespace is fetched lazily and memoised at-most-once on
  first dynamic ``get_config`` (or warmed up front via
  ``AbtestContext.prefetch_config_version_flat_kv_for_namespace``).
- :func:`abtest_context_cache` installs a request-scoped
  :class:`~tipsy_ab_config.abtest_context.AbtestContextCache`;
  :func:`Client.abtest_context_for` then returns one AbtestContext per
  uid + wire-equal attrs within it, so read sites share the per-ns memo.
  :func:`Client.abtest_context_for_uid` returns the one created first for a
  uid, whatever its attrs.
- :func:`Client.get_experiment_result` exposes the full wire request
  (namespace / user_info / layer_ids / type / display). New integrations should
  explicitly select ``EXPERIMENT_TYPE_CONFIG_VERSION``; ``custom_params`` is
  deprecated. Omitting the type keeps the ``UNSPECIFIED`` wire value: servers
  with custom retired treat 0 as CONFIG_VERSION, reject 2, and return config only for
  ALL. Older servers retain historical custom behavior.
- :class:`tipsy_ab_config.fastapi_middleware.AbtestMiddleware` wires the
  AbtestContext into ``contextvars`` for FastAPI / Starlette apps;
  :class:`tipsy_ab_config.fastapi_middleware.AbtestContextCacheMiddleware`
  installs only the request-scoped cache.

All gRPC traffic is JWT-authenticated via a Bearer token (or async token
provider).  The SDK never talks to the database; everything goes through
ConfigService.PullAll/Subscribe + AbtestService.GetExperimentResult.
"""

from .exceptions import (
    AbtestContextMissing,
    NamespaceNotSubscribed,
    NamespaceRequired,
    StartupPullFailed,
    SDKClosed,
)
from .abtest_context import (
    AbtestContext,
    AbtestContextCache,
    UserInfo,
    abtest_context_cache,
    abtest_ctx_var,
)
from .client import Client, init, Config

__version__ = "0.18.0"

__all__ = [
    "AbtestContext",
    "AbtestContextCache",
    "AbtestContextMissing",
    "Client",
    "Config",
    "NamespaceNotSubscribed",
    "NamespaceRequired",
    "SDKClosed",
    "StartupPullFailed",
    "UserInfo",
    "__version__",
    "abtest_context_cache",
    "abtest_ctx_var",
    "init",
]
