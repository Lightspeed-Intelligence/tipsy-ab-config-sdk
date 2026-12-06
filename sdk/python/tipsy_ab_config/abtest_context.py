"""Per-request AbtestContext for the Python SDK.

Mirrors the Go ``AbtestContext`` semantics (design 04 §B.2/§B.3/§B.4),
adapted for asyncio:

- :meth:`Client.new_abtest_context` is a synchronous factory that purely
  CREATES the context: construction issues NO ``GetExperimentResult`` RPC.
  Every namespace is fetched lazily on first dynamic ``get_config`` for that
  ns (or eagerly via the explicit
  :meth:`AbtestContext.prefetch_config_version_flat_kv_for_namespace` API)
  and memoised into ``results`` so the whole request link issues AT MOST ONE
  ``GetExperimentResult`` RPC per namespace.
- Concurrency: business code may fan out multiple ``asyncio.Task``s within
  one request that share the same AbtestContext (the contract is
  "AbtestContext is safe for concurrent use by all tasks participating in
  the same request"). Per-ns first-access is deduplicated via a shared
  ``_NsResult`` slot created by the synchronous :meth:`_ensure_fetch` helper:
  the first accessor of a not-yet-fetched ns creates the slot + spawns the
  single RPC task, every other accessor awaits the SAME task. The slot-
  creation critical section crosses no ``await`` (single-threaded event loop),
  so it needs no lock. Net effect mirrors Go's ``computeStatus`` (done
  channel).
- :meth:`Client.empty_abtest_context` returns an identity-less ctx whose
  every not-yet-resolved ns short-circuits to the empty result (no RPC).

We expose ``abtest_ctx_var`` (a :class:`contextvars.ContextVar`) so the
FastAPI / Starlette middleware can stash the ctx for the request lifetime,
and ``Client.get_config`` retrieves it via ``contextvars`` when the caller
didn't pass one explicitly.

Request-scoped reuse across read sites: :func:`abtest_context_cache` installs
an :class:`AbtestContextCache` on a second ContextVar, and
:meth:`Client.abtest_context_for` returns ONE AbtestContext per
``(client, uid, wire-equal attrs)`` within it, so read sites that pass the same
uid + attrs share the per-ns memo (at most one RPC per ns), while different
attrs get their own ctx. :meth:`Client.abtest_context_for_uid` ignores attrs:
it returns the ctx created FIRST for ``(client, uid)`` in that cache. The cache
has no size limit: install it per request or per task, never on a long-lived
context.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Hashable, Mapping, Optional, TYPE_CHECKING

import contextvars

from .exceptions import AbtestContextMissing

if TYPE_CHECKING:  # pragma: no cover
    from .client import Client


logger = logging.getLogger("tipsy_ab_config")


# ``abtest_ctx_var`` is the contextvar the FastAPI middleware writes to. Use
# ``token = abtest_ctx_var.set(ctx)`` then ``abtest_ctx_var.reset(token)`` in
# try/finally to clean up per design §3.4.
abtest_ctx_var: contextvars.ContextVar[Optional["AbtestContext"]] = (
    contextvars.ContextVar("tipsy_ab_config.abtest_ctx", default=None)
)


# Attribution source values (design §2). Internal — they surface only through
# the get_config hit log's ``reason`` field (client.py maps them to the SLS
# reason enum: experiment / gray_whitelist / abtest_unattributed).
_ATTR_SOURCE_EXPERIMENT = "experiment"
_ATTR_SOURCE_GRAY_WHITELIST = "gray_whitelist"
_ATTR_SOURCE_UNATTRIBUTED = "unattributed"


@dataclass(frozen=True)
class _KeyAttribution:
    """Attribution for one merged ``key_versions`` entry (design §2).

    - ``source == "experiment"``     ⇒ ``experiment_id`` / ``group_id`` non-empty.
    - ``source == "gray_whitelist"`` ⇒ ``release_id`` non-zero.
    - ``source == "unattributed"``   ⇒ the value is valid but its origin is
      unknown (empty-id group, ``release_id == 0``, mock seeds).

    Attribution is a second, independent track from value resolution (design
    §3 core invariant F3): a missing / unattributed entry only degrades the
    hit log's ``reason`` — it never changes which versionId wins.
    """

    source: str
    experiment_id: str = ""
    group_id: str = ""
    release_id: int = 0


_UNATTRIBUTED = _KeyAttribution(source=_ATTR_SOURCE_UNATTRIBUTED)


@dataclass
class _ComputeResult:
    """GetExperimentResult result the SDK keeps on the AbtestContext.

    ``key_versions`` maps config_key.name → version_id, rebuilt locally by the
    SDK's merge of the per-group (EACH_EXPERIMENT_GROUP) response
    (``client._merge_per_group_result``, design §3) — same key→versionId
    semantics as the server-side ``config_flat_kv`` fold it replaces.

    ``attribution`` is the parallel key → :class:`_KeyAttribution` map: every
    key the merge writes into ``key_versions`` also gets an attribution entry
    (possibly unattributed), so the hit-log ``reason`` is always decidable.
    Mock seeds (``Client.mock_abtest_context``) populate only ``key_versions``;
    consumers treat a missing attribution entry as unattributed.
    """

    key_versions: Dict[str, int] = field(default_factory=dict)
    attribution: Dict[str, _KeyAttribution] = field(default_factory=dict)


# Sentinel "no abtest hits" result for degraded / identity-less paths. Its
# object IDENTITY is load-bearing: the reason=default hit log reports
# ``default_cause=abtest_unavailable`` exactly when the result ``is`` this
# object (``client._default_cause``). Never compare it with ``==``:
# ``_ComputeResult`` is a dataclass, so a successful-but-empty merge compares
# equal by value. A successful merge must always build a fresh
# ``_ComputeResult``, even an empty one.
_EMPTY_RESULT = _ComputeResult()


def _is_no_user_experiment_hash_id(experiment_hash_id: str) -> bool:
    """``""`` and ``"0"`` carry no real user identity (mirrors Go's
    ``isNoUserExperimentHashID``): such a ctx never participates in experiment /
    whitelist logic."""
    return experiment_hash_id in ("", "0")


@dataclass
class UserInfo:
    """SDK-stable view of the user identity carried by an AbtestContext.

    ``experiment_hash_id`` is the identifier the abtest platform hashes to
    bucket the request into an experiment group (sent on the wire as
    ``user_id``; typically a uid, device id or any other stable per-subject
    key). Business code retrieves it via ``ctx.user_info`` (design 04 §B.4).
    ``attrs`` aliases the constructor map (may be empty) and is read-only.
    Mirrors the Go ``UserInfo{ExperimentHashID, Attrs}`` struct.
    """

    experiment_hash_id: str = ""
    attrs: Mapping[str, Any] = field(default_factory=dict)


class _NsResult:
    """Shared result slot for one (request, namespace) pair.

    Mirrors Go's ``computeStatus``: ``task`` is the single in-flight (or
    completed) ``GetExperimentResult`` task for this ns within the request
    link, or ``None`` for a pre-resolved (mock/empty/unsubscribed) ns whose
    ``result`` is already set. Concurrent first-accessors share one
    ``_NsResult`` and await the same ``task``, so AT MOST ONE RPC is issued
    per ns per request.
    """

    __slots__ = ("task", "result")

    def __init__(
        self,
        task: "Optional[asyncio.Task[_ComputeResult]]" = None,
        result: Optional[_ComputeResult] = None,
    ) -> None:
        self.task = task
        self.result = result


class AbtestContext:
    """Per-request abtest result memo.

    Construct via :meth:`Client.new_abtest_context` (pure create — issues NO
    RPC), :meth:`Client.empty_abtest_context` (identity-less, no RPC), or
    :meth:`Client.mock_abtest_context` (test helper). ``AbtestContext``
    survives only the lifetime of a single inbound request and is bound to the
    issuing ``Client`` (which owns the local cache referenced during
    ``get_config``). To warm a namespace up front, call
    :meth:`prefetch_config_version_flat_kv_for_namespace` explicitly.
    """

    def __init__(
        self,
        experiment_hash_id: str = "",
        user_attrs: Optional[Mapping[str, Any]] = None,
        owner: "Optional[Client]" = None,
        empty: bool = False,
        trace_id: Optional[str] = None,
    ) -> None:
        # Normalise a None experiment_hash_id to "" (parity with the Java
        # constructor's null → "" at AbtestContext.java:84). A None would
        # otherwise bypass the no-user shortcut in _ensure_fetch and break
        # proto encoding downstream (user_id must be a str on the wire).
        self.experiment_hash_id = (
            experiment_hash_id if experiment_hash_id is not None else ""
        )
        self.user_attrs: Dict[str, Any] = dict(user_attrs or {})
        # trace_id is the request-scoped identifier shared by every RPC this
        # ctx issues (design 04 §B.2 + sdk-trace-id §5). Empty / None on input
        # ⇒ generate a fresh UUID v4 here so downstream call sites can always
        # rely on a non-empty value. We use ``str(uuid.uuid4())`` (36-char
        # with-dashes form) to match the Go side / the server's
        # ``uuid.New().String()``.
        self.trace_id: str = trace_id if trace_id else str(uuid.uuid4())
        # ns → _NsResult. Populated lazily on first dynamic get_config for a
        # ns (or eagerly via prefetch_config_version_flat_kv_for_namespace).
        self._results: Dict[str, _NsResult] = {}
        # owner is the Client that issued this ctx; used to fire the lazy
        # per-ns RPC and to check subscription.
        self._owner = owner
        # empty marks an identity-less / mock ctx: every not-yet-resolved ns
        # short-circuits to the empty result without issuing any RPC.
        self._empty = empty

    # ---- accessors ----

    @property
    def user_info(self) -> UserInfo:
        """Full user identity (experiment_hash_id + attrs) this ctx was
        constructed with.

        Mirrors Go's ``UserInfo()`` accessor (design 04 §B.4). ``attrs``
        aliases the constructor map and is read-only.
        """
        return UserInfo(
            experiment_hash_id=self.experiment_hash_id, attrs=self.user_attrs
        )

    # ---- per-ns memoised result ----

    def _seed_result(self, ns: str, result: _ComputeResult) -> None:
        """Pre-resolve ``ns`` to ``result`` (mock / eager-sync helpers)."""
        self._results[ns] = _NsResult(result=result)

    def _ensure_fetch(self, ns: str) -> _NsResult:
        """Ensure ``ns`` is fetched (or short-circuited) exactly once.

        The single slot-creation primitive shared by :meth:`wait_for_abtest`
        and :meth:`prefetch_config_version_flat_kv_for_namespace`. Looks up the
        per-ns ``_NsResult`` slot; when absent it either short-circuits to the
        empty result (identity-less / mock / owner-less / unsubscribed ns, or a
        no-user experiment_hash_id ``""`` / ``"0"`` — NO RPC) or spawns the single
        ``GetExperimentResult`` task and memoises its slot. Idempotent: an
        already-present ns returns the existing slot without spawning a new
        task, preserving at-most-once.

        A pre-seeded slot (mock via :meth:`_seed_result`) always wins: the slot
        lookup precedes the short-circuit condition, so a
        ``MockAbtestContext(experiment_hash_id="", …)`` still serves its seeded per-ns
        result rather than the empty short-circuit.

        Synchronous and lock-free: the lookup-then-create section crosses no
        ``await``, so on the single-threaded event loop it is atomic with
        respect to other tasks. Spawning the task requires a running event loop
        (``asyncio.ensure_future``).
        """
        slot = self._results.get(ns)
        if slot is None:
            no_user = _is_no_user_experiment_hash_id(self.experiment_hash_id)
            if (
                self._empty
                or self._owner is None
                or no_user
                or not self._owner.is_subscribed(ns)
            ):
                # Identity-less / mock / no-user id / unsubscribed ns: resolve
                # to empty without an RPC. An experiment_hash_id of "" or "0"
                # carries no real user identity, so it never participates in experiment /
                # whitelist logic — it short-circuits here (no abtestFallback
                # metric: this is a deliberate skip, not a degradation).
                # (Dynamic get_config rejects unsubscribed ns earlier via
                # resolve_namespace; this guards the low-level entry.)
                if no_user and not self._empty and self._owner is not None:
                    logger.debug(
                        "tipsy_ab_config: skip abtest: no-user uid",
                        extra={
                            "ns": ns,
                            "uid": self.experiment_hash_id,
                            "trace_id": self.trace_id,
                        },
                    )
                slot = _NsResult(result=_EMPTY_RESULT)
            else:
                task = asyncio.ensure_future(
                    self._owner._fetch_config_version_flat_kv_for_ns(
                        ns, self.experiment_hash_id, self.user_attrs, self.trace_id
                    )
                )
                slot = _NsResult(task=task)
            self._results[ns] = slot
        return slot

    def prefetch_config_version_flat_kv_for_namespace(self, ns: str) -> None:
        """Eagerly warm the per-ns ``config_version`` result for ``ns``.

        Explicit opt-in prefetch: spawns the single per-ns
        ``GetExperimentResult`` (type=config_version,
        display=each_experiment_group, merged locally into the flat
        key→versionId map — the method name keeps its historical "flat_kv"
        spelling for API stability) task in the background and memoises its
        slot, so a later ``get_config`` for ``ns`` reuses the SAME task
        (at-most-once). Returns immediately — it does NOT await the result.

        Idempotent: prefetching an already-fetched ns is a no-op. An empty /
        identity-less / mock ctx and an unsubscribed ns short-circuit inside
        :meth:`_ensure_fetch` without issuing any RPC.

        Must be called from within a running asyncio event loop (the spawn uses
        ``asyncio.ensure_future``).
        """
        self._ensure_fetch(ns)

    async def wait_for_abtest(self, namespace: str) -> _ComputeResult:
        """Return the memoised abtest result for ``namespace``.

        First access for a not-yet-fetched ns fetches it exactly once and
        memoises it (design 04 §B.3) via the shared :meth:`_ensure_fetch`
        primitive; the first accessor creates the slot + spawns the single RPC
        task, every other task that races on the same ns finds the existing
        slot and awaits the SAME task. Net effect: AT MOST ONE
        GetExperimentResult RPC per ns per request link.

        Returns the empty result (no hits) when the per-ns call failed —
        a single-ns failure degrades that ns silently so the awaiting
        ``get_config`` falls through to the full-release branch.
        """
        slot = self._ensure_fetch(namespace)
        if slot.result is not None:
            return slot.result
        assert slot.task is not None
        try:
            return await asyncio.shield(slot.task)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            # Per-ns failure degrades silently (the RPC helper already logs +
            # bumps the fallback metric); the caller falls through to full.
            return _EMPTY_RESULT


class AbtestContextCache:
    """Request-scoped table of AbtestContexts keyed by client + uid + attrs.

    Install one per request (or per task) with :func:`abtest_context_cache`;
    :meth:`Client.abtest_context_for` then gets or creates the ctx for a
    ``(client, experiment_hash_id, attrs)`` triple, where attrs compare by
    their wire encoding (what ``GetExperimentResult`` would send). Every ctx
    created through one cache carries the cache's ``trace_id``.

    The cache also remembers, per ``(client, experiment_hash_id)``, the ctx
    that was created first; :meth:`Client.abtest_context_for_uid` returns that
    one whatever attrs it was created with.

    asyncio child tasks copy the current context, so they see the SAME cache
    object and share its entries. There is no size limit and no eviction: a
    request only ever sees a handful of uid + attrs combinations, but a cache
    left on a long-lived context grows forever.
    """

    __slots__ = ("_entries", "_first_by_uid", "_trace_id")

    def __init__(self, trace_id: Optional[str] = None) -> None:
        # Same rule as AbtestContext: None / "" ⇒ fresh UUID v4.
        self._trace_id: str = trace_id if trace_id else str(uuid.uuid4())
        self._entries: Dict[Hashable, AbtestContext] = {}
        # (client, uid) → the ctx created first for that pair. Entries are
        # never removed, so neither is this index.
        self._first_by_uid: Dict[Hashable, AbtestContext] = {}

    @property
    def trace_id(self) -> str:
        """trace_id shared by every AbtestContext created through this cache."""
        return self._trace_id

    def _get_or_create(
        self,
        key: Hashable,
        uid_key: Hashable,
        create: Callable[[], AbtestContext],
    ) -> AbtestContext:
        """Return the ctx stored under ``key``, creating it on first use.

        A newly created ctx also becomes the first-created ctx of ``uid_key``
        (its ``(client, uid)``) unless that pair already has one.

        Crosses no ``await`` (``create`` only constructs a ctx, no RPC), so it
        is atomic on the event loop. ``dict.setdefault`` additionally keeps
        the stored ctx unique when sync code calls in from worker threads.
        """
        ctx = self._entries.get(key)
        if ctx is None:
            ctx = self._entries.setdefault(key, create())
            # Index the ctx that is actually stored (setdefault's return), not
            # the one create() built: another thread may have stored first.
            self._first_by_uid.setdefault(uid_key, ctx)
        return ctx

    def _get_or_create_for_uid(
        self,
        uid_key: Hashable,
        key: Hashable,
        create: Callable[[], AbtestContext],
    ) -> AbtestContext:
        """Return the first-created ctx of ``uid_key``.

        When the pair has none yet, get or create the ctx under ``key`` (the
        empty-attrs key) and index it. The return value always comes from the
        index, never straight from the entry just created, so worker threads
        racing on the first access all get the same ctx.
        """
        ctx = self._first_by_uid.get(uid_key)
        if ctx is None:
            ctx = self._first_by_uid.setdefault(
                uid_key, self._get_or_create(key, uid_key, create)
            )
        return ctx


# The installed AbtestContextCache, if any. Internal: install it through
# abtest_context_cache() (or AbtestMiddleware / Client.abtest_scope).
_abctx_cache_var: contextvars.ContextVar[Optional[AbtestContextCache]] = (
    contextvars.ContextVar("tipsy_ab_config.abtest_ctx_cache", default=None)
)


class _AbctxCacheScope:
    """Context manager returned by :func:`abtest_context_cache`.

    Works with both ``with`` and ``async with``. Single use: each
    :func:`abtest_context_cache` call returns a new scope.
    """

    __slots__ = ("_token", "_trace_id")

    def __init__(self, trace_id: Optional[str]) -> None:
        self._trace_id = trace_id
        self._token: Optional[contextvars.Token[Optional[AbtestContextCache]]] = None

    def __enter__(self) -> AbtestContextCache:
        cache = _abctx_cache_var.get()
        if cache is None:
            cache = AbtestContextCache(self._trace_id)
            self._token = _abctx_cache_var.set(cache)
        return cache

    def __exit__(self, *exc_info: object) -> None:
        if self._token is not None:
            _abctx_cache_var.reset(self._token)
            self._token = None

    async def __aenter__(self) -> AbtestContextCache:
        return self.__enter__()

    async def __aexit__(self, *exc_info: object) -> None:
        self.__exit__(*exc_info)


def abtest_context_cache(*, trace_id: Optional[str] = None) -> _AbctxCacheScope:
    """Install a request-scoped :class:`AbtestContextCache` for the block.

    Use as ``with abtest_context_cache(trace_id=...) as cache:`` (or
    ``async with``). If the current context already has a cache, the block
    reuses it — its entries stay reachable, ``trace_id`` is ignored, and the
    exit leaves it installed. Otherwise a new cache is created (``trace_id``
    None / "" ⇒ fresh UUID v4), installed, and removed again on exit.

    Inside the block :meth:`Client.abtest_context_for` returns one
    AbtestContext per client + uid + wire-equal attrs, and
    :meth:`Client.abtest_context_for_uid` returns the one created first for
    client + uid. Install per request or per task: tasks spawned inside the
    block inherit the cache, so a background task that outlives the request
    keeps using (and growing) it — give such tasks a fresh context or use
    :meth:`Client.new_abtest_context`.
    """
    return _AbctxCacheScope(trace_id)


def _ensure_ctx(ctx: Optional[AbtestContext]) -> AbtestContext:
    """Raise ``AbtestContextMissing`` for ``None``; return ``ctx`` otherwise."""
    if ctx is None:
        raise AbtestContextMissing("abtest context missing")
    return ctx
