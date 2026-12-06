"""``Client.abtest_context_for_uid`` and ``AbtestContextCacheMiddleware`` tests
(abctx-for-uid design).

Scenario ids (S1…S8) refer to the design's ``## 场景`` list. RPC counts and the
trace id each ``GetExperimentResult`` carried come from the in-process
``FakeAbtestServicer``.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from tipsy_ab_config import Config, abtest_context_cache, abtest_ctx_var, init
from tipsy_ab_config.abtest_context import _abctx_cache_var

from .conftest import (
    FakeAbtestServicer,
    FakeConfigServicer,
    issue_test_token,
    make_per_group_result,
    make_snapshot,
)


def _config(cfg_addr: str, ab_addr: str) -> Config:
    return Config(
        namespaces=["ns1"],
        config_service_addr=cfg_addr,
        abtest_service_addr=ab_addr,
        token=issue_test_token(),
        pull_interval=10.0,
        pull_retries=1,
    )


@pytest.fixture
async def cli(
    cfg_servicer: FakeConfigServicer,
    ab_servicer: FakeAbtestServicer,
    running_servers,
):
    """Client whose ns1 keys resolve to "ab-*" on an experiment hit and to
    "full-*" otherwise, so a read proves whether the RPC result was used."""
    cfg_addr, ab_addr = running_servers
    cfg_servicer.set_pull_snapshot(
        make_snapshot(
            "ns1", 1, 1,
            {
                "k1": (1, {1: "full-1", 2: "ab-1"}),
                "k2": (1, {1: "full-2", 2: "ab-2"}),
            },
        )
    )
    ab_servicer.set_response("ns1", make_per_group_result({"k1": 2, "k2": 2}))
    c = await init(_config(cfg_addr, ab_addr))
    try:
        yield c
    finally:
        await c.aclose()


# ---------------------------------------------------------------------------
# S1: the uid already has one ctx ⇒ for_uid returns it, creates nothing.
# ---------------------------------------------------------------------------


async def test_s1_returns_existing_ctx_of_uid(cli, ab_servicer):
    with abtest_context_cache() as cache:
        a = cli.abtest_context_for("u1", {"country": "US"})
        got = cli.abtest_context_for_uid("u1")
        assert got is a
        assert got.user_attrs == {"country": "US"}
        # Nothing new was created and nothing was sent.
        assert list(cache._entries.values()) == [a]
        assert ab_servicer.calls == 0
        # Reads through either handle share the one per-ns RPC.
        assert await cli.get_config(a, "ns1", "k1", "") == "ab-1"
        assert await cli.get_config(got, "ns1", "k2", "") == "ab-2"
    assert ab_servicer.calls_by_ns.get("ns1", 0) == 1


# ---------------------------------------------------------------------------
# S2: the uid has several ctxs ⇒ for_uid returns the one created first, on
# every call.
# ---------------------------------------------------------------------------


async def test_s2_returns_first_created_ctx_every_time(cli):
    with abtest_context_cache():
        a = cli.abtest_context_for("u1", {"country": "US"})
        b = cli.abtest_context_for("u1", {"country": "JP"})
        assert a is not b
        assert cli.abtest_context_for_uid("u1") is a
        assert cli.abtest_context_for_uid("u1") is a
        # Later ctxs of the same uid (the empty-attrs one included) and
        # re-reading the existing ones don't move it.
        c = cli.abtest_context_for("u1", {"country": "FR"})
        empty = cli.abtest_context_for("u1")
        assert cli.abtest_context_for("u1", {"country": "JP"}) is b
        assert len({id(x) for x in (a, b, c, empty)}) == 4
        for _ in range(3):
            assert cli.abtest_context_for_uid("u1") is a


# ---------------------------------------------------------------------------
# S3: no ctx for this uid yet ⇒ get or create the (uid, empty attrs) one.
# ---------------------------------------------------------------------------


async def test_s3_creates_empty_attrs_ctx_when_uid_absent(cli, ab_servicer):
    with abtest_context_cache(trace_id="trace-T") as cache:
        other = cli.abtest_context_for("u2", {"country": "US"})
        got = cli.abtest_context_for_uid("u1")
        assert got is not other
        assert got.experiment_hash_id == "u1"
        assert got.user_attrs == {}
        assert got.trace_id == "trace-T"
        assert got._owner is cli
        # The empty-attrs lookups and for_uid all return this one ctx.
        assert cli.abtest_context_for("u1") is got
        assert cli.abtest_context_for("u1", {}) is got
        assert cli.abtest_context_for_uid("u1") is got
        assert len(cache._entries) == 2
        # A ctx with attrs created afterwards doesn't replace it.
        later = cli.abtest_context_for("u1", {"country": "US"})
        assert later is not got
        assert cli.abtest_context_for_uid("u1") is got
        assert await cli.get_config(got, "ns1", "k1", "") == "ab-1"
    assert len(ab_servicer.reqs) == 1
    assert ab_servicer.reqs[0].trace_id == "trace-T"
    assert dict(ab_servicer.reqs[0].user_attrs) == {}


# ---------------------------------------------------------------------------
# S4: no cache installed ⇒ a fresh empty-attrs ctx per call, same as
# new_abtest_context(uid).
# ---------------------------------------------------------------------------


async def test_s4_no_cache_creates_fresh_ctx_each_call(cli, ab_servicer):
    assert _abctx_cache_var.get() is None
    a = cli.abtest_context_for_uid("u1")
    b = cli.abtest_context_for_uid("u1")
    assert a is not b
    assert a.trace_id != b.trace_id
    manual = cli.new_abtest_context("u1")
    for ctx in (a, b, manual):
        assert ctx.experiment_hash_id == "u1"
        assert ctx.user_attrs == {}
        assert ctx._owner is cli
        assert uuid.UUID(ctx.trace_id).version == 4
        assert await cli.get_config(ctx, "ns1", "k1", "") == "ab-1"
    # One RPC per ctx: nothing shared without a cache.
    assert ab_servicer.calls_by_ns.get("ns1", 0) == 3
    assert _abctx_cache_var.get() is None


# ---------------------------------------------------------------------------
# S5: another client's ctx for the same uid is never returned.
# ---------------------------------------------------------------------------


async def test_s5_clients_are_isolated(cli, running_servers):
    cfg_addr, ab_addr = running_servers
    other = await init(_config(cfg_addr, ab_addr))
    try:
        with abtest_context_cache():
            x = cli.abtest_context_for("u1", {"country": "US"})
            y = other.abtest_context_for_uid("u1")
            assert y is not x
            assert y._owner is other
            assert y.user_attrs == {}
            assert other.abtest_context_for("u1") is y
            assert other.abtest_context_for_uid("u1") is y
            # cli's own first-created ctx is untouched.
            assert cli.abtest_context_for_uid("u1") is x
    finally:
        await other.aclose()


# ---------------------------------------------------------------------------
# S6: concurrent first access from worker threads (sync handlers run in a
# thread pool with a copy of the request context) ⇒ one ctx, one RPC.
# ---------------------------------------------------------------------------


async def test_s6_concurrent_threads_share_ctx_and_rpc(cli, ab_servicer):
    n = 16
    loop = asyncio.get_running_loop()
    barrier = threading.Barrier(n)
    ab_servicer.delay = 0.05  # keep the RPC in flight while readers pile up

    def worker(key: str):
        barrier.wait(timeout=10)  # all threads make their first call together
        ctx = cli.abtest_context_for_uid("u1")
        fut = asyncio.run_coroutine_threadsafe(
            cli.get_config(ctx, "ns1", key, ""), loop
        )
        return ctx, fut.result(timeout=10)

    with abtest_context_cache() as cache, ThreadPoolExecutor(max_workers=n) as pool:
        results = await asyncio.gather(
            *(
                loop.run_in_executor(
                    pool,
                    contextvars.copy_context().run,
                    worker,
                    "k1" if i % 2 else "k2",
                )
                for i in range(n)
            )
        )
        assert len(cache._entries) == 1
        assert cli.abtest_context_for_uid("u1") is results[0][0]
    assert len({id(ctx) for ctx, _ in results}) == 1
    assert {v for _, v in results} == {"ab-1", "ab-2"}
    assert ab_servicer.calls_by_ns.get("ns1", 0) == 1


async def test_s6_thread_racing_with_abtest_context_for_gets_indexed_ctx(
    cli, monkeypatch
):
    """A for_uid call that loses the race to index its new empty-attrs ctx
    returns the indexed one (the ctx another thread created meanwhile), so
    every for_uid caller still gets the same ctx."""
    entered = threading.Event()
    release = threading.Event()
    real_new = cli.new_abtest_context

    def slow_new(experiment_hash_id, user_attrs=None, **kwargs):
        if threading.current_thread() is not threading.main_thread():
            entered.set()
            assert release.wait(timeout=10)
        return real_new(experiment_hash_id, user_attrs, **kwargs)

    monkeypatch.setattr(cli, "new_abtest_context", slow_new)
    got = []
    with abtest_context_cache() as cache:
        t = threading.Thread(
            target=contextvars.copy_context().run,
            args=(lambda: got.append(cli.abtest_context_for_uid("u1")),),
        )
        t.start()
        try:
            # The thread found no ctx for u1 and is now building one.
            assert entered.wait(timeout=10)
            first = cli.abtest_context_for("u1", {"country": "US"})
        finally:
            release.set()
            t.join(timeout=10)
        assert len(got) == 1 and got[0] is first
        assert cli.abtest_context_for_uid("u1") is first
        # The thread's ctx is still the cache entry for (u1, no attrs).
        assert len(cache._entries) == 2
        assert cli.abtest_context_for("u1") is not first


async def test_n1_index_holds_the_stored_ctx_not_the_discarded_one(cli):
    """N-1: when another thread stores the entry first, ``setdefault`` drops
    the ctx this call built; the uid index must hold the stored one."""

    class _LosingEntries(dict):
        """Simulates a thread that stores ``key`` between this call's miss
        and its ``setdefault``."""

        def setdefault(self, key, default=None):
            if key not in self:
                self[key] = cli.new_abtest_context("u1", {"country": "US"})
            return super().setdefault(key, default)

    with abtest_context_cache() as cache:
        cache._entries = _LosingEntries()
        got = cli.abtest_context_for("u1", {"country": "US"})
        (stored,) = cache._entries.values()
        assert got is stored
        assert cli.abtest_context_for_uid("u1") is stored
        assert cli.abtest_context_for("u1", {"country": "US"}) is stored


# ---------------------------------------------------------------------------
# S7: no-user uid keeps the no-RPC shortcut; None normalises to "".
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("uid", ["", "0", None], ids=["empty", "zero", "none"])
@pytest.mark.parametrize("cached", [True, False], ids=["cache", "no-cache"])
async def test_s7_no_user_uid_skips_rpc(cli, ab_servicer, uid, cached):
    async def read():
        ctx = cli.abtest_context_for_uid(uid)
        assert ctx.experiment_hash_id == ("" if uid is None else uid)
        assert await cli.get_config(ctx, "ns1", "k1", "def") == "full-1"
        return ctx

    if cached:
        with abtest_context_cache():
            assert await read() is await read()
    else:
        await read()
    assert ab_servicer.calls == 0


async def test_s7_none_uid_shares_the_empty_uid_ctx(cli):
    with abtest_context_cache():
        a = cli.abtest_context_for_uid(None)
        assert a.experiment_hash_id == ""
        assert cli.abtest_context_for_uid("") is a
        assert cli.abtest_context_for(None) is a
        assert cli.abtest_context_for("", {}) is a
    with abtest_context_cache():
        b = cli.abtest_context_for(None, {"country": "US"})
        assert cli.abtest_context_for_uid("") is b
        assert cli.abtest_context_for_uid(None) is b


# ---------------------------------------------------------------------------
# S8: AbtestContextCacheMiddleware.
# ---------------------------------------------------------------------------


def _cache_app(cli, seen: dict, *, sync_handler: bool = False, **mw_kwargs):
    """Starlette app behind AbtestContextCacheMiddleware whose handler
    records what the request context holds."""
    pytest.importorskip("starlette")
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    from tipsy_ab_config.fastapi_middleware import AbtestContextCacheMiddleware

    def snapshot():
        seen["mw_ctx"] = abtest_ctx_var.get()
        seen["cache"] = _abctx_cache_var.get()
        if seen["cache"] is not None:
            seen["entries_at_handler"] = list(seen["cache"]._entries.values())

    async def handler(request):
        snapshot()
        return JSONResponse({})

    async def read_handler(request):
        snapshot()
        seen["for"] = cli.abtest_context_for("u1", {"country": "US"})
        seen["for_uid"] = cli.abtest_context_for_uid("u1")
        seen["for_uid_other"] = cli.abtest_context_for_uid("u2")
        seen["value"] = await cli.get_config(seen["for_uid"], "ns1", "k1", "")
        return JSONResponse({})

    def sync_read_handler(request):
        # Starlette runs sync endpoints in a worker thread.
        seen["thread"] = threading.current_thread()
        snapshot()
        seen["for_uid"] = cli.abtest_context_for_uid("u1")
        seen["for"] = cli.abtest_context_for("u1")
        return JSONResponse({})

    app = Starlette(
        routes=[
            Route("/u", handler),
            Route("/read", sync_read_handler if sync_handler else read_handler),
        ]
    )
    app.add_middleware(AbtestContextCacheMiddleware, **mw_kwargs)
    return app


async def _drive(app, path: str = "/u", headers: dict | None = None):
    httpx = pytest.importorskip("httpx")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get(path, headers=headers or {})
    assert r.status_code == 200


def _header_trace_id(request):
    return request.headers.get("X-Biz-Trace")


async def _async_header_trace_id(request):
    await asyncio.sleep(0)
    return request.headers.get("X-Biz-Trace")


@pytest.mark.parametrize(
    "func", [_header_trace_id, _async_header_trace_id], ids=["sync", "async"]
)
async def test_s8_middleware_installs_only_the_cache(cli, ab_servicer, func):
    seen: dict = {}
    app = _cache_app(cli, seen, trace_id_func=func)
    # X-Trace-Id is what AbtestMiddleware would pick; this one must not.
    await _drive(app, headers={"X-Biz-Trace": "trace-biz", "X-Trace-Id": "nope"})

    assert seen["cache"] is not None
    assert seen["cache"].trace_id == "trace-biz"
    # No ctx was created or stashed, and nothing was sent.
    assert seen["entries_at_handler"] == []
    assert seen["mw_ctx"] is None
    assert ab_servicer.calls == 0
    # The ContextVars are reset once the request ends.
    assert _abctx_cache_var.get() is None
    assert abtest_ctx_var.get() is None


def test_s8_middleware_takes_no_sdk_or_user_provider():
    from tipsy_ab_config.fastapi_middleware import AbtestContextCacheMiddleware

    params = inspect.signature(AbtestContextCacheMiddleware).parameters
    assert list(params) == ["app", "trace_id_func"]
    assert params["trace_id_func"].default is None


async def test_s8_handler_ctxs_come_from_the_cache(cli, ab_servicer):
    seen: dict = {}
    app = _cache_app(cli, seen, trace_id_func=_header_trace_id)
    await _drive(app, "/read", {"X-Biz-Trace": "trace-biz"})

    assert seen["entries_at_handler"] == []
    assert seen["for_uid"] is seen["for"]
    assert seen["for_uid_other"] is not seen["for"]
    assert set(map(id, seen["cache"]._entries.values())) == {
        id(seen["for"]),
        id(seen["for_uid_other"]),
    }
    assert seen["for"].trace_id == "trace-biz"
    assert seen["for_uid_other"].trace_id == "trace-biz"
    assert seen["value"] == "ab-1"
    assert [r.trace_id for r in ab_servicer.reqs] == ["trace-biz"]
    assert _abctx_cache_var.get() is None


async def test_s8_sync_handler_thread_sees_the_cache(cli):
    seen: dict = {}
    app = _cache_app(cli, seen, sync_handler=True, trace_id_func=_header_trace_id)
    await _drive(app, "/read", {"X-Biz-Trace": "trace-biz"})

    assert seen["thread"] is not threading.main_thread()
    assert seen["cache"].trace_id == "trace-biz"
    assert seen["for_uid"] is seen["for"]
    assert seen["for_uid"].trace_id == "trace-biz"
    assert list(seen["cache"]._entries.values()) == [seen["for_uid"]]
    assert _abctx_cache_var.get() is None


def _no_trace_id(request):
    return None


def _empty_trace_id(request):
    return ""


async def _async_no_trace_id(request):
    return None


@pytest.mark.parametrize(
    "mw_kwargs",
    [
        {},
        {"trace_id_func": None},
        {"trace_id_func": _no_trace_id},
        {"trace_id_func": _empty_trace_id},
        {"trace_id_func": _async_no_trace_id},
    ],
    ids=["no-func", "func-none", "returns-none", "returns-empty", "async-returns-none"],
)
async def test_s8_middleware_generates_trace_id(cli, caplog, mw_kwargs):
    seen: dict = {}
    app = _cache_app(cli, seen, **mw_kwargs)
    with caplog.at_level(logging.WARNING, logger="tipsy_ab_config.middleware"):
        await _drive(app, "/read", {"X-Trace-Id": "trace-header"})
        first = seen["cache"].trace_id
        await _drive(app, "/read", {"X-Trace-Id": "trace-header"})

    assert uuid.UUID(first).version == 4
    assert uuid.UUID(seen["cache"].trace_id).version == 4
    # A new cache, and a new id, per request.
    assert seen["cache"].trace_id != first
    assert seen["for_uid"].trace_id == seen["cache"].trace_id
    assert not [r for r in caplog.records if "trace_id_func" in r.getMessage()]


def _raising_trace_id(request):
    raise RuntimeError("trace source down")


async def _async_raising_trace_id(request):
    raise RuntimeError("trace source down")


@pytest.mark.parametrize(
    "func", [_raising_trace_id, _async_raising_trace_id], ids=["sync", "async"]
)
async def test_s8_trace_id_func_error_warns_and_generates(cli, caplog, func):
    seen: dict = {}
    app = _cache_app(cli, seen, trace_id_func=func)
    with caplog.at_level(logging.WARNING, logger="tipsy_ab_config.middleware"):
        await _drive(app, "/read")  # _drive asserts the request still got 200

    assert uuid.UUID(seen["cache"].trace_id).version == 4
    assert seen["for_uid"].trace_id == seen["cache"].trace_id
    warnings = [r for r in caplog.records if "trace_id_func raised" in r.getMessage()]
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert warnings[0].exc_info[0] is RuntimeError
    assert _abctx_cache_var.get() is None


async def test_s8_middleware_reuses_existing_cache(cli):
    seen: dict = {}
    app = _cache_app(cli, seen, trace_id_func=_header_trace_id)
    with abtest_context_cache(trace_id="trace-outer") as outer:
        pre = cli.abtest_context_for("u1", {"country": "US"})
        await _drive(app, "/read", {"X-Biz-Trace": "trace-biz"})
        # Still installed after the request: the middleware didn't own it.
        assert _abctx_cache_var.get() is outer
        assert cli.abtest_context_for_uid("u2") is seen["for_uid_other"]

    assert seen["cache"] is outer
    assert seen["entries_at_handler"] == [pre]
    assert seen["for"] is pre
    assert seen["for_uid"] is pre
    assert seen["for_uid_other"].trace_id == "trace-outer"
    assert _abctx_cache_var.get() is None


async def test_s8_middleware_resets_cache_when_handler_raises(cli):
    pytest.importorskip("starlette")
    from tipsy_ab_config.fastapi_middleware import AbtestContextCacheMiddleware

    seen: dict = {}

    async def failing_app(scope, receive, send):
        seen["cache"] = _abctx_cache_var.get()
        raise RuntimeError("handler down")

    mw = AbtestContextCacheMiddleware(failing_app, trace_id_func=lambda r: "trace-x")
    scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
    with pytest.raises(RuntimeError, match="handler down"):
        await mw(scope, None, None)
    assert seen["cache"].trace_id == "trace-x"
    assert _abctx_cache_var.get() is None


async def test_s8_middleware_passes_non_http_scopes_through():
    from tipsy_ab_config.fastapi_middleware import AbtestContextCacheMiddleware

    seen: dict = {}

    async def inner(scope, receive, send):
        seen["scope"] = scope
        seen["cache"] = _abctx_cache_var.get()

    def must_not_run(request):  # pragma: no cover
        raise AssertionError("trace_id_func called for a non-http scope")

    mw = AbtestContextCacheMiddleware(inner, trace_id_func=must_not_run)
    scope = {"type": "lifespan"}
    await mw(scope, None, None)
    assert seen == {"scope": scope, "cache": None}
