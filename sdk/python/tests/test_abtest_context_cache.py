"""Request-scoped AbtestContextCache tests (abtest-context-cache design).

Scenario ids (S1…S17) refer to the design's ``## 场景`` list. RPC counts and
the attrs each ``GetExperimentResult`` carried come from the in-process
``FakeAbtestServicer``.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import types
import uuid

import pytest

from tipsy_ab_config import (
    AbtestContextCache,
    Config,
    abtest_context_cache,
    abtest_ctx_var,
    init,
)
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


def _wire_attrs(req) -> dict:
    """Decode a GetExperimentResultRequest's user_attrs to plain Python."""
    return {k: getattr(v, v.WhichOneof("v")) for k, v in req.user_attrs.items()}


class _Color(enum.IntEnum):
    RED = 1


# ---------------------------------------------------------------------------
# S1: same uid + attrs ⇒ same ctx, one RPC for two keys of one ns.
# ---------------------------------------------------------------------------


async def test_s1_same_uid_and_attrs_share_ctx_and_rpc(cli, ab_servicer):
    with abtest_context_cache():
        a = cli.abtest_context_for("u1", {"country": "US"})
        b = cli.abtest_context_for("u1", {"country": "US"})
        assert a is b
        assert await cli.get_config(a, "ns1", "k1", "") == "ab-1"
        assert await cli.get_config(b, "ns1", "k2", "") == "ab-2"
    assert ab_servicer.calls_by_ns.get("ns1", 0) == 1


# ---------------------------------------------------------------------------
# S2: different attrs ⇒ separate ctxs and RPCs, each with its own attrs.
# ---------------------------------------------------------------------------


async def test_s2_different_attrs_get_separate_ctxs(cli, ab_servicer):
    attrs_a = {"country": "US"}
    attrs_b = {"country": "JP"}
    with abtest_context_cache():
        got = []
        for attrs in (attrs_a, attrs_b, attrs_a, attrs_b):
            ctx = cli.abtest_context_for("u1", attrs)
            assert await cli.get_config(ctx, "ns1", "k1", "") == "ab-1"
            got.append(ctx)
    assert got[0] is got[2]
    assert got[1] is got[3]
    assert got[0] is not got[1]
    assert ab_servicer.calls_by_ns.get("ns1", 0) == 2
    assert [_wire_attrs(r) for r in ab_servicer.reqs] == [attrs_a, attrs_b]


# ---------------------------------------------------------------------------
# S3 / S4: wire-equivalence of attrs (table driven).
# ---------------------------------------------------------------------------


_EQUIVALENT = [
    pytest.param(None, {}, id="none-vs-empty"),
    pytest.param({}, None, id="empty-vs-none"),
    pytest.param({"a": 1, "b": "x"}, {"b": "x", "a": 1}, id="key-order"),
    pytest.param(
        {"a": 1, "b": 0.5, "c": True, "d": "s"},
        {"d": "s", "c": True, "b": 0.5, "a": 1},
        id="key-order-all-types",
    ),
    pytest.param({"a": 1}, {"a": 1, "l": [1, 2]}, id="extra-list-dropped"),
    pytest.param({"a": 1}, {"a": 1, "m": {"x": 1}}, id="extra-dict-dropped"),
    pytest.param({"a": 1}, {"a": 1, "n": None}, id="extra-none-dropped"),
    pytest.param({}, {"o": object()}, id="only-unsupported-vs-empty"),
    pytest.param(None, {"l": []}, id="only-unsupported-vs-none"),
    pytest.param({"a": 1}, {"a": _Color.RED}, id="int-vs-intenum"),
    pytest.param({"a": 0.5}, {"a": 0.5}, id="float-equal"),
    pytest.param({"a": float("nan")}, {"a": float("nan")}, id="nan-same-bits"),
    pytest.param(
        {"a": 1}, types.MappingProxyType({"a": 1}), id="dict-vs-mappingproxy"
    ),
    # Anything the AbtestContext constructor accepts via dict() keys the same.
    pytest.param({"a": 1}, [("a", 1)], id="dict-vs-pairs"),
]


@pytest.mark.parametrize("attrs1, attrs2", _EQUIVALENT)
async def test_s3_wire_equivalent_attrs_share_ctx(cli, attrs1, attrs2):
    with abtest_context_cache():
        a = cli.abtest_context_for("u1", attrs1)
        b = cli.abtest_context_for("u1", attrs2)
        assert a is b


_NOT_EQUIVALENT = [
    # Same key, value 1 / 1.0 / "1" / True: pairwise different on the wire.
    pytest.param({"a": 1}, {"a": 1.0}, id="int-vs-float"),
    pytest.param({"a": 1}, {"a": "1"}, id="int-vs-str"),
    pytest.param({"a": 1}, {"a": True}, id="int-vs-bool"),
    pytest.param({"a": 1.0}, {"a": "1"}, id="float-vs-str"),
    pytest.param({"a": 1.0}, {"a": True}, id="float-vs-bool"),
    pytest.param({"a": "1"}, {"a": True}, id="str-vs-bool"),
    pytest.param({"a": 0}, {"a": False}, id="zero-vs-false"),
    # Key sets differ / same key different value.
    pytest.param({}, {"a": "x"}, id="empty-vs-one"),
    pytest.param({"a": 1}, {"a": 1, "b": 2}, id="extra-key"),
    pytest.param({"a": 1}, {"b": 1}, id="different-key"),
    pytest.param({"a": 1}, {"a": 2}, id="different-int"),
    pytest.param({"a": "x"}, {"a": "y"}, id="different-str"),
    pytest.param({"a": 0.5}, {"a": 0.25}, id="different-float"),
    # N-3: names / string values containing separator-like characters must
    # not collide with a differently split map.
    pytest.param({"a,b": "c"}, {"a": "b,c"}, id="sep-comma"),
    pytest.param({"a=b": "c"}, {"a": "b=c"}, id="sep-equals"),
    pytest.param({"a\x00b": "c"}, {"a": "b\x00c"}, id="sep-nul"),
    pytest.param({"a:b": "c"}, {"a": "b:c"}, id="sep-colon"),
    pytest.param({"a|b": "c"}, {"a": "b|c"}, id="sep-pipe"),
    pytest.param({"a": "x,b=y"}, {"a": "x", "b": "y"}, id="sep-two-entries"),
    pytest.param({"a": "x\x00b\x00y"}, {"a": "x", "b": "y"}, id="sep-nul-entries"),
    pytest.param({"a": "i1"}, {"a": 1}, id="str-looks-like-tagged-int"),
    pytest.param({"a": "('a', 'i', 1)"}, {"a": 1}, id="str-looks-like-tuple"),
]


@pytest.mark.parametrize("attrs1, attrs2", _NOT_EQUIVALENT)
async def test_s4_wire_different_attrs_get_different_ctxs(cli, attrs1, attrs2):
    with abtest_context_cache():
        a = cli.abtest_context_for("u1", attrs1)
        b = cli.abtest_context_for("u1", attrs2)
        assert a is not b
        # Each keeps its own entry.
        assert cli.abtest_context_for("u1", attrs1) is a
        assert cli.abtest_context_for("u1", attrs2) is b


async def test_key_computation_does_not_log_unsupported_types(cli, caplog):
    with caplog.at_level(logging.DEBUG, logger="tipsy_ab_config"), abtest_context_cache():
        cli.abtest_context_for("u1", {"a": 1, "l": [1]})
    assert not [r for r in caplog.records if "unsupported" in r.getMessage()]


# ---------------------------------------------------------------------------
# S5 + N-4: uid is part of the key; None normalises to "".
# ---------------------------------------------------------------------------


async def test_s5_different_uid_gets_different_ctx(cli):
    with abtest_context_cache():
        a = cli.abtest_context_for("u1", {"country": "US"})
        b = cli.abtest_context_for("u2", {"country": "US"})
        assert a is not b
        assert (a.experiment_hash_id, b.experiment_hash_id) == ("u1", "u2")


async def test_none_uid_normalises_to_empty(cli, ab_servicer):
    with abtest_context_cache():
        a = cli.abtest_context_for(None, None)
        b = cli.abtest_context_for("", {})
        assert a is b
        assert a.experiment_hash_id == ""
        assert await cli.get_config(a, "ns1", "k1", "") == "full-1"
    assert ab_servicer.calls == 0


# ---------------------------------------------------------------------------
# S6: no cache installed ⇒ a fresh ctx per call, same as new_abtest_context.
# ---------------------------------------------------------------------------


async def test_s6_no_cache_creates_fresh_ctx_each_call(cli, ab_servicer):
    assert _abctx_cache_var.get() is None
    a = cli.abtest_context_for("u1", {"country": "US"})
    b = cli.abtest_context_for("u1", {"country": "US"})
    assert a is not b
    assert a.trace_id != b.trace_id
    manual = cli.new_abtest_context("u1", {"country": "US"})
    for ctx in (a, b, manual):
        assert ctx.experiment_hash_id == "u1"
        assert ctx.user_attrs == {"country": "US"}
        assert await cli.get_config(ctx, "ns1", "k1", "") == "ab-1"
    # One RPC per ctx: nothing shared without a cache.
    assert ab_servicer.calls_by_ns.get("ns1", 0) == 3


# ---------------------------------------------------------------------------
# S7: concurrent first access from many asyncio tasks ⇒ one ctx, one RPC.
# ---------------------------------------------------------------------------


async def test_s7_concurrent_tasks_share_ctx_and_rpc(cli, ab_servicer):
    ab_servicer.delay = 0.05  # keep the RPC in flight while tasks pile up

    async def reader(key: str):
        await asyncio.sleep(0)  # let every task start before the first lookup
        ctx = cli.abtest_context_for("u1", {"country": "US"})
        return ctx, await cli.get_config(ctx, "ns1", key, "")

    with abtest_context_cache():
        results = await asyncio.gather(
            *(asyncio.create_task(reader("k1" if i % 2 else "k2")) for i in range(10))
        )
    ctxs = {id(ctx) for ctx, _ in results}
    assert len(ctxs) == 1
    assert {v for _, v in results} == {"ab-1", "ab-2"}
    assert ab_servicer.calls_by_ns.get("ns1", 0) == 1


# ---------------------------------------------------------------------------
# S9: every ctx from one cache shares the cache's trace_id.
# ---------------------------------------------------------------------------


async def test_s9_given_trace_id_is_shared(cli, ab_servicer):
    with abtest_context_cache(trace_id="trace-T") as cache:
        assert isinstance(cache, AbtestContextCache)
        assert cache.trace_id == "trace-T"
        a = cli.abtest_context_for("u1", {"country": "US"})
        b = cli.abtest_context_for("u2", {"country": "JP"})
        assert a.trace_id == b.trace_id == "trace-T"
        await cli.get_config(a, "ns1", "k1", "")
        await cli.get_config(b, "ns1", "k1", "")
    assert [r.trace_id for r in ab_servicer.reqs] == ["trace-T", "trace-T"]


@pytest.mark.parametrize("trace_id", [None, ""])
async def test_s9_generated_trace_id_is_shared(cli, trace_id):
    with abtest_context_cache(trace_id=trace_id) as cache:
        assert uuid.UUID(cache.trace_id).version == 4
        a = cli.abtest_context_for("u1", {"country": "US"})
        b = cli.abtest_context_for("u1", {"country": "JP"})
        assert a.trace_id == b.trace_id == cache.trace_id


# ---------------------------------------------------------------------------
# Install / uninstall (S12 covers the nested case below).
# ---------------------------------------------------------------------------


async def test_cache_scope_resets_on_exit():
    assert _abctx_cache_var.get() is None
    with abtest_context_cache() as cache:
        assert _abctx_cache_var.get() is cache
    assert _abctx_cache_var.get() is None
    async with abtest_context_cache() as cache:
        assert _abctx_cache_var.get() is cache
    assert _abctx_cache_var.get() is None


async def test_cache_scope_resets_on_exception():
    with pytest.raises(RuntimeError), abtest_context_cache():
        raise RuntimeError("boom")
    assert _abctx_cache_var.get() is None


# ---------------------------------------------------------------------------
# S10 + N-1 + N-2: AbtestMiddleware.
# ---------------------------------------------------------------------------


def _middleware_app(cli, user_provider, seen: dict, other_attrs=None):
    """Starlette app whose handler records what the request context holds."""
    pytest.importorskip("starlette")
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    from tipsy_ab_config.fastapi_middleware import AbtestMiddleware

    async def handler(request):
        seen["mw_ctx"] = abtest_ctx_var.get()
        seen["cache"] = _abctx_cache_var.get()
        seen["entries_at_handler"] = list(seen["cache"]._entries.values())
        uid = request.headers.get("X-User-Id", "")
        seen["for_same"] = cli.abtest_context_for(uid, {"country": "US"})
        seen["for_other"] = cli.abtest_context_for(uid, other_attrs or {"country": "JP"})
        seen["value"] = await cli.get_config(None, "ns1", "k1", "")
        return JSONResponse({})

    app = Starlette(routes=[Route("/u", handler)])
    app.add_middleware(AbtestMiddleware, sdk=cli, user_provider=user_provider)
    return app


async def _drive(app, headers: dict):
    httpx = pytest.importorskip("httpx")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/u", headers=headers)
    assert r.status_code == 200


async def _us_provider(request):
    return request.headers.get("X-User-Id", ""), {"country": "US"}


async def test_s10_middleware_provider_ok(cli, ab_servicer):
    seen: dict = {}
    app = _middleware_app(cli, _us_provider, seen)
    await _drive(app, {"X-User-Id": "u1", "X-Trace-Id": "trace-mw"})

    mw_ctx = seen["mw_ctx"]
    assert seen["cache"] is not None
    assert seen["cache"].trace_id == "trace-mw"
    assert seen["for_same"] is mw_ctx
    assert seen["for_other"] is not mw_ctx
    assert seen["for_other"].trace_id == mw_ctx.trace_id == "trace-mw"
    assert seen["value"] == "ab-1"
    # The cache is removed when the request ends.
    assert _abctx_cache_var.get() is None
    assert abtest_ctx_var.get() is None


async def _raising_provider(request):
    raise RuntimeError("provider down")


@pytest.mark.parametrize(
    "provider", [None, _raising_provider], ids=["no-provider", "provider-raises"]
)
async def test_s10_middleware_empty_ctx_not_cached(cli, ab_servicer, provider):
    seen: dict = {}
    app = _middleware_app(cli, provider, seen)
    await _drive(app, {"X-Trace-Id": "trace-mw"})

    mw_ctx = seen["mw_ctx"]
    assert seen["cache"] is not None
    assert seen["cache"].trace_id == "trace-mw"
    assert mw_ctx.experiment_hash_id == ""
    assert mw_ctx.trace_id == "trace-mw"
    # The empty ctx is not in the cache, under any key: nothing was cached
    # before the handler ran, and it isn't among the entries afterwards.
    assert seen["entries_at_handler"] == []
    assert all(c is not mw_ctx for c in seen["cache"]._entries.values())
    assert seen["for_same"] is not mw_ctx
    assert seen["for_same"].trace_id == "trace-mw"
    assert seen["value"] == "full-1"
    assert ab_servicer.calls == 0
    assert _abctx_cache_var.get() is None


async def test_n1_middleware_reuses_existing_cache(cli):
    """N-1: a cache already on the context wins over the header trace id."""
    seen: dict = {}
    app = _middleware_app(cli, _us_provider, seen, other_attrs={"country": "FR"})
    with abtest_context_cache(trace_id="trace-outer") as outer:
        pre = cli.abtest_context_for("u1", {"country": "US"})
        await _drive(app, {"X-User-Id": "u1", "X-Trace-Id": "trace-header"})
        # Still installed after the request: the middleware didn't own it.
        assert _abctx_cache_var.get() is outer
        assert cli.abtest_context_for("u1", {"country": "FR"}) is seen["for_other"]

    assert seen["cache"] is outer
    assert seen["mw_ctx"] is pre
    assert seen["mw_ctx"].trace_id == "trace-outer"
    assert seen["for_other"].trace_id == "trace-outer"


async def test_n1_middleware_existing_cache_new_entry_uses_cache_trace_id(cli):
    """N-1: with an outer cache but no matching entry, the middleware's ctx is
    created in that cache and carries the cache's trace id, not the header's."""
    seen: dict = {}
    app = _middleware_app(cli, _us_provider, seen)
    with abtest_context_cache(trace_id="trace-outer") as outer:
        await _drive(app, {"X-User-Id": "u1", "X-Trace-Id": "trace-header"})
        assert cli.abtest_context_for("u1", {"country": "US"}) is seen["mw_ctx"]
    assert seen["cache"] is outer
    assert seen["mw_ctx"].trace_id == "trace-outer"
    assert seen["for_other"].trace_id == "trace-outer"


async def test_middleware_prefetch_uses_cached_ctx(
    cfg_servicer, ab_servicer, running_servers
):
    """Prefetch whitelist still warms the default ns on the cached ctx."""
    pytest.importorskip("starlette")
    httpx = pytest.importorskip("httpx")
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    from tipsy_ab_config.fastapi_middleware import AbtestMiddleware

    cfg_addr, ab_addr = running_servers
    cfg_servicer.set_pull_snapshot(
        make_snapshot("ns1", 1, 1, {"k1": (1, {1: "full-1", 2: "ab-1"})})
    )
    ab_servicer.set_response("ns1", make_per_group_result({"k1": 2}))
    cfg = _config(cfg_addr, ab_addr)
    cfg.default_namespace = "ns1"
    c = await init(cfg)
    seen: dict = {}

    async def handler(request):
        ctx = c.abtest_context_for("u1", {"country": "US"})
        seen["same"] = ctx is abtest_ctx_var.get()
        seen["value"] = await c.get_config(ctx, "ns1", "k1", "")
        return JSONResponse({})

    app = Starlette(routes=[Route("/feed", handler)])
    app.add_middleware(
        AbtestMiddleware, sdk=c, user_provider=_us_provider, prefetch_paths=["/feed"]
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as h:
            r = await h.get("/feed", headers={"X-User-Id": "u1"})
        assert r.status_code == 200
        assert seen == {"same": True, "value": "ab-1"}
        assert ab_servicer.calls_by_ns.get("ns1", 0) == 1
    finally:
        await c.aclose()


# ---------------------------------------------------------------------------
# S10 (abtest_scope entry, normal case only — N-2).
# ---------------------------------------------------------------------------


async def test_s10_abtest_scope_ctx_is_cache_entry(cli):
    async with cli.abtest_scope("u1", {"country": "US"}, trace_id="trace-S") as sctx:
        assert abtest_ctx_var.get() is sctx
        assert cli.abtest_context_for("u1", {"country": "US"}) is sctx
        other = cli.abtest_context_for("u1", {"country": "JP"})
        assert other is not sctx
        assert other.trace_id == sctx.trace_id == "trace-S"
    assert abtest_ctx_var.get() is None
    assert _abctx_cache_var.get() is None


# ---------------------------------------------------------------------------
# S11: caller mutating its attrs dict after For.
# ---------------------------------------------------------------------------


async def test_s11_mutating_attrs_after_for(cli, ab_servicer):
    attrs = {"country": "US"}
    with abtest_context_cache():
        first = cli.abtest_context_for("u1", attrs)
        attrs["country"] = "JP"
        await cli.get_config(first, "ns1", "k1", "")
        assert first.user_attrs == {"country": "US"}
        second = cli.abtest_context_for("u1", attrs)
        assert second is not first
        await cli.get_config(second, "ns1", "k1", "")
    assert [_wire_attrs(r) for r in ab_servicer.reqs] == [
        {"country": "US"},
        {"country": "JP"},
    ]


# ---------------------------------------------------------------------------
# S12: installing again on a context that already has a cache reuses it.
# ---------------------------------------------------------------------------


async def test_s12_nested_install_reuses_cache(cli):
    with abtest_context_cache(trace_id="trace-1") as c1:
        pre = cli.abtest_context_for("u1", {"country": "US"})
        with abtest_context_cache(trace_id="trace-2") as c2:
            assert c2 is c1
            assert c2.trace_id == "trace-1"
            assert cli.abtest_context_for("u1", {"country": "US"}) is pre
            assert cli.abtest_context_for("u1", {"country": "JP"}).trace_id == "trace-1"
        # Inner exit doesn't uninstall the outer cache.
        assert _abctx_cache_var.get() is c1
        async with abtest_context_cache(trace_id="trace-3") as c3:
            assert c3 is c1
        assert _abctx_cache_var.get() is c1
    assert _abctx_cache_var.get() is None


async def test_s12_child_task_shares_cache(cli):
    """asyncio child tasks copy the context ⇒ they see the same cache."""
    with abtest_context_cache() as cache:
        pre = cli.abtest_context_for("u1", {"country": "US"})

        async def child():
            with abtest_context_cache(trace_id="ignored") as inner:
                return inner, cli.abtest_context_for("u1", {"country": "US"})

        inner, ctx = await asyncio.create_task(child())
        assert inner is cache
        assert ctx is pre


# ---------------------------------------------------------------------------
# S13: two client instances on one request keep their own ctxs.
# ---------------------------------------------------------------------------


async def test_s13_clients_get_their_own_ctx(cli, ab_servicer, running_servers):
    cfg_addr, ab_addr = running_servers
    other = await init(_config(cfg_addr, ab_addr))
    try:
        with abtest_context_cache():
            a = cli.abtest_context_for("u1", {"country": "US"})
            b = other.abtest_context_for("u1", {"country": "US"})
            assert a is not b
            assert a._owner is cli and b._owner is other
            assert cli.abtest_context_for("u1", {"country": "US"}) is a
            assert other.abtest_context_for("u1", {"country": "US"}) is b
            assert await cli.get_config(a, "ns1", "k1", "") == "ab-1"
            assert await other.get_config(b, "ns1", "k1", "") == "ab-1"
        assert ab_servicer.calls_by_ns.get("ns1", 0) == 2
    finally:
        await other.aclose()


# ---------------------------------------------------------------------------
# S14: no-user uid through the cache keeps the no-RPC shortcut.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("uid", ["", "0"])
async def test_s14_no_user_uid_skips_rpc(cli, ab_servicer, uid):
    with abtest_context_cache():
        ctx = cli.abtest_context_for(uid, {"country": "US"})
        assert ctx is cli.abtest_context_for(uid, {"country": "US"})
        assert await cli.get_config(ctx, "ns1", "k1", "def") == "full-1"
    assert ab_servicer.calls == 0


# ---------------------------------------------------------------------------
# S17: abtest_scope installs its own cache, shadowing the outer one.
# ---------------------------------------------------------------------------


async def test_s17_abtest_scope_shadows_outer_cache(cli, ab_servicer):
    attrs = {"country": "US"}
    with abtest_context_cache(trace_id="trace-outer") as outer:
        pre = cli.abtest_context_for("u1", attrs)
        assert await cli.get_config(pre, "ns1", "k1", "") == "ab-1"
        assert ab_servicer.calls_by_ns.get("ns1", 0) == 1

        async with cli.abtest_scope("u1", attrs, trace_id="trace-T") as sctx:
            inner = _abctx_cache_var.get()
            assert inner is not None and inner is not outer
            assert inner.trace_id == "trace-T"
            assert sctx is not pre
            assert sctx.trace_id == "trace-T"
            assert cli.abtest_context_for("u1", attrs) is sctx
            # Reads inside don't reuse the outer cache's ctx (or its memo).
            assert await cli.get_config(None, "ns1", "k1", "") == "ab-1"
            assert ab_servicer.calls_by_ns.get("ns1", 0) == 2
            assert ab_servicer.reqs[-1].trace_id == "trace-T"

        assert _abctx_cache_var.get() is outer
        assert abtest_ctx_var.get() is None
        assert cli.abtest_context_for("u1", attrs) is pre


async def test_s17_abtest_scope_generates_trace_id_and_fresh_ctx(cli):
    with abtest_context_cache(trace_id="trace-outer"):
        async with cli.abtest_scope("u1", {"country": "US"}) as first:
            assert uuid.UUID(first.trace_id).version == 4
        async with cli.abtest_scope("u1", {"country": "US"}) as second:
            assert uuid.UUID(second.trace_id).version == 4
    assert first is not second
    assert first.trace_id != second.trace_id
    assert first.trace_id != "trace-outer"
