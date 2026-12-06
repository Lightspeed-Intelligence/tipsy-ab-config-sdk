"""Tipsy AB-config Python SDK client.

Mirrors ``sdk/go/tipsyabconfig/sdk.go`` with asyncio semantics:

- :func:`init` is an async factory that constructs the gRPC channels,
  performs the startup PullAll-per-ns sweep, and starts background tasks
  for ``Subscribe`` + fallback ``PullAll``. It also resolves the project
  default namespace once (Config override or the
  ``PROJECT_DEFAULT_NAMESPACE`` env var; decision A-3).
- ``Client.get_config_static`` is synchronous (pure cache read).
- ``Client.get_config`` is async; it resolves the namespace (explicit >
  default > NamespaceRequired) and awaits the per-ns memoised
  ``GetExperimentResult`` result.
- ``Client.new_abtest_context`` is synchronous and a PURE create: per design
  it issues NO ``GetExperimentResult`` RPC at construction. Every namespace is
  fetched lazily and memoised at-most-once on first dynamic ``get_config``, or
  warmed up front via
  ``AbtestContext.prefetch_config_version_flat_kv_for_namespace``.
- ``Client.abtest_context_for`` returns the ctx for a uid + attrs from the
  request-scoped ``AbtestContextCache`` (``abtest_context_cache``), so read
  sites with wire-equal attrs share one ctx; with no cache installed it is
  ``new_abtest_context``.
- ``Client.abtest_context_for_uid`` returns the ctx created first for a uid in
  that cache, whatever attrs it was created with (for experiments that bucket
  by uid only).
- ``Client.get_experiment_result`` is the thin client that exposes every
  wire parameter (namespace / user_info / layer_ids / type / display).
  New integrations explicitly select ``EXPERIMENT_TYPE_CONFIG_VERSION``;
  ``custom_params`` is deprecated. Servers with custom retired treat type 0 as
  CONFIG_VERSION, reject type 2, and return config only for ALL; defaults are not rewritten.
- ``Client.close`` cancels background tasks and closes the gRPC channels.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import struct
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)
from urllib.parse import parse_qs, urlparse

import grpc
import grpc.aio

from .abtest_context import (
    AbtestContext,
    AbtestContextCache,
    UserInfo,
    _ATTR_SOURCE_EXPERIMENT,
    _ATTR_SOURCE_GRAY_WHITELIST,
    _ComputeResult,
    _EMPTY_RESULT,
    _KeyAttribution,
    _UNATTRIBUTED,
    _abctx_cache_var,
    _ensure_ctx,
    _is_no_user_experiment_hash_id,
    abtest_ctx_var,
)
from .cache import ConfigCache, KeyState, NamespaceSnapshot
from .exceptions import (
    NamespaceNotSubscribed,
    NamespaceRequired,
    SDKClosed,
    StartupPullFailed,
)
from .metrics import Metrics

# defaultNamespaceEnvVar is the environment variable the SDK reads ONCE at init
# to discover the project default namespace (decision A-3 / design 04 §B.1).
# The SDK never hard-codes a default; if this env is empty/unset the default
# namespace stays "" and ns-optional entry points raise NamespaceRequired.
DEFAULT_NAMESPACE_ENV_VAR = "PROJECT_DEFAULT_NAMESPACE"

# TRANSPORT_ENV_VAR selects the SDK transport when ``Config.transport`` is empty
# (design §2). Values are case-insensitive and whitespace-trimmed; unset/empty
# falls back to gRPC.
TRANSPORT_ENV_VAR = "TIPSY_SDK_TRANSPORT"
TRANSPORT_GRPC = "grpc"
TRANSPORT_HTTP = "http"

# Generated proto bindings.
from ._proto.tipsy.config.v1 import config_pb2 as config_pb2
from ._proto.tipsy.config.v1 import config_pb2_grpc as config_pb2_grpc
from ._proto.tipsy.abtest.v1 import abtest_pb2 as abtest_pb2
from ._proto.tipsy.abtest.v1 import abtest_pb2_grpc as abtest_pb2_grpc

logger = logging.getLogger("tipsy_ab_config")


# ``reason`` enum on the get_config hit log (design §4, SLS contract). The
# enum is complete with exactly these 5 values: the first four come with a
# resolved value (``get_config hit (abtest)`` / ``(full)``); ``default`` is
# the ``get_config hit (default)`` line emitted when nothing resolved and the
# caller's default was returned (it carries ``default_cause`` and no
# ``version``).
_REASON_FULL_RELEASE = "full_release"
_REASON_EXPERIMENT = "experiment"
_REASON_GRAY_WHITELIST = "gray_whitelist"
_REASON_ABTEST_UNATTRIBUTED = "abtest_unattributed"
_REASON_DEFAULT = "default"

# ``default_cause`` enum on the reason=default line. :func:`_default_cause`
# tests these in this order and returns the first match; downstream
# real-enrollment counts only ``no_full_release`` (abtest was evaluated, the
# user's groups do not configure the key, and the key has no full release):
#
# - unknown_key: no snapshot for the ns yet, or the key is not in it;
# - fast_path: ``has_dynamic_resolution`` explicitly False, abtest skipped;
# - no_user: ``experiment_hash_id`` is ``""`` or ``"0"``;
# - abtest_unavailable: the abtest result IS the ``_EMPTY_RESULT`` sentinel;
# - ab_version_missing: merged ab version not in the local cache, no full
#   release;
# - no_full_release: key not in the merged result (or version 0), no full
#   release;
# - full_release_value_missing: full-release id set but its value is absent.
_DEFAULT_CAUSE_UNKNOWN_KEY = "unknown_key"
_DEFAULT_CAUSE_FAST_PATH = "fast_path"
_DEFAULT_CAUSE_NO_USER = "no_user"
_DEFAULT_CAUSE_ABTEST_UNAVAILABLE = "abtest_unavailable"
_DEFAULT_CAUSE_AB_VERSION_MISSING = "ab_version_missing"
_DEFAULT_CAUSE_NO_FULL_RELEASE = "no_full_release"
_DEFAULT_CAUSE_FULL_RELEASE_VALUE_MISSING = "full_release_value_missing"

# ``source`` values on _KeyResolution: which resolution branch produced the
# value ("" when absent).
_SOURCE_ABTEST = "abtest"
_SOURCE_FULL = "full"


class _KeyResolution(NamedTuple):
    """Pure-data result of :meth:`Client._resolve_key_from_snapshot` (design §6).

    ``source`` is ``"abtest"`` / ``"full"`` / ``""`` (absent); ``version`` is
    the winning versionId (``None`` when absent); ``attribution`` is the merged
    per-key attribution for the abtest branch (``None`` on the full branch, on
    a miss, or for mock-seeded results that carry no attribution).
    """

    value: Optional[str]
    present: bool
    source: str
    version: Optional[int]
    attribution: Optional[_KeyAttribution]


def _merge_per_group_result(
    resp: "abtest_pb2.GetExperimentResultResponse",
    ns: str,
    trace_id: str,
) -> _ComputeResult:
    """Merge a per-group (EACH_EXPERIMENT_GROUP) response into a _ComputeResult.

    Line-by-line replica of the platform's flat_kv assembly (platform repo
    ``internal/abtest/compute/engine.go:329-385``) so the merged key→versionId
    map is equivalent to what the server used to fold server-side under
    FLAT_KV — while keeping the attribution the fold used to erase (design §3).

    冲突契约（用户决策 2025-08-26，逐字）：
    正常情况下不会发生同类型 key 冲突，同类型 key 冲突是异常情况，此时平台 +
    SDK 只需保障至少返回可选值中的一个就算符合承诺。

    Winner rules (design §3):

    1. ``gray_hits`` first, in wire order (server emits them sorted by
       release_id ascending); within gray, first-writer-wins (replicates
       ``topology.go:433-435``). Defensive only: the platform folds multi-gray
       conflicts BEFORE assembly, so one key never appears in two gray_hits on
       the wire (design §3, r3-F2).
    2. ``groups`` next, in wire order, taking only
       ``experiment_type == CONFIG_VERSION`` groups (fail-closed filter — a
       deliberate exception to F3's "never drop a value" direction: a group of
       another type never belongs in the config_version merge; the platform
       pins ``experiment_type`` population with its own tests). A key already
       owned by a gray hit is SKIPPED — gray wins unconditionally
       (``engine.go:355-356``; the ONE strictly guaranteed cross-source rule).
       Between experiment groups the LAST writer wins (``engine.go:380``,
       same-source conflict — covered by the relaxed contract above, aligned
       with the platform but not guaranteed).

    Core invariant (F3): a ``key_versions`` write NEVER depends on the
    attribution fields being valid — an empty-id group / a zero release_id
    still writes the value and records the key as unattributed. Attribution
    loss only degrades the hit-log ``reason``, never the winning versionId.

    Implementation constraint (design §3, "no flapping"): iterate the wire
    ``repeated`` fields (``gray_hits`` / ``groups``) in the order received —
    NEVER re-bucket them through an intermediate dict/map and iterate that
    (map iteration order must not influence the winner). Cross-repo note
    (design R3): the platform has no test pinning ``assembleGroups`` output
    order; after the same-source relaxation the SDK does not DEPEND on the
    groups order for any guarantee — sequential iteration is kept because it
    is the simplest implementation and makes re-merging the same response
    deterministic as a byproduct.

    This merge reads ONLY ``groups`` / ``gray_hits``; it never reads (nor
    depends on) ``config_flat_kv``, which the per-group server branch does not
    populate.
    """
    key_versions: Dict[str, int] = {}
    attribution: Dict[str, _KeyAttribution] = {}
    gray_owned: set = set()

    # Step 1: gray hits (wire order == release_id ascending).
    for hit in resp.gray_hits:
        release_id = int(hit.release_id)
        for k, v in hit.key_versions.items():
            key = str(k)
            if key in gray_owned:
                # Same-source (gray vs gray) conflict: first-writer-wins.
                # Structurally unreachable on today's wire (see docstring);
                # observable at DEBUG per design §3 step 3.
                logger.debug(
                    "tipsy_ab_config: per-group merge conflict (gray vs gray); "
                    "first writer wins",
                    extra={
                        "ns": ns,
                        "key": key,
                        "kept_version": key_versions[key],
                        "dropped_version": int(v),
                        "kept_release_id": attribution[key].release_id,
                        "dropped_release_id": release_id,
                        "trace_id": trace_id,
                    },
                )
                continue
            gray_owned.add(key)
            key_versions[key] = int(v)
            if release_id != 0:
                attribution[key] = _KeyAttribution(
                    source=_ATTR_SOURCE_GRAY_WHITELIST, release_id=release_id
                )
            else:
                # F3: zero release_id still writes the value; only the
                # attribution degrades to unattributed.
                attribution[key] = _UNATTRIBUTED

    # Step 2: experiment groups (wire order; CONFIG_VERSION only).
    for group in resp.groups:
        if (
            group.experiment_type
            != abtest_pb2.ExperimentType.EXPERIMENT_TYPE_CONFIG_VERSION
        ):
            continue
        experiment_id = str(group.experiment_id)
        group_id = str(group.group_id)
        for k, v in group.params_versions.items():
            key = str(k)
            if key in gray_owned:
                # Cross-source conflict: gray wins unconditionally
                # (engine.go:355-356 — strictly guaranteed).
                continue
            if key in key_versions:
                # Same-source (experiment vs experiment) conflict: last
                # writer wins (engine.go:380). Observable at DEBUG per design
                # §3 step 3 — deliberately NOT a WARN: the platform treats
                # this as deterministic fail-open behaviour, not an anomaly.
                prev_attr = attribution.get(key)
                logger.debug(
                    "tipsy_ab_config: per-group merge conflict (experiment vs "
                    "experiment); last writer wins",
                    extra={
                        "ns": ns,
                        "key": key,
                        "prev_version": key_versions[key],
                        "new_version": int(v),
                        "prev_experiment_id": (
                            prev_attr.experiment_id if prev_attr else ""
                        ),
                        "new_experiment_id": experiment_id,
                        "trace_id": trace_id,
                    },
                )
            key_versions[key] = int(v)
            if experiment_id and group_id:
                attribution[key] = _KeyAttribution(
                    source=_ATTR_SOURCE_EXPERIMENT,
                    experiment_id=experiment_id,
                    group_id=group_id,
                )
            else:
                # F3: an empty-id group is NOT skipped — skipping would drop
                # the versionId (a value-resolution change). Write the value,
                # record the key as unattributed.
                attribution[key] = _UNATTRIBUTED

    return _ComputeResult(key_versions=key_versions, attribution=attribution)


@dataclass
class Config:
    """Startup parameters for :func:`init`."""

    namespaces: Sequence[str] = field(default_factory=list)
    # In gRPC mode (``transport`` == "grpc"/default) ``config_service_addr`` /
    # ``abtest_service_addr`` follow the 方案 Y scheme grammar (mirrors the Go
    # SDK):
    #   - bare "host:port" (e.g. "ab-config-grpc:50051") → plaintext h2c
    #     (backward compatible);
    #   - native grpc target ("dns:///host", "unix:path", "passthrough:///...",
    #     "xds:///...") → passed through verbatim, plaintext;
    #   - "grpc://host:port" → plaintext h2c (query parameters rejected);
    #   - "grpcs://host:port[?authority=<domain>&insecure=true]" → TLS;
    #     ``authority`` overrides :authority + SNI/cert-name target. grpcio
    #     has no native InsecureSkipVerify; ``insecure=true`` only triggers a
    #     warning unless ``tls_root_certificates`` is supplied to trust a private
    #     CA. Never use it in production; missing port is a parameter error;
    #   - "http://"/"https://" → parameter error in gRPC mode (use the HTTP
    #     transport for base URLs).
    # In HTTP mode (``transport`` == "http") these are http(s):// base URLs.
    config_service_addr: str = ""
    abtest_service_addr: str = ""
    pull_interval: float = 10.0  # seconds
    pull_timeout: float = 5.0
    pull_retries: int = 3
    abtest_timeout: float = 1.5
    startup_fail_open: bool = False
    token: str = ""
    token_provider: Optional[Callable[[], Awaitable[str]]] = None
    # ``secret_key`` enables the secretKey auth mode (issue #16): the value is
    # sent as ``Authorization: SecretKey <secret>`` on every RPC (gRPC and HTTP
    # alike) and the platform compares it against ``TIPSY_SERVICE_SECRET``
    # (constant-time, full access on match). Credential priority per request:
    # SecretKey > token_provider > token. The SDK never reads this from an
    # environment variable — hosts pass it explicitly (user decision).
    secret_key: Optional[str] = None
    max_recv_message_size: int = 512 * 1024 * 1024
    max_send_message_size: int = 512 * 1024 * 1024
    # ``default_namespace``, when non-empty, overrides the value read from the
    # ``PROJECT_DEFAULT_NAMESPACE`` environment variable at init. The normal
    # production path leaves this empty and relies on the env var (decision
    # A-3); the override exists mainly for tests and hosts that prefer to
    # inject the default namespace programmatically. An empty
    # ``default_namespace`` AND an empty env var leaves the SDK with no default
    # namespace, in which case ns-optional entry points raise NamespaceRequired.
    default_namespace: str = ""
    # When ``channel_options`` is non-empty it is appended to the SDK's own
    # grpc.aio options (later entries override earlier).
    channel_options: Optional[List[Tuple[str, Any]]] = None
    # ``channel_factory`` is the seam tests use to inject in-memory
    # grpc.aio channels. When set, it is called for each address and the
    # returned channel is used as-is (no other dial-time options).
    channel_factory: Optional[Callable[[str], "grpc.aio.Channel"]] = None
    # ``tls_root_certificates`` is the PEM-encoded trust anchor (bytes) used as
    # ``root_certificates`` for the ``grpcs://`` TLS path. Use it when the server
    # certificate chains to a CA that is NOT in the system trust store —
    # e.g. a Cloudflare Origin CA, a private/self-signed CA. Only takes effect
    # on ``grpcs://`` targets; ignored on the plaintext path. Unlike
    # ``channel_factory`` (which bypasses the SDK entirely and therefore does NOT
    # attach the bearer auth interceptors), this knob keeps the SDK's own
    # secure-channel build, so the token is still auto-attached on every RPC.
    # This is the recommended Python path for Dev direct-IP + Origin Cert: pair
    # it with ``grpcs://...?authority=<gRPC domain>`` so SNI / cert-name match.
    tls_root_certificates: Optional[bytes] = None
    # ``transport`` selects the wire protocol (design §2): "grpc" (default) or
    # "http" (case-insensitive, whitespace-trimmed). Empty means "consult the
    # ``TIPSY_SDK_TRANSPORT`` env var, else default to grpc". In HTTP mode the
    # SDK polls PullAll over HTTP instead of opening a Subscribe stream, so
    # ``channel_factory`` / ``channel_options`` are ignored and configuration
    # change-detection latency is bounded by ``pull_interval`` (default 10s).
    transport: str = ""
    # ``http_client`` is the HTTP-mode test/customisation seam (mirrors
    # ``channel_factory`` for gRPC). When set in HTTP mode it is used as-is and
    # its lifecycle is owned by the caller (``aclose`` does NOT close it). When
    # unset the SDK builds and owns a default ``httpx.AsyncClient``. The type is
    # a string annotation so importing the SDK never requires httpx — it is only
    # imported when HTTP mode is actually selected.
    http_client: Optional["httpx.AsyncClient"] = None


class _TokenCache:
    """Holds the current bearer token + an optional async refresh provider.

    Used by the auth interceptors / HTTP transport to inject the
    ``Authorization`` header on every outgoing RPC (both unary and
    server-streaming).  For static-token deployments the cached value
    never changes; for dynamic tokens the host periodically calls
    :meth:`refresh` to update the cache (the interceptor never blocks).

    When a ``secret_key`` is configured it wins over both token forms:
    :meth:`authorization` — the single per-request credential resolution
    point (issue #16) — returns ``SecretKey <secret>`` instead of
    ``Bearer <token>`` (priority: SecretKey > token_provider > token).
    """

    def __init__(
        self,
        static_token: str,
        token_provider: Optional[Callable[[], Awaitable[str]]],
        secret_key: Optional[str] = None,
    ) -> None:
        self._static = static_token
        self._provider = token_provider
        self._cached: Optional[str] = static_token or None
        self._secret_key = secret_key or ""
        self._lock = asyncio.Lock()

    def current(self) -> str:
        return self._cached or self._static or ""

    def authorization(self) -> str:
        """Full ``Authorization`` header value, resolved per request.

        Priority (issue #16): SecretKey > token_provider > token — the
        provider/token ordering is already encoded in :meth:`current`
        (``_cached`` holds the provider-refreshed value). The scheme literal
        ``SecretKey`` is a wire contract with the platform verifier: the SDK
        always sends this exact spelling (the server matches it
        case-insensitively, RFC 7235).
        """
        if self._secret_key:
            return "SecretKey " + self._secret_key
        return "Bearer " + self.current()

    async def refresh(self) -> None:
        """Refresh the cached token from the async provider."""
        if self._provider is None:
            return
        token = await self._provider()
        async with self._lock:
            self._cached = token


class _GrpcConfigTransport:
    """gRPC implementation of the config transport interface.

    A zero-logic wrapper over the generated stub so the call sites
    (``_pull_once``) can be transport-agnostic. The timeout wrapping
    (``asyncio.wait_for``) stays at the call site for both transports, so this
    is byte-for-byte the same RPC the SDK issued before the abstraction.
    """

    def __init__(self, stub: "config_pb2_grpc.ConfigServiceStub") -> None:
        self._stub = stub

    async def pull_all(
        self, req: "config_pb2.PullAllRequest"
    ) -> "config_pb2.PullAllResponse":
        return await self._stub.PullAll(req)


class _GrpcAbtestTransport:
    """gRPC implementation of the abtest transport interface (see above)."""

    def __init__(self, stub: "abtest_pb2_grpc.AbtestServiceStub") -> None:
        self._stub = stub

    async def get_experiment_result(
        self, req: "abtest_pb2.GetExperimentResultRequest"
    ) -> "abtest_pb2.GetExperimentResultResponse":
        return await self._stub.GetExperimentResult(req)


def _parse_bool_lenient(raw: str) -> bool:
    """Lenient bool rule shared by the static and dynamic typed accessors.

    Mirrors Go's ``parseBoolLenient``: after stripping surrounding whitespace,
    ``"true"`` (case-insensitive) or ``"1"`` is ``True``; everything else —
    including ``"false"``, ``"0"``, the empty string and arbitrary garbage — is
    ``False``. It NEVER raises.

    Write-strict / read-lenient asymmetry (by design): the console writes bool
    via a true/false selector so stored bool values are always canonical
    ``"true"``/``"false"``, but the SDK parses leniently so a hand-written SQL
    ``"TRUE"``/``"1"`` is still honored. Bool parsing therefore never fails.
    """
    s = raw.strip()
    return s.casefold() == "true" or s == "1"


def _reset_backoff_if_stable(
    backoff: float, uptime_s: float, threshold_s: float
) -> float:
    """Decide the reconnect backoff after a Subscribe stream drops.

    Pure/deterministic so it can be unit-tested without a live stream. If the
    connection stayed up at least ``threshold_s`` seconds before dropping it is
    treated as healthy and the backoff resets to the initial ``1.0``; otherwise
    the current ``backoff`` is returned unchanged (the caller then keeps its
    exponential climb).

    Guard (mirrors the Go SDK): a ``threshold_s <= 0`` means "never treat any
    connection as stable", so the backoff is never reset in that mode.
    """
    if threshold_s > 0 and uptime_s >= threshold_s:
        return 1.0
    return backoff


def _has_dynamic_resolution_in_snapshot(
    snap: Optional[NamespaceSnapshot], key: str
) -> Tuple[bool, bool]:
    """Snapshot-scoped ``(value, present)`` for a key's dynamic-resolution flag.

    Mirrors ``ConfigCache.has_dynamic_resolution`` but reads the caller's
    already-captured ``snap`` instead of re-snapshotting, preserving the
    snapshot-consistency invariant (design §2). ``present`` is ``True`` only
    when the server explicitly set the ``optional bool`` field for this key; any
    miss (no snapshot, no such key, or an absent field) returns ``(False, False)``.
    """
    if snap is None:
        return (False, False)
    ks = snap.keys.get(key)
    if ks is None or ks.has_dynamic_resolution is None:
        return (False, False)
    return (ks.has_dynamic_resolution, True)


def _has_full_release(ks: KeyState) -> bool:
    """Whether ``ks`` has a full-release version on the dynamic path.

    A missing id (``None``) and id ``0`` both mean "no full release", matching
    the Go / Java ``FullReleaseVersion == 0`` sentinel. Used by both
    :meth:`Client._resolve_key_from_snapshot` and :func:`_default_cause` so the
    two agree on that boundary. (``ConfigCache.full_release_version`` /
    ``get_config_static`` keep their ``is None`` gate.)
    """
    return ks.full_release_version is not None and ks.full_release_version != 0


def _default_cause(
    snap: Optional[NamespaceSnapshot],
    key: str,
    abresult: Optional[_ComputeResult],
    experiment_hash_id: str,
) -> str:
    """Classify why :meth:`Client.get_config` is returning the caller's default.

    Precondition: :meth:`Client._resolve_key_from_snapshot` resolved nothing
    against ``snap`` — so a non-zero ab version in ``abresult`` is necessarily
    missing from the snapshot, and a full-release version (if any) has no value
    there. Pure: reads only its arguments. Rows are tested in the
    ``_DEFAULT_CAUSE_*`` order and the first match wins.

    The fast path is decided from ``has_dynamic_resolution`` itself (the same
    gate ``get_config`` used to skip abtest), never from ``abresult`` — it is
    ``None`` there. "abtest evaluated" means ``abresult`` is neither ``None``
    nor ``_EMPTY_RESULT``, compared with ``is``: ``==`` would make a
    successful-but-empty merge (the user only lands in empty-param groups) equal
    the sentinel and misreport it as ``abtest_unavailable``.
    """
    ks = snap.keys.get(key) if snap is not None else None
    if ks is None:
        return _DEFAULT_CAUSE_UNKNOWN_KEY
    hdr_value, hdr_present = _has_dynamic_resolution_in_snapshot(snap, key)
    if hdr_present and hdr_value is False:
        return _DEFAULT_CAUSE_FAST_PATH
    if _is_no_user_experiment_hash_id(experiment_hash_id):
        return _DEFAULT_CAUSE_NO_USER
    if abresult is None or abresult is _EMPTY_RESULT:
        return _DEFAULT_CAUSE_ABTEST_UNAVAILABLE
    no_full_release = not _has_full_release(ks)
    ab_version = abresult.key_versions.get(key)
    if ab_version is not None and ab_version != 0 and no_full_release:
        return _DEFAULT_CAUSE_AB_VERSION_MISSING
    if no_full_release:
        return _DEFAULT_CAUSE_NO_FULL_RELEASE
    return _DEFAULT_CAUSE_FULL_RELEASE_VALUE_MISSING


class Client:
    """Tipsy AB-config Python SDK handle.

    Construct via :func:`init`; tear down via :func:`aclose` (or use as an
    async context manager).
    """

    def __init__(
        self,
        cfg: Config,
        cache: ConfigCache,
        metrics: Metrics,
        config_transport: Any,
        abtest_transport: Optional[Any],
        auth_plugin: Optional[_TokenCache],
        config_channel: Optional["grpc.aio.Channel"] = None,
        abtest_channel: Optional["grpc.aio.Channel"] = None,
        owned_http_client: Optional[Any] = None,
        config_stub: Optional["config_pb2_grpc.ConfigServiceStub"] = None,
    ) -> None:
        self._cfg = cfg
        self._cache = cache
        self._metrics = metrics
        # Transport abstraction (design §4/§5): the call sites talk to these
        # uniform interfaces; gRPC mode wraps the stubs, HTTP mode wraps httpx.
        self._config_tr = config_transport
        self._abtest_tr = abtest_transport
        # gRPC channels are kept only so ``aclose`` can close them; they are
        # ``None`` in HTTP mode (no channel exists).
        self._config_channel = config_channel
        self._abtest_channel = abtest_channel
        # The raw ConfigService stub is retained ONLY for the gRPC-exclusive
        # Subscribe stream (``_subscribe_once``); it is ``None`` in HTTP mode,
        # where Subscribe is replaced by periodic PullAll polling.
        self._config_stub = config_stub
        # In HTTP mode, the httpx client the SDK built itself (and therefore
        # owns). An injected ``Config.http_client`` is NOT stored here so
        # ``aclose`` leaves its lifecycle to the caller.
        self._owned_http_client = owned_http_client
        self._auth = auth_plugin
        self._tasks: List[asyncio.Task] = []
        self._closed = False
        # Subscribe reconnect backoff: reset to the initial value only after a
        # connection that stayed up at least this long before dropping (mirrors
        # the Go SDK). A short-lived connection keeps the exponential climb.
        # Overridable by tests. A value <= 0 means "never treat as stable".
        self._stable_reset_threshold_s = 60.0
        self._namespaces: List[str] = sorted({ns for ns in cfg.namespaces if ns})
        self._namespace_set = set(self._namespaces)

        # Project default namespace (decision A-3 / design 04 §B.1): explicit
        # Config.default_namespace override wins; otherwise read the env var
        # ONCE here. Either may be empty, in which case the SDK has no default
        # namespace and ns-optional entry points raise NamespaceRequired.
        default_ns = cfg.default_namespace or os.getenv(DEFAULT_NAMESPACE_ENV_VAR, "")
        self._default_namespace = default_ns
        self._default_ns_subscribed = bool(default_ns) and default_ns in self._namespace_set
        if default_ns and not self._default_ns_subscribed:
            # Default ns is not subscribed: warn so misconfiguration is visible.
            # ns-optional get_config will still resolve to it and then surface
            # NamespaceNotSubscribed from resolve_namespace.
            logger.warning(
                "tipsy_ab_config: project default namespace is not in subscribed namespaces",
                extra={"default_namespace": default_ns, "namespaces": self._namespaces},
            )

    # ---- accessors ----

    @property
    def metrics(self) -> Metrics:
        return self._metrics

    @property
    def cache(self) -> ConfigCache:
        return self._cache

    @property
    def namespaces(self) -> List[str]:
        return list(self._namespaces)

    @property
    def default_namespace(self) -> str:
        """Project default namespace resolved once at init.

        ``Config.default_namespace`` override > ``PROJECT_DEFAULT_NAMESPACE``
        env var > ``""`` (decision A-3 — the SDK never hard-codes one).
        """
        return self._default_namespace

    def is_subscribed(self, namespace: str) -> bool:
        """Report whether ``namespace`` is one this client subscribed to."""
        return namespace in self._namespace_set

    def resolve_namespace(self, namespace: Optional[str]) -> str:
        """Apply the design 04 §B.1 namespace-resolution rules.

        explicit ns argument > ``default_namespace`` > raise
        :class:`NamespaceRequired`. The resolved ns is then validated against
        the subscription set; an unsubscribed ns raises
        :class:`NamespaceNotSubscribed` (the SDK only consumes subscribed
        namespaces).
        """
        ns = namespace or ""
        if not ns:
            ns = self._default_namespace
        if not ns:
            raise NamespaceRequired(
                "tipsy_ab_config: namespace required (no explicit ns and no "
                "project default namespace configured)"
            )
        if ns not in self._namespace_set:
            raise NamespaceNotSubscribed(
                f"tipsy_ab_config: namespace not subscribed: {ns!r}"
            )
        return ns

    # ---- get_config_static + get_config ----

    def get_config_static(
        self,
        namespace: str,
        key: str,
        default: Optional[str] = None,
    ) -> Optional[str]:
        """Return the active full-release value for ``(ns, key)``.

        Synchronous; no abtest call. Use for service-
        level / no-user-context paths.  Returns ``default`` on cache miss.
        """
        if self._closed:
            return default
        v = self._cache.full_release_version(namespace, key)
        if v is None:
            logger.debug(
                "get_config_static miss (no full release)",
                extra={"ns": namespace, "key": key},
            )
            return default
        value = self._cache.value_of(namespace, key, v)
        if value is None:
            logger.debug(
                "get_config_static miss (no value)",
                extra={"ns": namespace, "key": key, "version": v},
            )
            return default
        logger.info(
            "get_config_static hit",
            extra={
                "ns": namespace,
                "key": key,
                "version": v,
                "source": "full_static",
            },
        )
        return value

    async def get_config(
        self,
        ctx: Optional[AbtestContext],
        namespace: Optional[str],
        key: str,
        default: Optional[str] = None,
    ) -> Optional[str]:
        """Resolve dynamic ``(ns, key)`` honoring abtest hits (whitelist > experiment > full).

        ns resolution (design 04 §B.1, decision A-3): an empty/None ``namespace``
        falls back to the project default namespace (``Config.default_namespace``
        override or the ``PROJECT_DEFAULT_NAMESPACE`` env var read once at init).
        If neither is set, raises :class:`NamespaceRequired`. A
        resolved-but-unsubscribed ns raises :class:`NamespaceNotSubscribed`.

        The per-ns abtest result is memoised into ``ctx`` on first access so the
        whole request link issues AT MOST ONE GetExperimentResult RPC per ns
        (design 04 §B.3). When abtest is unavailable or the per-ns call failed,
        ``get_config`` falls back to the full-release version silently.

        M6 (design 04 §B.3): after obtaining the merged key→versionId map the
        SDK ALWAYS preserves the full-release fallback. A key absent from the
        map is the common "no experiment hit" case and resolves to the
        full-release version, NOT the default. The default is only returned
        when neither an abtest hit nor a full-release version exists; that
        return still emits one ``get_config hit (default)`` Info line
        (``reason=default`` + ``default_cause``).
        """
        if self._closed:
            raise SDKClosed("client closed")
        if ctx is None:
            # Fallback: maybe the FastAPI middleware stashed one.
            ctx = abtest_ctx_var.get()
        ctx = _ensure_ctx(ctx)
        resolved_ns = self.resolve_namespace(namespace)

        # Snapshot-consistency invariant (design §2): capture the immutable
        # snapshot ONCE and resolve against it via the shared per-key helper, so
        # a concurrent cache replacement can never make this lookup read two
        # different snapshots. A None snapshot (subscribed ns not yet pulled)
        # resolves every branch to "absent" ⇒ default, and — matching the prior
        # behaviour — still issues the at-most-once abtest RPC below.
        snap = self._cache.snapshot(resolved_ns)

        # has_dynamic_resolution fast path (design §3): when the server has
        # explicitly told us this key carries NO gray release / experiment
        # (the flag is present AND False), the abtest result cannot possibly
        # hit it — so skip the GetExperimentResult wait entirely and go straight
        # to the full-release/default return below. We gate on `present` so an
        # old server (field absent ⇒ present is False) keeps the existing
        # always-wait path and never wrongly skips abtest. A present-and-True
        # flag also keeps the existing path.
        hdr_value, hdr_present = _has_dynamic_resolution_in_snapshot(snap, key)
        if hdr_present and hdr_value is False:
            logger.debug(
                "get_config fast path (no dynamic resolution; skipping abtest)",
                extra={"ns": resolved_ns, "key": key, "uid": ctx.experiment_hash_id},
            )
            abresult: Optional[_ComputeResult] = None
        else:
            # Per-ns memoised abtest result (at-most-once RPC per request link).
            abresult = await ctx.wait_for_abtest(resolved_ns)

        res = self._resolve_key_from_snapshot(
            snap, key, abresult, resolved_ns, ctx.trace_id
        )
        if not res.present:
            self._log_get_config_default(snap, key, abresult, resolved_ns, ctx)
            return default
        # Hit Info log lives HERE on the single-key path only (design §6):
        # get_all_configs shares the resolver but never logs per-key hits.
        self._log_get_config_hit(res, resolved_ns, key, ctx)
        return res.value

    def _log_get_config_default(
        self,
        snap: Optional[NamespaceSnapshot],
        key: str,
        abresult: Optional[_ComputeResult],
        resolved_ns: str,
        ctx: AbtestContext,
    ) -> None:
        """Emit the ``get_config hit (default)`` Info log (SLS contract).

        Called ONLY from :meth:`get_config` when nothing resolved and the
        caller's default is returned. Same field layout as
        :meth:`_log_get_config_hit` minus ``version``, with ``reason=default``
        plus ``default_cause`` (:func:`_default_cause`). It never carries
        ``version`` / ``experiment_id`` / ``group_id`` / ``release_id``, nor the
        default value itself.
        """
        logger.info(
            "get_config hit (default)",
            extra={
                "ns": resolved_ns,
                "key": key,
                "uid": ctx.experiment_hash_id,
                "trace_id": ctx.trace_id,
                "reason": _REASON_DEFAULT,
                "default_cause": _default_cause(
                    snap, key, abresult, ctx.experiment_hash_id
                ),
            },
        )

    def _log_get_config_hit(
        self,
        res: _KeyResolution,
        resolved_ns: str,
        key: str,
        ctx: AbtestContext,
    ) -> None:
        """Emit the single-key ``get_config`` hit Info log (design §4/§6).

        Called ONLY from the :meth:`get_config` single-key path (both the
        fast path and the abtest path); :meth:`get_all_configs` never emits
        per-key hit logs (its aggregate Debug log is unchanged).

        SLS contract (design §4): msg text unchanged (``get_config hit
        (abtest)`` / ``(full)``); every line from this method carries the
        constant fields ``reason`` / ``uid`` / ``trace_id`` / ``ns`` / ``key`` /
        ``version``; ``experiment_id`` / ``group_id`` / ``release_id`` are
        conditional on ``reason`` with omit semantics (an absent field's key is
        not emitted). The default-value line (``reason=default``, no
        ``version``) is :meth:`_log_get_config_default`.
        """
        extra: Dict[str, Any] = {
            "ns": resolved_ns,
            "key": key,
            "version": res.version,
            "uid": ctx.experiment_hash_id,
            "trace_id": ctx.trace_id,
        }
        if res.source == _SOURCE_ABTEST:
            attr = res.attribution
            if attr is not None and attr.source == _ATTR_SOURCE_EXPERIMENT:
                extra["reason"] = _REASON_EXPERIMENT
                extra["experiment_id"] = attr.experiment_id
                extra["group_id"] = attr.group_id
            elif attr is not None and attr.source == _ATTR_SOURCE_GRAY_WHITELIST:
                extra["reason"] = _REASON_GRAY_WHITELIST
                extra["release_id"] = attr.release_id
            else:
                # Attribution missing (mock seed) or unattributed (empty-id
                # group / release_id == 0): value valid, origin unknown.
                extra["reason"] = _REASON_ABTEST_UNATTRIBUTED
            logger.info("get_config hit (abtest)", extra=extra)
        else:
            # Full branch: fast path, no-abtest-hit, and ab→full fallback all
            # resolve to the full-release version (design §4/§5).
            extra["reason"] = _REASON_FULL_RELEASE
            logger.info("get_config hit (full)", extra=extra)

    def _resolve_key_from_snapshot(
        self,
        snap: Optional[NamespaceSnapshot],
        key: str,
        abresult: Optional[_ComputeResult],
        resolved_ns: str,
        trace_id: str,
    ) -> _KeyResolution:
        """Resolve one key's value against a single captured snapshot.

        Shared by :meth:`get_config` (single key) and :meth:`get_all_configs`
        (whole ns). Reads ONLY ``snap`` — never the cache-level accessors
        (``value_of`` / ``full_release_version`` / ``has_dynamic_resolution``),
        each of which re-snapshots internally — so a whole get-all sweep sees
        one consistent snapshot (the snapshot-consistency invariant, design §2).

        PURE DATA (design §6): this method emits NO hit Info log — the
        single-key hit log lives at the :meth:`get_config` call site
        (:meth:`_log_get_config_hit`) so it never leaks into
        :meth:`get_all_configs`. The ab→full fallback WARN + metric (a
        degradation signal, not a hit log) stays here for both callers.

        Returns a :class:`_KeyResolution`. ``present`` is ``False`` when the
        key resolves to neither an abtest hit nor a full-release value (single
        key ⇒ default; get-all ⇒ omit). An empty-string value is a valid hit
        (``present`` ``True``, design §10.5).

        Resolution order mirrors the single-key path exactly: abtest hit
        (non-zero version present in the snapshot) > ab→full fallback (WARN +
        the same per-ns abtest-fallback metric when the ab version is missing
        from the snapshot) > full-release value > absent. ``abresult`` is
        ``None`` for the has_dynamic_resolution fast path (abtest skipped).
        """
        ks = snap.keys.get(key) if snap is not None else None

        # abtest hit path: key present in the locally merged key→versionId map
        # with a non-zero version.
        ab_version = abresult.key_versions.get(key) if abresult else None
        if ab_version is not None and ab_version != 0:
            value = ks.versions.get(ab_version) if ks is not None else None
            if value is not None:
                attr = abresult.attribution.get(key) if abresult else None
                return _KeyResolution(value, True, _SOURCE_ABTEST, ab_version, attr)
            # ab → full fallback (design §B.3 / M6).
            self._metrics.inc_abtest_fallback(resolved_ns)
            logger.warning(
                "tipsy_ab_config: ab version missing in local cache; falling back to full",
                extra={
                    "ns": resolved_ns,
                    "key": key,
                    "ab_version": ab_version,
                    "trace_id": trace_id,
                },
            )

        # Full-release fallback (M6): key not in the merged map, or ab→full.
        # A full-release id of 0 counts as absent (_has_full_release).
        if ks is not None and _has_full_release(ks):
            value = ks.versions.get(ks.full_release_version)
            if value is not None:
                return _KeyResolution(
                    value, True, _SOURCE_FULL, ks.full_release_version, None
                )
        return _KeyResolution(None, False, "", None, None)

    async def get_all_configs(
        self,
        ctx: Optional[AbtestContext],
        namespace: Optional[str],
    ) -> Dict[str, str]:
        """Resolve EVERY dynamic config under ``(ns, user)`` into a key→value map.

        The whole-namespace counterpart of :meth:`get_config`: it assembles the
        value for every key in the namespace's cached snapshot using the exact
        same resolution logic (abtest whitelist / experiment hit > full-release
        fallback), only without a specific ``key`` argument.

        ns resolution, closed-client and ctx handling mirror :meth:`get_config`
        exactly: an empty/None ``namespace`` falls back to the project default
        namespace (else :class:`NamespaceRequired`); a resolved-but-unsubscribed
        ns raises :class:`NamespaceNotSubscribed`; a ``None`` ``ctx`` first falls
        back to the ``abtest_ctx_var`` contextvar before raising
        :class:`AbtestContextMissing`.

        The per-ns abtest result is memoised into ``ctx`` and reused, so the
        whole request link still issues AT MOST ONE GetExperimentResult RPC per
        ns (shared with any :meth:`get_config` on the same ns). When every key
        in the snapshot is explicitly pure-full-release
        (``has_dynamic_resolution`` present and ``False``) the abtest wait is
        skipped entirely (zero RPC). A subscribed-but-not-yet-pulled ns (no
        snapshot) returns an empty ``dict`` with ZERO RPC.

        A key that resolves to neither an abtest hit nor a full-release value is
        OMITTED from the returned map (design D2: no value = not present; a
        genuinely empty-string value is still returned). The returned ``dict``
        is freshly allocated so the caller may mutate it freely.
        """
        if self._closed:
            raise SDKClosed("client closed")
        if ctx is None:
            # Fallback: maybe the FastAPI middleware stashed one (parity with
            # get_config, client.py get_config contextvar fallback).
            ctx = abtest_ctx_var.get()
        ctx = _ensure_ctx(ctx)
        resolved_ns = self.resolve_namespace(namespace)

        # Snapshot-consistency invariant (design §2): capture the immutable
        # snapshot ONCE; every per-key resolution below reads only this object.
        snap = self._cache.snapshot(resolved_ns)
        if snap is None:
            # Subscribed but not yet pulled: no data to assemble. Return an
            # empty map with zero RPC (an intentional single-key/get-all
            # difference, design §2 — get_config would still fire the RPC).
            return {}

        # Whole-ns fast path: if EVERY key is explicitly pure-full-release
        # (has_dynamic_resolution present and False) the abtest result cannot
        # hit any of them — skip the GetExperimentResult wait entirely. Any key
        # with the flag absent (old server) or True keeps the abtest path.
        skip_abtest = all(
            ks.has_dynamic_resolution is False for ks in snap.keys.values()
        )
        if skip_abtest:
            abresult: Optional[_ComputeResult] = None
        else:
            abresult = await ctx.wait_for_abtest(resolved_ns)

        out: Dict[str, str] = {}
        ab_hits = 0
        for key in snap.keys:
            # Shared pure resolver (design §6): no per-key hit Info log is
            # emitted here — get_all_configs keeps ONLY its aggregate Debug
            # log below.
            res = self._resolve_key_from_snapshot(
                snap, key, abresult, resolved_ns, ctx.trace_id
            )
            if res.present:
                out[key] = res.value
                if res.source == _SOURCE_ABTEST:
                    ab_hits += 1

        logger.debug(
            "tipsy_ab_config: get_all_configs",
            extra={
                "ns": resolved_ns,
                "total": len(snap.keys),
                "ab": ab_hits,
                "full": len(out) - ab_hits,
                "dropped": len(snap.keys) - len(out),
                "uid": ctx.experiment_hash_id,
                "trace_id": ctx.trace_id,
            },
        )
        return out

    async def get_all_configs_default(
        self,
        ctx: Optional[AbtestContext],
    ) -> Dict[str, str]:
        """ns-optional convenience form of :meth:`get_all_configs` (design D3).

        Resolves the namespace from the project default namespace. Exactly
        :meth:`get_all_configs` with ``namespace=None``, so it raises
        :class:`NamespaceRequired` when no default namespace is configured.
        """
        return await self.get_all_configs(ctx, None)

    async def get_config_default(
        self,
        ctx: Optional[AbtestContext],
        key: str,
        default: Optional[str] = None,
    ) -> Optional[str]:
        """ns-optional convenience form of :meth:`get_config` (design 04 §B.5).

        Resolves the namespace from the project default namespace. Exactly
        :meth:`get_config` with ``namespace=None``, so it raises
        :class:`NamespaceRequired` when no default namespace is configured.
        """
        return await self.get_config(ctx, None, key, default)

    # ---- typed config accessors ----
    #
    # Every config value is a canonical STRING end-to-end (DB / proto / snapshot
    # / SDK cache / wire are all string; value_type lives only on config_key as a
    # console-side write contract and is NOT pushed to the SDK). These helpers
    # wrap the string-returning :meth:`get_config_static` / :meth:`get_config`
    # and parse the value at the very edge, so callers get a typed value directly
    # (mirrors the Go SDK's ``GetConfigStaticBool`` / ``GetConfigBool`` surface
    # and Apollo's ``getIntProperty`` / ``getBooleanProperty``). They ONLY add
    # parsing; the cache / wire / existing string accessors are untouched.
    #
    # Parse rules (shared by the static and dynamic variants):
    #   - bool  : lenient, NEVER raises (see :func:`_parse_bool_lenient`).
    #   - long  : ``int(stripped)``. Python's ``int`` is arbitrary-precision, so
    #     this is naturally lossless — there is no 2^53 problem that a JSON /
    #     float64 round-trip would introduce, and no int64 clamp. A ``ValueError``
    #     (non-numeric / float syntax) ⇒ the default.
    #   - double: ``float(stripped)``. A ``ValueError`` ⇒ the default.
    #   - string: the raw value verbatim.
    #   - json  : ``json.loads(raw)``. A ``json.JSONDecodeError`` ⇒ the default.
    #
    # Miss handling: the static variants call ``get_config_static(ns, key, None)``
    # and treat a ``None`` result as a miss (the cache's own signal). The dynamic
    # variants call ``await get_config(ctx, ns, key, "")`` and treat ``""`` or
    # ``None`` as a miss — a non-string typed value never publishes an empty
    # string, so "" can only mean "no hit". On a miss the typed default is
    # returned and no parse is attempted.
    #
    # Error propagation: only the VALUE parse errors (``ValueError`` /
    # ``json.JSONDecodeError``) are caught and mapped to the default. The
    # underlying accessors' own exceptions (:class:`SDKClosed`,
    # :class:`NamespaceRequired`, :class:`NamespaceNotSubscribed`,
    # :class:`AbtestContextMissing`, ctx cancel/deadline) are NEVER swallowed —
    # they propagate to the caller unchanged.

    # -- static (sync; wrap get_config_static; user-agnostic, no abtest RPC) --

    def get_config_static_bool(
        self, namespace: str, key: str, default: bool = False
    ) -> bool:
        """Full-release value for ``(ns, key)`` parsed as a ``bool``.

        Synchronous; no abtest call. Returns ``default`` on a cache miss. On a
        hit the value is parsed leniently (:func:`_parse_bool_lenient`) so bool
        parsing never fails.
        """
        raw = self.get_config_static(namespace, key, None)
        if raw is None:
            return default
        return _parse_bool_lenient(raw)

    def get_config_static_long(
        self, namespace: str, key: str, default: int = 0
    ) -> int:
        """Full-release value for ``(ns, key)`` parsed as an ``int`` (the "long").

        Synchronous; no abtest call. Returns ``default`` on a cache miss OR when
        the value fails to parse. Python's ``int`` is arbitrary-precision, so the
        parse is lossless for values beyond 2^53 (no int64 clamp, no float
        round-trip).
        """
        raw = self.get_config_static(namespace, key, None)
        if raw is None:
            return default
        try:
            return int(raw.strip())
        except ValueError:
            return default

    def get_config_static_double(
        self, namespace: str, key: str, default: float = 0.0
    ) -> float:
        """Full-release value for ``(ns, key)`` parsed as a ``float``.

        Synchronous; no abtest call. Returns ``default`` on a cache miss OR when
        the value fails to parse.
        """
        raw = self.get_config_static(namespace, key, None)
        if raw is None:
            return default
        try:
            return float(raw.strip())
        except ValueError:
            return default

    def get_config_static_string(
        self, namespace: str, key: str, default: str = ""
    ) -> str:
        """Full-release value for ``(ns, key)`` as a ``str``.

        Synchronous; no abtest call. The symmetry-named typed counterpart of
        :meth:`get_config_static`. Returns ``default`` on a cache miss; a
        genuinely empty string value is preserved (the static path uses the
        cache's own miss signal, not a ``raw == ""`` heuristic).
        """
        raw = self.get_config_static(namespace, key, None)
        if raw is None:
            return default
        return raw

    def get_config_static_json(
        self, namespace: str, key: str, default: Any = None
    ) -> Any:
        """Full-release value for ``(ns, key)`` parsed via :func:`json.loads`.

        Synchronous; no abtest call. Returns the parsed JSON object (``dict`` /
        ``list`` / scalar). Returns ``default`` on a cache miss OR when the value
        fails to parse as JSON.
        """
        raw = self.get_config_static(namespace, key, None)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return default

    # -- dynamic (async; wrap get_config; user-scoped, honor abtest resolution) --

    async def get_config_bool(
        self,
        ctx: Optional[AbtestContext],
        namespace: Optional[str],
        key: str,
        default: bool = False,
    ) -> bool:
        """Resolve dynamic ``(ns, key)`` for the user and parse it as a ``bool``.

        Honors abtest resolution exactly like :meth:`get_config`. Returns
        ``default`` on a miss (resolved value ``""`` or ``None``); on a hit the
        value is parsed leniently (:func:`_parse_bool_lenient`) so bool parsing
        never fails. The underlying ns / ctx exceptions propagate unchanged.
        """
        raw = await self.get_config(ctx, namespace, key, "")
        if not raw:
            return default
        return _parse_bool_lenient(raw)

    async def get_config_long(
        self,
        ctx: Optional[AbtestContext],
        namespace: Optional[str],
        key: str,
        default: int = 0,
    ) -> int:
        """Resolve dynamic ``(ns, key)`` for the user and parse it as an ``int``.

        Honors abtest resolution exactly like :meth:`get_config`. Returns
        ``default`` on a miss OR when the value fails to parse. Python's ``int``
        is arbitrary-precision so the parse is lossless beyond 2^53. The
        underlying ns / ctx exceptions propagate unchanged.
        """
        raw = await self.get_config(ctx, namespace, key, "")
        if not raw:
            return default
        try:
            return int(raw.strip())
        except ValueError:
            return default

    async def get_config_double(
        self,
        ctx: Optional[AbtestContext],
        namespace: Optional[str],
        key: str,
        default: float = 0.0,
    ) -> float:
        """Resolve dynamic ``(ns, key)`` for the user and parse it as a ``float``.

        Honors abtest resolution exactly like :meth:`get_config`. Returns
        ``default`` on a miss OR when the value fails to parse. The underlying
        ns / ctx exceptions propagate unchanged.
        """
        raw = await self.get_config(ctx, namespace, key, "")
        if not raw:
            return default
        try:
            return float(raw.strip())
        except ValueError:
            return default

    async def get_config_string(
        self,
        ctx: Optional[AbtestContext],
        namespace: Optional[str],
        key: str,
        default: str = "",
    ) -> str:
        """Resolve dynamic ``(ns, key)`` for the user and return it as a ``str``.

        The symmetry-named typed counterpart of :meth:`get_config`. Honors abtest
        resolution. Returns ``default`` on a miss; a resolved-but-empty value
        (``""``) is treated as a miss because the dynamic path has no separate
        miss signal (non-string typed values never publish ``""``). Use the
        static :meth:`get_config_static_string` when you must distinguish a
        genuinely empty string value from a miss. The underlying ns / ctx
        exceptions propagate unchanged.
        """
        raw = await self.get_config(ctx, namespace, key, "")
        if not raw:
            return default
        return raw

    async def get_config_json(
        self,
        ctx: Optional[AbtestContext],
        namespace: Optional[str],
        key: str,
        default: Any = None,
    ) -> Any:
        """Resolve dynamic ``(ns, key)`` for the user and parse via :func:`json.loads`.

        Honors abtest resolution exactly like :meth:`get_config`. Returns the
        parsed JSON object (``dict`` / ``list`` / scalar). Returns ``default`` on
        a miss OR when the value fails to parse as JSON. The underlying ns / ctx
        exceptions propagate unchanged.
        """
        raw = await self.get_config(ctx, namespace, key, "")
        if not raw:
            return default
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return default

    # ---- AbtestContext factory ----

    def new_abtest_context(
        self,
        experiment_hash_id: str,
        user_attrs: Optional[Mapping[str, Any]] = None,
        *,
        trace_id: Optional[str] = None,
    ) -> AbtestContext:
        """Synchronously create an AbtestContext (pure create — NO RPC).

        ``experiment_hash_id`` is the identifier the abtest platform hashes
        to bucket this request into an experiment group (sent on the wire as
        ``user_id``). Typically a uid, but any stable per-subject key (device
        id, session id, ...) works; ``""`` / ``"0"`` means no identity and
        short-circuits every namespace to full release without an RPC.

        Construction issues NO ``GetExperimentResult`` RPC: it only builds the
        per-request context. Every namespace is fetched lazily and memoised
        at-most-once on first dynamic ``get_config`` (design 04 §B.3). To warm
        a namespace up front, call
        :meth:`AbtestContext.prefetch_config_version_flat_kv_for_namespace`
        explicitly (e.g. from a URL-whitelisted middleware).

        ``trace_id`` (sdk-trace-id §5): the request-scoped identifier shared
        by every RPC this ctx issues. ``None`` / ``""`` ⇒ the SDK generates
        a fresh UUID v4 (36-char with-dashes). Any other string is preserved
        verbatim and forwarded to the server.
        """
        return AbtestContext(
            experiment_hash_id=experiment_hash_id,
            user_attrs=user_attrs,
            owner=self,
            trace_id=trace_id,
        )

    def empty_abtest_context(self) -> AbtestContext:
        """Return an identity-less AbtestContext that never issues an RPC.

        Use this on non-user paths (cron jobs, internal pipelines) so
        ``get_config`` still works: every not-yet-resolved ns short-circuits to
        the empty result without a GetExperimentResult RPC (design 04 §B.2).
        """
        return AbtestContext(experiment_hash_id="", owner=self, empty=True)

    def abtest_context_for(
        self,
        experiment_hash_id: str,
        user_attrs: Optional[Mapping[str, Any]] = None,
    ) -> AbtestContext:
        """Return the request's AbtestContext for this uid + attrs (no RPC).

        Looks up the :class:`AbtestContextCache` installed by
        :func:`abtest_context_cache` (or :class:`AbtestMiddleware` /
        :meth:`abtest_scope`). Within one cache, calls on this client with the
        same ``experiment_hash_id`` and wire-equal ``user_attrs`` return the
        SAME ctx, so they share its per-ns memo (at most one RPC per ns).
        Wire-equal means equal after the ``GetExperimentResult`` encoding:
        ``None`` and ``{}`` match, key order is irrelevant, ``True`` and ``1``
        differ, and entries of unsupported types (dropped from the RPC) are
        ignored. Different attrs get their own ctx and their own RPCs; the SDK
        never merges attrs.

        A ctx created here carries the cache's ``trace_id`` and a copy of
        ``user_attrs`` (later edits to the caller's dict don't reach it). With
        no cache installed every call creates a fresh ctx, exactly like
        :meth:`new_abtest_context`.
        """
        cache = _abctx_cache_var.get()
        if cache is None:
            return self.new_abtest_context(experiment_hash_id, user_attrs)
        uid = experiment_hash_id if experiment_hash_id is not None else ""
        # Same normalisation as the AbtestContext constructor, so the key is
        # computed from exactly what the ctx will store.
        attrs = dict(user_attrs or {})
        key = (self, uid, _abctx_cache_attrs_key(attrs))
        return cache._get_or_create(
            key,
            (self, uid),
            lambda: self.new_abtest_context(uid, attrs, trace_id=cache.trace_id),
        )

    def abtest_context_for_uid(self, experiment_hash_id: str) -> AbtestContext:
        """Return the request's AbtestContext for this uid, ignoring attrs
        (no RPC).

        Looks up the same :class:`AbtestContextCache` as
        :meth:`abtest_context_for`:

        - if the cache already holds ctxs of this client for
          ``experiment_hash_id``, the one created FIRST is returned, whatever
          attrs it was created with, and every later call keeps returning it;
        - otherwise the ctx for ``(experiment_hash_id, no attrs)`` is fetched
          or created, exactly as ``abtest_context_for(experiment_hash_id)``
          would, so both return that same ctx from then on;
        - with no cache installed every call creates a fresh ctx without
          attrs, exactly like ``new_abtest_context(experiment_hash_id)``.

        The returned ctx may therefore carry the attrs of another read site.
        Use this ONLY for experiments that do not admit users by attrs, i.e.
        that assign groups by uid percentage or whitelist alone; for anything
        that depends on attrs, call :meth:`abtest_context_for` with them.
        """
        cache = _abctx_cache_var.get()
        if cache is None:
            return self.new_abtest_context(experiment_hash_id)
        uid = experiment_hash_id if experiment_hash_id is not None else ""
        return cache._get_or_create_for_uid(
            (self, uid),
            (self, uid, _abctx_cache_attrs_key(None)),
            lambda: self.new_abtest_context(uid, trace_id=cache.trace_id),
        )

    @asynccontextmanager
    async def abtest_scope(
        self,
        experiment_hash_id: str,
        user_attrs: Optional[Mapping[str, Any]] = None,
        *,
        trace_id: Optional[str] = None,
    ):
        """Async context manager that sets the ContextVar.

        Used by non-web pipelines so ``get_config`` calls inside the block
        automatically see the per-user AbtestContext. ``trace_id`` follows
        the same rule as :meth:`new_abtest_context` (None/"" ⇒ SDK-generated
        UUID v4). Construction issues no RPC; warm a namespace explicitly via
        :meth:`AbtestContext.prefetch_config_version_flat_kv_for_namespace` if
        desired.

        The block also gets its OWN new :class:`AbtestContextCache` (with that
        ``trace_id``), shadowing any cache already installed outside it: the
        yielded ctx is the cache's entry for ``(experiment_hash_id,
        user_attrs)``, so :meth:`abtest_context_for` with the same arguments
        inside the block returns it, and every scope yields a fresh ctx. Both
        the ctx and the cache are reset on exit.
        """
        cache_token = _abctx_cache_var.set(AbtestContextCache(trace_id))
        try:
            ctx = self.abtest_context_for(experiment_hash_id, user_attrs)
            token = abtest_ctx_var.set(ctx)
            try:
                yield ctx
            finally:
                abtest_ctx_var.reset(token)
        finally:
            _abctx_cache_var.reset(cache_token)

    def mock_abtest_context(
        self,
        experiment_hash_id: str,
        key_versions_by_ns: Mapping[str, Mapping[str, int]],
    ) -> AbtestContext:
        """Test helper from abtest-platform-sdk.md §9.4.

        Each entry in ``key_versions_by_ns`` pre-resolves the abtest result for
        that namespace; namespaces NOT in the map resolve to the empty result
        (the ctx is marked empty, so the lazy path short-circuits without an
        RPC), matching the Go ``MockAbtestContext`` behaviour.
        """
        ctx = AbtestContext(experiment_hash_id=experiment_hash_id, owner=self, empty=True)
        for ns, kv in key_versions_by_ns.items():
            ctx._seed_result(
                ns,
                _ComputeResult(
                    key_versions={str(k): int(v) for k, v in kv.items()},
                ),
            )
        return ctx

    # ---- GetExperimentResult client ----

    async def get_experiment_result(
        self,
        namespace: Optional[str],
        user_info: Optional[UserInfo] = None,
        layer_ids: Optional[Sequence[str]] = None,
        experiment_type: int = abtest_pb2.ExperimentType.EXPERIMENT_TYPE_UNSPECIFIED,
        display_type: int = abtest_pb2.ResultDisplayType.RESULT_DISPLAY_TYPE_UNSPECIFIED,
        *,
        trace_id: Optional[str] = None,
    ) -> "abtest_pb2.GetExperimentResultResponse":
        """Thin exported wrapper over ``AbtestService.GetExperimentResult``.

        Mirrors Go's ``GetExperimentResult`` (design 04 §B.6). Exposes every
        wire parameter (namespace / user_info / layer_ids / experiment_type /
        display_type) for raw experiment results, including per-group results
        and historical custom_params results. Unlike :meth:`get_config` it does NOT
        memoise into an AbtestContext and does NOT touch the local config
        cache — it returns the raw proto response so business code can read
        ``config_flat_kv`` / ``groups`` / ``gray_hits`` directly.

        Selecting ``EXPERIMENT_TYPE_CUSTOM_PARAMS`` is deprecated. For new raw
        result queries, pass ``EXPERIMENT_TYPE_CONFIG_VERSION`` explicitly;
        use :meth:`get_config` to resolve configuration values. The enum values,
        response fields, and this public method remain available. Omitting
        ``experiment_type`` still sends ``UNSPECIFIED`` (0). Servers with custom
        retired treat type 0 as CONFIG_VERSION, raise the transport error
        for explicit type 2 (gRPC FailedPrecondition / HTTP 400), and return config
        only for ALL. Older servers retain historical custom behavior. This is
        a documentation notice; it does not emit a runtime warning or rewrite defaults.

        ``gray_hits`` is grouped per hit gray release: each ``GrayReleaseHit``
        carries a ``release_id`` plus a ``key_versions`` map (config_key.key
        name → versionId), i.e. one entry per hit ``release_id`` rather than the
        old flat one-entry-per-(release, key) shape. Read a single key's target
        via ``gray_hits[i].key_versions[key_name]``.

        IMPORTANT: every int64 "version" value on this wire —
        ``gray_hits[].key_versions`` values, ``config_flat_kv`` values,
        ``groups[].params_versions`` values — is the config_version PRIMARY KEY
        id (versionId, globally unique), NOT the per-key semantic version_no
        (the n-th version of that config_key). version_no never appears on the
        SDK/business wire; it lives only in upstream telemetry.

        Namespace resolution mirrors :meth:`get_config` (explicit > default >
        :class:`NamespaceRequired`; unsubscribed > :class:`NamespaceNotSubscribed`).
        Raises when the abtest service was not configured at init.

        ``trace_id`` (sdk-trace-id §5): ``None`` / ``""`` ⇒ the SDK generates
        a fresh UUID v4 locally and forwards it on the wire so the request
        is still trace-identifiable end-to-end. Any other string is preserved
        verbatim.
        """
        if self._closed:
            raise SDKClosed("client closed")
        ns = self.resolve_namespace(namespace)
        if self._abtest_tr is None:
            raise SDKClosed("tipsy_ab_config: abtest service not configured")
        ui = user_info or UserInfo()
        tid = trace_id if trace_id else str(uuid.uuid4())
        req = abtest_pb2.GetExperimentResultRequest(
            namespace=ns,
            user_id=ui.experiment_hash_id,
            user_attrs=_encode_user_attrs(ui.attrs),
            layer_ids=list(layer_ids or []),
            experiment_type=experiment_type,
            display_type=display_type,
            trace_id=tid,
        )
        start = time.perf_counter()
        try:
            resp = await asyncio.wait_for(
                self._abtest_tr.get_experiment_result(req),
                timeout=self._cfg.abtest_timeout,
            )
        except Exception as e:  # noqa: BLE001 — CancelledError is BaseException, propagates un-logged
            dur_ms = (time.perf_counter() - start) * 1000
            logger.debug(
                "tipsy_ab_config: GetExperimentResult rpc (ns=%s, trace_id=%s, duration_ms=%.3f)",
                ns,
                tid,
                dur_ms,
                extra={"ns": ns, "trace_id": tid, "duration_ms": dur_ms, "err": repr(e)},
            )
            raise
        dur_ms = (time.perf_counter() - start) * 1000
        logger.debug(
            "tipsy_ab_config: GetExperimentResult rpc (ns=%s, trace_id=%s, duration_ms=%.3f)",
            ns,
            tid,
            dur_ms,
            extra={"ns": ns, "trace_id": tid, "duration_ms": dur_ms},
        )
        return resp

    async def _fetch_config_version_flat_kv_for_ns(
        self,
        ns: str,
        experiment_hash_id: str,
        user_attrs: Mapping[str, Any],
        trace_id: str,
    ) -> _ComputeResult:
        """Fetch + locally merge the per-ns config_version result get_config uses.

        Hardwires ``type=config_version`` +
        ``display=each_experiment_group``: the per-group response keeps the
        attribution (experiment_id / group_id / release_id) that the
        server-side flat_kv fold used to erase, and the SDK rebuilds the same
        flat key→versionId map locally via :func:`_merge_per_group_result`
        (design §1/§3). The method name keeps its historical "flat_kv"
        spelling for API stability. On any error (missing abtest connection,
        timeout, RPC failure) it bumps the per-ns fallback counter and returns
        the empty result so the caller degrades to full release silently
        (design 04 §B.3). Mirrors Go's
        ``fetchConfigVersionFlatKvForNamespace``.

        ``trace_id`` is forwarded verbatim onto the proto request so the SDK
        log line, the server log line and any downstream report channel all
        carry the same identifier (sdk-trace-id §5).
        """
        if self._abtest_tr is None:
            self._metrics.inc_abtest_fallback(ns)
            return _EMPTY_RESULT
        req = abtest_pb2.GetExperimentResultRequest(
            namespace=ns,
            user_id=experiment_hash_id,
            user_attrs=_encode_user_attrs(user_attrs),
            experiment_type=abtest_pb2.ExperimentType.EXPERIMENT_TYPE_CONFIG_VERSION,
            display_type=abtest_pb2.ResultDisplayType.RESULT_DISPLAY_TYPE_EACH_EXPERIMENT_GROUP,
            trace_id=trace_id,
        )
        start = time.perf_counter()
        try:
            resp = await asyncio.wait_for(
                self._abtest_tr.get_experiment_result(req),
                timeout=self._cfg.abtest_timeout,
            )
        except asyncio.TimeoutError as e:
            dur_ms = (time.perf_counter() - start) * 1000
            self._metrics.inc_abtest_fallback(ns)
            logger.warning(
                "tipsy_ab_config: AbtestService.GetExperimentResult timeout; "
                "falling back to full release",
                extra={"ns": ns, "timeout_s": self._cfg.abtest_timeout, "trace_id": trace_id},
            )
            logger.debug(
                "tipsy_ab_config: GetExperimentResult rpc (ns=%s, trace_id=%s, duration_ms=%.3f)",
                ns,
                trace_id,
                dur_ms,
                extra={"ns": ns, "trace_id": trace_id, "duration_ms": dur_ms, "err": repr(e)},
            )
            return _EMPTY_RESULT
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            dur_ms = (time.perf_counter() - start) * 1000
            self._metrics.inc_abtest_fallback(ns)
            logger.exception(
                "tipsy_ab_config: AbtestService.GetExperimentResult failed; "
                "falling back to full release",
                extra={"ns": ns, "trace_id": trace_id},
            )
            logger.debug(
                "tipsy_ab_config: GetExperimentResult rpc (ns=%s, trace_id=%s, duration_ms=%.3f)",
                ns,
                trace_id,
                dur_ms,
                extra={"ns": ns, "trace_id": trace_id, "duration_ms": dur_ms, "err": repr(e)},
            )
            return _EMPTY_RESULT
        dur_ms = (time.perf_counter() - start) * 1000
        logger.debug(
            "tipsy_ab_config: GetExperimentResult rpc (ns=%s, trace_id=%s, duration_ms=%.3f)",
            ns,
            trace_id,
            dur_ms,
            extra={"ns": ns, "trace_id": trace_id, "duration_ms": dur_ms},
        )
        return _merge_per_group_result(resp, ns, trace_id)

    # ---- background loops ----

    async def _startup_pull_all(self) -> None:
        failed: List[Tuple[str, BaseException]] = []
        for ns in self._namespaces:
            try:
                await self._pull_once_with_retries(ns)
            except Exception as e:  # noqa: BLE001
                self._metrics.inc_pull_failure(ns)
                logger.error(
                    "tipsy_ab_config: startup PullAll failed",
                    extra={"ns": ns, "err": str(e)},
                )
                failed.append((ns, e))
        if failed:
            details = ", ".join(f"{ns}={err}" for ns, err in failed)
            raise StartupPullFailed(f"startup PullAll failed: {details}")

    async def _pull_once_with_retries(self, ns: str) -> None:
        backoff = 0.2
        last_err: Optional[BaseException] = None
        for attempt in range(self._cfg.pull_retries):
            if attempt > 0:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 5.0)
            try:
                await self._pull_once(ns)
                return
            except Exception as e:  # noqa: BLE001
                last_err = e
        if last_err is not None:
            raise last_err

    async def _pull_once(self, ns: str) -> None:
        # sdk-trace-id §5: each background PullAll generates a fresh trace_id
        # so the server can correlate "which SDK pull triggered which log line"
        # even though the SDK instance is the same. Mirrors the Go SDK pattern.
        trace_id = str(uuid.uuid4())
        logger.debug(
            "tipsy_ab_config: PullAll",
            extra={"ns": ns, "trace_id": trace_id},
        )
        req = config_pb2.PullAllRequest(
            namespaces=[ns], trace_id=trace_id
        )
        try:
            resp = await asyncio.wait_for(
                self._config_tr.pull_all(req),
                timeout=self._cfg.pull_timeout,
            )
        except asyncio.TimeoutError as e:
            raise TimeoutError(f"PullAll({ns}) timed out") from e
        self._apply_snapshots(resp.snapshots)

    def _apply_snapshots(self, snaps: Iterable) -> None:
        for snap in snaps:
            result = self._cache.apply(snap)
            if result.business_moved:
                self._metrics.inc_business_seq_change(snap.namespace)
            if result.experiment_moved:
                self._metrics.inc_experiment_seq_change(snap.namespace)
            if result.replaced:
                self._metrics.set_local_cache_bytes(
                    snap.namespace,
                    self._cache.snapshot(snap.namespace).cached_bytes if self._cache.snapshot(snap.namespace) else 0,
                )
                logger.debug(
                    "cache replaced",
                    extra={
                        "ns": snap.namespace,
                        "business_seq": snap.business_snapshot_seq,
                        "experiment_seq": snap.experiment_snapshot_seq,
                    },
                )

    async def _run_pull_loop(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(self._cfg.pull_interval)
                if self._closed:
                    return
                for ns in self._namespaces:
                    if self._closed:
                        return
                    try:
                        await self._pull_once(ns)
                    except Exception as e:  # noqa: BLE001
                        self._metrics.inc_pull_failure(ns)
                        logger.error(
                            "tipsy_ab_config: periodic PullAll failed",
                            extra={"ns": ns, "err": str(e)},
                        )
        except asyncio.CancelledError:
            return

    async def _run_subscribe(self) -> None:
        backoff = 1.0
        max_backoff = 30.0
        try:
            while not self._closed:
                start = time.monotonic()
                try:
                    await self._subscribe_once()
                    backoff = 1.0
                except asyncio.CancelledError:
                    return
                except Exception as e:  # noqa: BLE001
                    for ns in self._namespaces:
                        self._metrics.inc_subscribe_disconnect(ns)
                    # R3: reset the backoff BEFORE logging/sleeping so the logged
                    # backoff matches the actual wait (mirrors the Go SDK). A
                    # connection that stayed up >= threshold before dropping is
                    # treated as healthy and resets to the initial delay.
                    backoff = _reset_backoff_if_stable(
                        backoff,
                        time.monotonic() - start,
                        self._stable_reset_threshold_s,
                    )
                    logger.error(
                        "tipsy_ab_config: Subscribe stream error; reconnecting",
                        extra={"err": str(e), "backoff_s": backoff},
                    )
                    try:
                        await asyncio.sleep(backoff)
                    except asyncio.CancelledError:
                        return
                    backoff = min(backoff * 2, max_backoff)
        except asyncio.CancelledError:
            return

    async def _subscribe_once(self) -> None:
        known = self._cache.known_seqs(self._namespaces)
        # sdk-trace-id §5: trace_id on Subscribe identifies "which stream
        # establishment". The server only logs this id on the entry + stream
        # error paths; per-event server pushes do not reuse it.
        trace_id = str(uuid.uuid4())
        logger.debug(
            "tipsy_ab_config: Subscribe",
            extra={"namespaces": list(self._namespaces), "trace_id": trace_id},
        )
        req = config_pb2.SubscribeRequest(
            namespaces=list(self._namespaces),
            trace_id=trace_id,
        )
        for ns, (biz, exp) in known.items():
            req.known_seqs[ns].business_snapshot_seq = biz
            req.known_seqs[ns].experiment_snapshot_seq = exp
        call = self._config_stub.Subscribe(req)
        async for ev in call:
            self._handle_event(ev)

    def _handle_event(self, ev) -> None:
        if ev is None:
            return
        which = ev.WhichOneof("payload")
        if which == "snapshot":
            snap = ev.snapshot
            self._metrics.inc_subscribe_event(snap.namespace)
            result = self._cache.apply(snap)
            if result.business_moved:
                self._metrics.inc_business_seq_change(snap.namespace)
            if result.experiment_moved:
                self._metrics.inc_experiment_seq_change(snap.namespace)
            if result.replaced:
                cur = self._cache.snapshot(snap.namespace)
                if cur is not None:
                    self._metrics.set_local_cache_bytes(snap.namespace, cur.cached_bytes)
        elif which == "heartbeat":
            # Liveness-only frame: no cache mutation, no seq tracking, no metric.
            # Explicit no-op so heartbeats are consciously ignored (parity with
            # the Go SDK) rather than falling through the unknown-payload path.
            pass
        # Unknown payload branches are silently skipped per design §5.2.

    # ---- lifecycle ----

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        for t in self._tasks:
            t.cancel()
        # Wait for tasks to finish (with a small grace period).
        if self._tasks:
            with contextlib.suppress(Exception):
                await asyncio.gather(*self._tasks, return_exceptions=True)
        # Close gRPC channels (gRPC mode only; ``None`` in HTTP mode).
        if self._config_channel is not None:
            with contextlib.suppress(Exception):
                await self._config_channel.close()
        if self._abtest_channel is not None:
            with contextlib.suppress(Exception):
                await self._abtest_channel.close()
        # Close the httpx client the SDK built itself (HTTP mode). An injected
        # ``Config.http_client`` is left untouched — the caller owns it.
        if self._owned_http_client is not None:
            with contextlib.suppress(Exception):
                await self._owned_http_client.aclose()

    async def __aenter__(self) -> "Client":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()


# ----------------------------------------------------------------------
# Public init()
# ----------------------------------------------------------------------


async def init(cfg: Config) -> Client:
    """Construct the SDK, perform startup PullAll, start background tasks.

    Transport (design §2/§5) is resolved here: ``cfg.transport`` (if non-empty)
    > ``TIPSY_SDK_TRANSPORT`` env var > ``"grpc"``. The default (gRPC) path is
    unchanged. In HTTP mode the SDK polls PullAll over HTTP and never opens a
    Subscribe stream.
    """
    if not cfg.namespaces:
        raise ValueError("tipsy_ab_config: cfg.namespaces must be non-empty")

    transport = _resolve_transport(cfg)

    if transport == TRANSPORT_HTTP:
        return await _init_http(cfg)
    return await _init_grpc(cfg)


def _resolve_transport(cfg: Config) -> str:
    """Resolve the transport mode (design §2): Config > env > default grpc."""
    raw = cfg.transport or os.getenv(TRANSPORT_ENV_VAR, "")
    mode = raw.strip().lower()
    if not mode:
        return TRANSPORT_GRPC
    if mode not in (TRANSPORT_GRPC, TRANSPORT_HTTP):
        raise ValueError(
            f"tipsy_ab_config: invalid transport {raw!r}; expected "
            f"{TRANSPORT_GRPC!r} or {TRANSPORT_HTTP!r} "
            f"(set Config.transport or the {TRANSPORT_ENV_VAR} env var)"
        )
    return mode


def _normalize_http_base_url(addr: str, field_name: str) -> str:
    """Validate an HTTP base URL and strip its trailing ``/`` (design §3).

    Validation applies only to non-empty addresses; callers handle the empty
    (degraded) case before calling this.
    """
    if not (addr.startswith("http://") or addr.startswith("https://")):
        raise ValueError(
            f"tipsy_ab_config: HTTP mode {field_name} must start with "
            f"'http://' or 'https://'; got {addr!r}"
        )
    return addr.rstrip("/")


async def _init_grpc(cfg: Config) -> Client:
    """gRPC-mode init (default; behaviour unchanged from before ST3)."""
    if not cfg.config_service_addr and cfg.channel_factory is None:
        raise ValueError("tipsy_ab_config: cfg.config_service_addr must be set")
    # channel_factory exemption (unchanged semantics): a factory-built channel
    # bypasses the SDK's auth instrumentation entirely (no interceptors are
    # attached — secret_key does not attach either), so no credential is
    # required on that path; the caller wires auth itself.
    if (
        not cfg.secret_key
        and not cfg.token
        and cfg.token_provider is None
        and cfg.channel_factory is None
    ):
        raise ValueError(
            "tipsy_ab_config: cfg.secret_key, cfg.token or cfg.token_provider "
            "must be set"
        )

    cache = ConfigCache()
    metrics = Metrics()

    auth_plugin: Optional[_TokenCache] = None
    if cfg.channel_factory is None:
        auth_plugin = _TokenCache(cfg.token, cfg.token_provider, cfg.secret_key)
        if cfg.token_provider is not None:
            # Prime the cache.
            try:
                await auth_plugin.refresh()
            except Exception:  # noqa: BLE001
                logger.exception("token_provider failed during init")

    config_channel = _build_channel(cfg, cfg.config_service_addr, auth_plugin)
    abtest_channel = (
        _build_channel(cfg, cfg.abtest_service_addr, auth_plugin)
        if cfg.abtest_service_addr or cfg.channel_factory is not None
        else None
    )

    config_stub = config_pb2_grpc.ConfigServiceStub(config_channel)
    abtest_stub = (
        abtest_pb2_grpc.AbtestServiceStub(abtest_channel)
        if abtest_channel is not None
        else None
    )

    client = Client(
        cfg=cfg,
        cache=cache,
        metrics=metrics,
        config_transport=_GrpcConfigTransport(config_stub),
        abtest_transport=(
            _GrpcAbtestTransport(abtest_stub) if abtest_stub is not None else None
        ),
        auth_plugin=auth_plugin,
        config_channel=config_channel,
        abtest_channel=abtest_channel,
        config_stub=config_stub,
    )

    await _run_startup_pull(client, cfg, metrics)

    loop = asyncio.get_event_loop()
    client._tasks.append(loop.create_task(client._run_subscribe()))
    client._tasks.append(loop.create_task(client._run_pull_loop()))
    return client


async def _init_http(cfg: Config) -> Client:
    """HTTP-mode init (design §5): protojson-over-HTTP, polling, no Subscribe."""
    if not cfg.config_service_addr:
        raise ValueError(
            "tipsy_ab_config: HTTP mode requires cfg.config_service_addr "
            "(an http(s):// base URL)"
        )
    if not cfg.secret_key and not cfg.token and cfg.token_provider is None:
        raise ValueError(
            "tipsy_ab_config: cfg.secret_key, cfg.token or cfg.token_provider "
            "must be set"
        )

    config_base = _normalize_http_base_url(
        cfg.config_service_addr, "config_service_addr"
    )
    # Empty abtest base URL keeps the existing degraded semantics (abtest
    # transport stays None); validate only when non-empty (design §3 / F2).
    abtest_base = (
        _normalize_http_base_url(cfg.abtest_service_addr, "abtest_service_addr")
        if cfg.abtest_service_addr
        else ""
    )

    # httpx is an optional dependency; import lazily only when HTTP mode is
    # actually selected so pure-gRPC users never need it installed.
    try:
        import httpx  # noqa: F401
    except ImportError as e:  # pragma: no cover - import guard
        raise ImportError(
            "tipsy_ab_config: HTTP transport requires httpx; install it with "
            "'pip install tipsy-ab-config[http]'"
        ) from e

    from ._http_transport import HttpAbtestTransport, HttpConfigTransport

    cache = ConfigCache()
    metrics = Metrics()

    auth_plugin = _TokenCache(cfg.token, cfg.token_provider, cfg.secret_key)
    if cfg.token_provider is not None:
        try:
            await auth_plugin.refresh()
        except Exception:  # noqa: BLE001
            logger.exception("token_provider failed during init")

    # Use the injected client if provided (test/customisation seam); else build
    # and own a default one (closed by aclose).
    owned_http_client: Optional["httpx.AsyncClient"] = None
    if cfg.http_client is not None:
        http_client = cfg.http_client
    else:
        http_client = httpx.AsyncClient()
        owned_http_client = http_client

    config_tr = HttpConfigTransport(
        base_url=config_base,
        client=http_client,
        auth_fn=auth_plugin.authorization,
        max_recv_message_size=cfg.max_recv_message_size,
    )
    abtest_tr = (
        HttpAbtestTransport(
            base_url=abtest_base,
            client=http_client,
            auth_fn=auth_plugin.authorization,
            max_recv_message_size=cfg.max_recv_message_size,
        )
        if abtest_base
        else None
    )

    client = Client(
        cfg=cfg,
        cache=cache,
        metrics=metrics,
        config_transport=config_tr,
        abtest_transport=abtest_tr,
        auth_plugin=auth_plugin,
        owned_http_client=owned_http_client,
    )

    await _run_startup_pull(client, cfg, metrics)

    loop = asyncio.get_event_loop()
    # HTTP mode: no Subscribe stream — periodic PullAll polling only.
    client._tasks.append(loop.create_task(client._run_pull_loop()))
    return client


async def _run_startup_pull(client: "Client", cfg: Config, metrics: Metrics) -> None:
    """Shared startup PullAll sweep + fail-open handling for both transports."""
    try:
        await client._startup_pull_all()
    except StartupPullFailed as e:
        if not cfg.startup_fail_open:
            await client.aclose()
            raise
        metrics.inc_cache_empty()
        logger.error(
            "tipsy_ab_config: startup PullAll failed; running with empty cache (fail-open)",
            extra={"err": str(e)},
        )


class _GrpcTarget(NamedTuple):
    """Parsed form of a gRPC-mode address string (方案 Y).

    Mirrors the Go SDK ``grpcTarget``:

    - ``dial_target``: the address handed to grpc.aio (scheme + query stripped
      to a bare "host:port" for grpc/grpcs; the original string verbatim for
      bare host:port and native grpc targets).
    - ``use_tls``: True only for ``grpcs://``; everything else is plaintext.
    - ``authority``: overrides the HTTP/2 :authority and, under TLS, the SNI /
      ServerName (cert-name target). Empty means "do not override".
    - ``insecure_skip_verify``: parsed from ``grpcs://...?insecure=true``. In
      Python this is advisory only because grpcio has no native
      InsecureSkipVerify; without ``Config.tls_root_certificates`` the channel
      still verifies against system roots and logs a warning.
    """

    dial_target: str
    use_tls: bool
    authority: str
    insecure_skip_verify: bool


# Managed scheme prefixes that drive scheme-based parsing. The judgement is a
# LITERAL str.startswith() match on these four strings — NOT a generic urlparse
# or "contains '://'" test. This is load bearing for two reasons:
#   1. native grpc targets such as "passthrough:///bufnet-config" also contain
#      "://" but MUST pass through as plaintext;
#   2. urlparse misclassifies bare "host:port" — e.g.
#      urlparse("ab-config-grpc:50051") yields scheme="ab-config-grpc",
#      path="50051" (a false positive). So we never trust urlparse's scheme;
#      we decide the rule by literal prefix first, and only urlparse the
#      remainder AFTER confirming a grpc:// / grpcs:// prefix.
_SCHEME_GRPC = "grpc://"
_SCHEME_GRPCS = "grpcs://"
_SCHEME_HTTP = "http://"
_SCHEME_HTTPS = "https://"


def _parse_grpc_target(addr: str) -> _GrpcTarget:
    """Resolve a gRPC-mode address into a :class:`_GrpcTarget` (方案 Y rules).

    Mirrors the Go ``parseGRPCTarget``. All errors are parameter errors
    (``ValueError`` with prefix ``tipsy_ab_config:``) raised at init parse time,
    before any channel is built, and are never absorbed by ``startup_fail_open``.

    Rules:
      1. Only addresses literally prefixed with grpc:// / grpcs:// / http:// /
         https:// are parsed by scheme.
      2. Everything else (bare "host:port" like "127.0.0.1:50051"; native grpc
         targets like "passthrough:///...", "dns:///host", "unix:path",
         "xds:///") passes through verbatim as plaintext — the unchanged legacy
         path.
      3. grpc://host:port → plaintext; any ?authority=/?insecure= query is a
         parameter error (Q1: those params are meaningless on plaintext).
      4. grpcs://host:port[?authority=&insecure=] → TLS; parse the query. A
         missing port is a parameter error (Q2: no implicit :443).
      5. http:// / https:// in gRPC mode is a parameter error (use the HTTP
         transport).
    """
    # IMPORTANT (Review F9): decide the rule by literal prefix FIRST. Never run
    # ``urlparse`` on a bare host:port — urlparse("ab-config-grpc:50051") would
    # misread "ab-config-grpc" as the scheme.
    if addr.startswith(_SCHEME_GRPCS):
        return _parse_grpcs_scheme(addr)
    if addr.startswith(_SCHEME_GRPC):
        return _parse_grpc_scheme(addr)
    if addr.startswith(_SCHEME_HTTP) or addr.startswith(_SCHEME_HTTPS):
        raise ValueError(
            f"tipsy_ab_config: {addr!r} is an HTTP base URL; gRPC mode expects a "
            "gRPC target (use the HTTP transport for http(s):// base URLs)"
        )
    # Rule 2: bare host:port and native grpc targets pass through verbatim as
    # plaintext. This keeps bufconn / in-memory / internal-DNS dialing working.
    return _GrpcTarget(
        dial_target=addr,
        use_tls=False,
        authority="",
        insecure_skip_verify=False,
    )


def _parse_grpc_scheme(addr: str) -> _GrpcTarget:
    """Handle grpc:// (plaintext). Query parameters are rejected (Q1)."""
    rest = addr[len(_SCHEME_GRPC):]
    hostport, _, query = rest.partition("?")
    if query:
        raise ValueError(
            f"tipsy_ab_config: query parameters are only valid under grpcs:// "
            f"(got {addr!r} on a plaintext grpc:// target); did you mean grpcs://?"
        )
    if not hostport:
        raise ValueError(
            f"tipsy_ab_config: grpc:// target is missing host:port in {addr!r}"
        )
    return _GrpcTarget(
        dial_target=hostport,
        use_tls=False,
        authority="",
        insecure_skip_verify=False,
    )


def _parse_grpcs_scheme(addr: str) -> _GrpcTarget:
    """Handle grpcs:// (TLS). Requires an explicit port (Q2); parses query.

    Only after confirming the grpcs:// prefix do we ``urlparse`` the remainder —
    safe because the stripped string is a real "//host:port?query" URL form.
    """
    rest = addr[len(_SCHEME_GRPCS):]
    hostport, _, raw_query = rest.partition("?")
    if not hostport:
        raise ValueError(
            f"tipsy_ab_config: grpcs:// target is missing host:port in {addr!r}"
        )
    # Parse host:port from the stripped remainder. We prepend "//" so urlparse
    # treats it as a netloc rather than a path, giving reliable hostname/port.
    parsed = urlparse("//" + hostport)
    try:
        port = parsed.port  # raises ValueError on a malformed port
    except ValueError as e:
        raise ValueError(
            f"tipsy_ab_config: invalid port in grpcs:// target {addr!r}: {e}"
        ) from e
    if port is None or not parsed.hostname:
        raise ValueError(
            f"tipsy_ab_config: grpcs:// target must specify an explicit port "
            f"(e.g. :443) in {addr!r}"
        )

    authority = ""
    insecure_skip_verify = False
    if raw_query:
        params = parse_qs(raw_query, keep_blank_values=True)
        for key in params:
            if key not in ("authority", "insecure"):
                raise ValueError(
                    f"tipsy_ab_config: unknown query parameter {key!r} in grpcs:// "
                    f"target {addr!r} (supported: authority, insecure)"
                )
        if "authority" in params:
            authority = params["authority"][-1]
        if "insecure" in params:
            raw = params["insecure"][-1].strip().lower()
            if raw in ("true", "1"):
                insecure_skip_verify = True
            elif raw in ("false", "0", ""):
                insecure_skip_verify = False
            else:
                raise ValueError(
                    f"tipsy_ab_config: invalid insecure value {params['insecure'][-1]!r} "
                    f"in grpcs:// target {addr!r} (expected true/false)"
                )

    return _GrpcTarget(
        dial_target=hostport,
        use_tls=True,
        authority=authority,
        insecure_skip_verify=insecure_skip_verify,
    )


def _service_config_for(dial_target: str) -> Optional[str]:
    """Return the gRPC service-config JSON for the given dial target, or None.

    Headless Service + round_robin opt-in: when the dial target starts with
    "dns:///" (gRPC name-resolver scheme that resolves to all backend pod
    IPs), inject a round_robin loadBalancingConfig. Every other scheme —
    bare host:port, "grpc://", "grpcs://[?...]", "passthrough:///",
    "unix:" — falls through to grpcio's default pick_first, preserving
    backwards compatibility (design §Acceptance Criteria #10).
    """
    if dial_target.startswith("dns:///"):
        return '{"loadBalancingConfig":[{"round_robin":{}}]}'
    return None


def _build_channel(
    cfg: Config,
    addr: str,
    auth_plugin: Optional[_TokenCache],
) -> "grpc.aio.Channel":
    # HARD CONSTRAINT (Review F3): the channel_factory short-circuit MUST be the
    # very first thing here, BEFORE any address parsing. When a factory is
    # injected (tests, or a host supplying a custom secure channel with its own
    # root_certificates) the addr is handed through untouched and never parsed.
    if cfg.channel_factory is not None:
        return cfg.channel_factory(addr)

    target = _parse_grpc_target(addr)

    options: List[Tuple[str, Any]] = [
        ("grpc.max_receive_message_length", cfg.max_recv_message_size),
        ("grpc.max_send_message_length", cfg.max_send_message_size),
        ("grpc.keepalive_time_ms", 30_000),
        ("grpc.keepalive_timeout_ms", 5_000),
        ("grpc.keepalive_permit_without_calls", 1),
    ]
    if target.use_tls and target.authority:
        # ssl_target_name_override drives SNI + the certificate-name target;
        # default_authority drives the HTTP/2 :authority. Dev sets both to the
        # gRPC domain (so Traefik SNI-routes to the gRPC backend and, when
        # verification is on, the cert name matches).
        options.append(("grpc.ssl_target_name_override", target.authority))
        options.append(("grpc.default_authority", target.authority))
    # Headless Service + client-side round_robin opt-in (design §2.1): only
    # ``dns:///`` dial targets pull in the round_robin service config; every
    # other scheme is left at grpcio's default pick_first (AC #10 negative
    # regression). grpcio>=1.50 honours the canonical
    # ``("grpc.service_config", json)`` option; pyproject pins grpcio>=1.60,
    # so no version probing is needed here (design R2).
    sc = _service_config_for(target.dial_target)
    if sc is not None:
        # Append the auto-injected service_config BEFORE the caller-supplied
        # cfg.channel_options below: when the same option key appears multiple
        # times, grpcio honors the last occurrence, so business-supplied
        # channel_options can still override the SDK's round_robin default.
        options.append(("grpc.service_config", sc))
    if cfg.channel_options:
        options.extend(cfg.channel_options)

    interceptors: List = []
    if auth_plugin is not None:
        # One instance PER method kind, never a single multi-inheritance object:
        # grpcio sorts interceptors with an if/elif chain
        # (``grpc/aio/_channel.py``, ``Channel.__init__``), so a class deriving
        # from both UnaryUnary- and UnaryStreamClientInterceptor matches the
        # first branch only and lands in the unary-unary list ALONE. That left
        # the unary-stream list empty and shipped ConfigService.Subscribe with
        # no ``authorization`` header (server: "missing authorization
        # metadata"), silently degrading push to pull-only polling.
        interceptors.extend(
            [
                _AuthUnaryUnaryInterceptor(auth_plugin),
                _AuthUnaryStreamInterceptor(auth_plugin),
            ]
        )

    if not target.use_tls:
        # Plaintext h2c — the unchanged legacy path (bare host:port, grpc://, or
        # a native grpc target). Mirrors the Go SDK's "insecure transport +
        # PerRPCCredentials" path; production deployments terminate TLS at the LB
        # or use grpcs://.
        return grpc.aio.insecure_channel(
            target.dial_target, options=options, interceptors=interceptors
        )

    # TLS path (grpcs://).
    #
    # root_certificates injection (design Q3 / Review F7): grpcio has no
    # Go-style InsecureSkipVerify, and a Cloudflare Origin CA (or any private /
    # self-signed CA) is NOT in the system trust store — so "system roots +
    # authority override" will fail verification against such a server. Two
    # injection seams exist, in order of preference for the Origin-Cert case:
    #   1. ``Config.tls_root_certificates`` (PEM bytes): the SDK still builds its
    #      OWN secure channel and still attaches the bearer auth interceptors
    #      (token auto-on-the-wire). This is the recommended Python path — the
    #      only way to get BOTH a custom trust anchor AND automatic bearer auth.
    #   2. ``Config.channel_factory``: full custom channel (handled by the
    #      short-circuit above). NOTE: the factory bypasses the SDK entirely, so
    #      it does NOT attach the auth interceptors — the caller must wire auth
    #      itself. Kept as a generic escape hatch, no longer the Origin-Cert
    #      recommendation.
    root = cfg.tls_root_certificates  # PEM bytes or None (None → system roots).
    if target.insecure_skip_verify and root is None:
        # ``insecure=true`` was requested but no trust anchor was injected.
        # grpcio cannot truly skip certificate verification through the standard
        # ssl_channel_credentials API (there is no InsecureSkipVerify), so this
        # is best-effort: SNI / cert-name override (set above) + system roots.
        # For Dev direct-IP + Cloudflare Origin Cert this will MOST LIKELY still
        # fail verification. The Python recommendation is to set
        # ``Config.tls_root_certificates`` to the Origin CA PEM (which then
        # verifies normally and keeps token auto-auth). WARN so the limitation
        # is visible at runtime; never use in production.
        logger.warning(
            "tipsy_ab_config: insecure=true requested but grpcio has no native "
            "InsecureSkipVerify and no Config.tls_root_certificates was provided; "
            "built a standard secure channel with system roots. For Dev "
            "direct-IP + Origin Cert this will likely fail verification — set "
            "Config.tls_root_certificates to the Origin CA PEM (recommended; "
            "keeps automatic bearer auth) or inject a custom channel via "
            "Config.channel_factory. Never use in production.",
            extra={"dial_target": target.dial_target, "authority": target.authority},
        )
    # When ``tls_root_certificates`` is set the channel verifies against the
    # injected anchor normally, so ``insecure=true`` becomes moot (no real
    # skip-verify is needed — and grpcio can't do one anyway).
    credentials = grpc.ssl_channel_credentials(root_certificates=root)
    return grpc.aio.secure_channel(
        target.dial_target,
        credentials,
        options=options,
        interceptors=interceptors,
    )


class _AuthInterceptorBase:
    """Shared credential/metadata logic for the auth interceptors.

    NOT a grpc interceptor subclass on purpose — see
    ``_AuthUnaryUnaryInterceptor`` / ``_AuthUnaryStreamInterceptor`` below for
    why each method kind needs its own class.
    """

    def __init__(self, cache: _TokenCache) -> None:
        self._cache = cache

    def _authorization(self) -> str:
        # Full header value, resolved per call (SecretKey > provider > token).
        return self._cache.authorization()


class _AuthUnaryUnaryInterceptor(
    _AuthInterceptorBase,
    grpc.aio.UnaryUnaryClientInterceptor,
):
    """Auth interceptor for unary-unary RPCs (PullAll, GetExperimentResult...).

    Attaches ``authorization: SecretKey <secret>`` / ``Bearer <token>`` to
    every outgoing unary call.
    """

    async def intercept_unary_unary(self, continuation, client_call_details, request):
        new_details = _append_auth(client_call_details, self._authorization())
        return await continuation(new_details, request)


class _AuthUnaryStreamInterceptor(
    _AuthInterceptorBase,
    grpc.aio.UnaryStreamClientInterceptor,
):
    """Auth interceptor for server-streaming RPCs (ConfigService.Subscribe).

    Split from the unary-unary interceptor because grpcio registers
    interceptors through an if/elif chain over the four method kinds, so a
    single object inheriting several interceptor ABCs is only ever registered
    under the FIRST kind that matches. Both classes must be instantiated and
    passed separately (see ``_build_channel``) for auth to reach both unary and
    streaming calls.
    """

    async def intercept_unary_stream(self, continuation, client_call_details, request):
        new_details = _append_auth(client_call_details, self._authorization())
        return await continuation(new_details, request)


def _append_auth(details, authorization: str):
    md = list(details.metadata) if details.metadata is not None else []
    md.append(("authorization", authorization))
    return details._replace(metadata=md)


def _encode_user_attrs(attrs: Mapping[str, Any]) -> Mapping[str, Any]:
    """Build the ``map<string, Value>`` proto payload from a plain dict."""
    if not attrs:
        return {}
    out: Dict[str, abtest_pb2.Value] = {}
    for k, v in attrs.items():
        encoded = _encode_value(v)
        if encoded is None:
            logger.warning(
                "tipsy_ab_config: dropping unsupported user_attr value type",
                extra={"key": k, "type": type(v).__name__},
            )
            continue
        out[k] = encoded
    return out


def _encode_value(v: Any) -> Optional[abtest_pb2.Value]:
    wire = _wire_value(v)
    if wire is None:
        return None
    field_name, value = wire
    return abtest_pb2.Value(**{field_name: value})


def _wire_value(v: Any) -> Optional[Tuple[str, Any]]:
    """Map one user_attr value to its wire ``Value`` field ``(name, value)``.

    The single source of the encoding rules, shared by :func:`_encode_value`
    (the RPC payload) and :func:`_abctx_cache_attrs_key` (the
    AbtestContextCache key), so "same key" and "same on the wire" are one
    judgement. ``bool`` must be checked before ``int`` because
    ``isinstance(True, int)`` is True. Unsupported types ⇒ ``None``.
    """
    if isinstance(v, bool):
        return ("b", v)
    if isinstance(v, int):
        return ("i", v)
    if isinstance(v, float):
        return ("d", v)
    if isinstance(v, str):
        return ("s", v)
    return None


def _abctx_cache_attrs_key(
    attrs: Optional[Mapping[str, Any]],
) -> FrozenSet[Tuple[Any, str, Any]]:
    """Canonical, order-independent form of ``attrs`` for the cache key.

    One ``(name, wire field, value)`` triple per encodable entry; entries the
    RPC would drop are skipped silently (the RPC path already WARNs). A
    ``float`` is keyed by its 64-bit pattern, matching the wire ``double``
    (``0.0`` vs ``-0.0`` differ, a NaN matches itself). Structured tuples, not
    a joined string, so names and values containing separators can't collide.
    """
    if not attrs:
        return frozenset()
    out = []
    for name, v in attrs.items():
        wire = _wire_value(v)
        if wire is None:
            continue
        field_name, value = wire
        if field_name == "d":
            value = struct.pack("<d", value)
        out.append((name, field_name, value))
    return frozenset(out)
