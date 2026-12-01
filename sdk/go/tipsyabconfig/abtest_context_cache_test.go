package tipsyabconfig

// Tests for the request-scoped AbtestContext cache (WithAbtestContextCache /
// WithAbtestContextCacheTraceID / Client.AbtestContextFor). Scenario ids (S1…)
// refer to the abtest-context-cache design. RPC counts and the user_attrs of
// each RPC come from the in-process fake AbtestService (harness_test.go).

import (
	"context"
	"errors"
	"math"
	"sync"
	"testing"
	"time"
)

// abctxCacheNamespaces are the two subscribed namespaces of the cache harness;
// both carry the noUserSnapshot keys (k1 full1/ab1, k2 full2/ab2) and an armed
// experiment response, so "ab*" proves a real RPC result and "full*" a
// degraded / skipped one.
var abctxCacheNamespaces = []string{"ns1", "ns2"}

// newAbctxCacheHarness builds a harness + Client for the cache tests. mutate
// (optional) adjusts the Config before Init.
func newAbctxCacheHarness(t *testing.T, mutate func(*Config)) (*testHarness, *Client) {
	t.Helper()
	keys, flatKv := noUserSnapshot()
	h := newHarness(t)
	for _, ns := range abctxCacheNamespaces {
		h.cfgServer.SetPullSnapshot(makeSnapshot(ns, 1, 1, keys))
		h.abServer.SetResponse(ns, perGroupResponse(flatKv))
	}
	cfg := h.baseConfig(abctxCacheNamespaces)
	if mutate != nil {
		mutate(&cfg)
	}
	return h, initClient(t, cfg)
}

// mustGetConfig is GetConfig that fails the test on error.
func mustGetConfig(t *testing.T, cli *Client, ctx context.Context, abctx *AbtestContext, ns, key string) string {
	t.Helper()
	v, err := cli.GetConfig(ctx, abctx, ns, key, "def")
	if err != nil {
		t.Fatalf("GetConfig(%s/%s): %v", ns, key, err)
	}
	return v
}

// S1: same uid + same attrs ⇒ the same abctx; two dynamic keys of one ns ⇒ 1 RPC.
func TestAbtestContextFor_SameUIDAndAttrs_SameAbctxOneRPC(t *testing.T) {
	h, cli := newAbctxCacheHarness(t, nil)
	ctx := WithAbtestContextCache(context.Background())

	a := cli.AbtestContextFor(ctx, "u1", map[string]any{"country": "US"})
	b := cli.AbtestContextFor(ctx, "u1", map[string]any{"country": "US"})
	if a != b {
		t.Fatal("same uid + attrs must return the same AbtestContext")
	}
	if v := mustGetConfig(t, cli, ctx, a, "ns1", "k1"); v != "ab1" {
		t.Fatalf("k1 = %q, want ab1", v)
	}
	if v := mustGetConfig(t, cli, ctx, b, "ns1", "k2"); v != "ab2" {
		t.Fatalf("k2 = %q, want ab2", v)
	}
	if got := h.abServer.Calls("ns1"); got != 1 {
		t.Fatalf("RPCs = %d, want 1", got)
	}
}

// S2: attrs A and B in the order A, B, A, B ⇒ A shares one abctx, B shares
// another, 2 RPCs in total, each carrying the attrs of its read point.
func TestAbtestContextFor_DifferentAttrs_SeparateAbctxEach(t *testing.T) {
	h, cli := newAbctxCacheHarness(t, nil)
	ctx := WithAbtestContextCache(context.Background())

	attrsA := map[string]any{"country": "US"}
	attrsB := map[string]any{"country": "JP"}
	var gotA, gotB []*AbtestContext
	for i, attrs := range []map[string]any{attrsA, attrsB, attrsA, attrsB} {
		abctx := cli.AbtestContextFor(ctx, "u1", attrs)
		if v := mustGetConfig(t, cli, ctx, abctx, "ns1", "k1"); v != "ab1" {
			t.Fatalf("read %d: k1 = %q, want ab1", i, v)
		}
		if i%2 == 0 {
			gotA = append(gotA, abctx)
		} else {
			gotB = append(gotB, abctx)
		}
	}
	if gotA[0] != gotA[1] {
		t.Fatal("attrs A: the two reads must share one AbtestContext")
	}
	if gotB[0] != gotB[1] {
		t.Fatal("attrs B: the two reads must share one AbtestContext")
	}
	if gotA[0] == gotB[0] {
		t.Fatal("attrs A and B must get different AbtestContexts")
	}
	reqs := h.abServer.Requests()
	if len(reqs) != 2 {
		t.Fatalf("RPCs = %d, want 2", len(reqs))
	}
	for i, want := range []string{"US", "JP"} {
		ua := reqs[i].GetUserAttrs()
		if len(ua) != 1 || ua["country"].GetS() != want {
			t.Fatalf("RPC %d user_attrs = %v, want {country: %s}", i, ua, want)
		}
	}
}

// S3: attrs equivalent on the wire ⇒ the same abctx.
func TestAbtestContextFor_WireEquivalentAttrs_SameAbctx(t *testing.T) {
	cli := newClientForMiddleware(t)
	cases := []struct {
		name string
		x, y map[string]any
	}{
		{"nil vs empty map", nil, map[string]any{}},
		{"int vs int32", map[string]any{"n": 7}, map[string]any{"n": int32(7)}},
		{"int vs int64", map[string]any{"n": 7}, map[string]any{"n": int64(7)}},
		{"int32 vs int64", map[string]any{"n": int32(-7)}, map[string]any{"n": int64(-7)}},
		{"float32 vs float64", map[string]any{"f": float32(0.5)}, map[string]any{"f": float64(0.5)}},
		{"key order", map[string]any{"a": 1, "b": "x", "c": true}, map[string]any{"c": true, "b": "x", "a": 1}},
		{"extra unsupported key", map[string]any{"a": 1, "tags": []string{"x"}}, map[string]any{"a": 1}},
		{"only unsupported key vs nil", map[string]any{"tags": []string{"x"}, "m": map[string]any{}}, nil},
		{"mixed", map[string]any{"n": int32(3), "f": float32(0.25), "s": "x", "b": true},
			map[string]any{"n": int64(3), "f": 0.25, "s": "x", "b": true}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			ctx := WithAbtestContextCache(context.Background())
			a := cli.AbtestContextFor(ctx, "u1", tc.x)
			b := cli.AbtestContextFor(ctx, "u1", tc.y)
			if a != b {
				t.Fatalf("wire-equivalent attrs %v / %v must share one AbtestContext", tc.x, tc.y)
			}
		})
	}
}

// S4 (+ N-3): attrs not equivalent on the wire ⇒ different abctxs, including
// names / string values containing separator-like bytes.
func TestAbtestContextFor_NonEquivalentAttrs_DifferentAbctx(t *testing.T) {
	cli := newClientForMiddleware(t)
	cases := []struct {
		name string
		x, y map[string]any
	}{
		{"int 1 vs float 1.0", map[string]any{"v": 1}, map[string]any{"v": 1.0}},
		{"int 1 vs string 1", map[string]any{"v": 1}, map[string]any{"v": "1"}},
		{"int 1 vs bool true", map[string]any{"v": 1}, map[string]any{"v": true}},
		{"float 1.0 vs string 1", map[string]any{"v": 1.0}, map[string]any{"v": "1"}},
		{"float 1.0 vs bool true", map[string]any{"v": 1.0}, map[string]any{"v": true}},
		{"string 1 vs bool true", map[string]any{"v": "1"}, map[string]any{"v": true}},
		{"int 0 vs bool false", map[string]any{"v": 0}, map[string]any{"v": false}},
		{"bool true vs false", map[string]any{"v": true}, map[string]any{"v": false}},
		{"float32(0.1) vs float64(0.1)", map[string]any{"v": float32(0.1)}, map[string]any{"v": 0.1}},
		{"0.0 vs -0.0", map[string]any{"v": 0.0}, map[string]any{"v": math.Copysign(0, -1)}},
		{"different key", map[string]any{"a": 1}, map[string]any{"b": 1}},
		{"extra key", map[string]any{"a": 1}, map[string]any{"a": 1, "b": 2}},
		{"nil vs one key", nil, map[string]any{"a": 1}},
		{"same key, different int", map[string]any{"a": 1}, map[string]any{"a": 2}},
		{"same key, different string", map[string]any{"a": "x"}, map[string]any{"a": "y"}},
		{"same key, empty vs non-empty string", map[string]any{"a": ""}, map[string]any{"a": " "}},
		// N-3: business names / values may contain any byte; none of these may
		// collide with a differently shaped map.
		{"comma / equals in value", map[string]any{"a": "1,b=2"}, map[string]any{"a": "1", "b": "2"}},
		{"equals moved between name and value", map[string]any{"a=b": "c"}, map[string]any{"a": "b=c"}},
		{"NUL moved between name and value", map[string]any{"a\x00b": "c"}, map[string]any{"a": "b\x00c"}},
		{"NUL-joined entries in one value", map[string]any{"a": "x\x00b\x00y"}, map[string]any{"a": "x", "b": "y"}},
		{"pipe / colon in name", map[string]any{"k|v": "1"}, map[string]any{"k": "v|1"}},
		{"name prefix absorbs tag", map[string]any{"a": "s"}, map[string]any{"as": ""}},
		{"value mimics the length-prefixed encoding", map[string]any{"a": "", "b": ""}, map[string]any{"a": "\x01bs\x00"}},
		{"value mimics a fixed-width int payload", map[string]any{"a": "\x00\x00\x00\x00\x00\x00\x00\x01"}, map[string]any{"a": 1}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			ctx := WithAbtestContextCache(context.Background())
			a := cli.AbtestContextFor(ctx, "u1", tc.x)
			b := cli.AbtestContextFor(ctx, "u1", tc.y)
			if a == b {
				t.Fatalf("non-equivalent attrs %#v / %#v must get different AbtestContexts", tc.x, tc.y)
			}
		})
	}
}

// S5: different uid, same attrs ⇒ different abctxs.
func TestAbtestContextFor_DifferentUID_DifferentAbctx(t *testing.T) {
	cli := newClientForMiddleware(t)
	ctx := WithAbtestContextCache(context.Background())
	attrs := map[string]any{"country": "US"}
	a := cli.AbtestContextFor(ctx, "u1", attrs)
	b := cli.AbtestContextFor(ctx, "u2", attrs)
	if a == b {
		t.Fatal("different uids must get different AbtestContexts")
	}
	if a.ExperimentHashID() != "u1" || b.ExperimentHashID() != "u2" {
		t.Fatalf("uids = %q / %q, want u1 / u2", a.ExperimentHashID(), b.ExperimentHashID())
	}
}

// S6: no cache on ctx ⇒ a fresh abctx per call, behaving like NewAbtestContext
// (own SDK trace id, one RPC each, fetch under the caller's ctx).
func TestAbtestContextFor_NoCache_FreshAbctxEachCall(t *testing.T) {
	h, cli := newAbctxCacheHarness(t, nil)
	ctx := context.Background()
	attrs := map[string]any{"country": "US"}

	a := cli.AbtestContextFor(ctx, "u1", attrs)
	b := cli.AbtestContextFor(ctx, "u1", attrs)
	if a == nil || b == nil {
		t.Fatal("AbtestContextFor without a cache must still return an AbtestContext")
	}
	if a == b {
		t.Fatal("without a cache every call must build a fresh AbtestContext")
	}
	if !uuidV4Pattern.MatchString(a.TraceID()) || !uuidV4Pattern.MatchString(b.TraceID()) || a.TraceID() == b.TraceID() {
		t.Fatalf("trace ids = %q / %q, want two distinct SDK-generated UUIDs", a.TraceID(), b.TraceID())
	}
	for _, abctx := range []*AbtestContext{a, b} {
		if v := mustGetConfig(t, cli, ctx, abctx, "ns1", "k1"); v != "ab1" {
			t.Fatalf("k1 = %q, want ab1", v)
		}
	}
	if got := h.abServer.Calls("ns1"); got != 2 {
		t.Fatalf("RPCs = %d, want 2 (one per fresh AbtestContext)", got)
	}

	// Like NewAbtestContext, the fetch runs under the caller's ctx: a dead
	// caller ctx degrades the read to full release.
	dead, cancel := context.WithCancel(context.Background())
	cancel()
	c := cli.AbtestContextFor(dead, "u1", attrs)
	if v := mustGetConfig(t, cli, context.Background(), c, "ns1", "k1"); v != "full1" {
		t.Fatalf("fetch under a cancelled caller ctx: k1 = %q, want full1", v)
	}
}

// S7: concurrent first calls with the same uid + attrs ⇒ one abctx, 1 RPC.
// Meant to run under -race (make test).
func TestAbtestContextFor_ConcurrentFirstAccess_OneAbctxOneRPC(t *testing.T) {
	h, cli := newAbctxCacheHarness(t, nil)
	h.abServer.SetDelay(50 * time.Millisecond) // keep the RPC in flight while the others arrive
	ctx := WithAbtestContextCache(context.Background())

	const n = 32
	got := make([]*AbtestContext, n)
	vals := make([]string, n)
	errs := make([]error, n)
	start := make(chan struct{})
	var wg sync.WaitGroup
	for i := 0; i < n; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			<-start
			got[i] = cli.AbtestContextFor(ctx, "u1", map[string]any{"country": "US", "level": 3})
			vals[i], errs[i] = cli.GetConfig(ctx, got[i], "ns1", "k1", "def")
		}(i)
	}
	close(start)
	wg.Wait()

	for i := 0; i < n; i++ {
		if errs[i] != nil || vals[i] != "ab1" {
			t.Fatalf("goroutine %d: GetConfig = (%q, %v), want (ab1, nil)", i, vals[i], errs[i])
		}
		if got[i] != got[0] {
			t.Fatalf("goroutine %d got a different AbtestContext", i)
		}
	}
	if calls := h.abServer.Calls("ns1"); calls != 1 {
		t.Fatalf("RPCs = %d, want 1", calls)
	}
}

// S8 (first half): the first read point waits on a dead ctx ⇒ that read
// returns the ctx error, the RPC carries on, and a later read with a live ctx
// gets the real result without another RPC.
func TestAbtestContextFor_DeadWaitCtx_RPCCarriesOn(t *testing.T) {
	cases := []struct {
		name    string
		waitCtx func() (context.Context, context.CancelFunc)
		wantErr error
	}{
		{"cancelled", func() (context.Context, context.CancelFunc) {
			ctx, cancel := context.WithCancel(context.Background())
			cancel()
			return ctx, cancel
		}, context.Canceled},
		{"short deadline", func() (context.Context, context.CancelFunc) {
			return context.WithTimeout(context.Background(), 10*time.Millisecond)
		}, context.DeadlineExceeded},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			h, cli := newAbctxCacheHarness(t, func(cfg *Config) { cfg.AbtestTimeout = 3 * time.Second })
			h.abServer.SetDelay(200 * time.Millisecond)
			ctx := WithAbtestContextCache(context.Background())
			attrs := map[string]any{"country": "US"}

			waitCtx, cancel := tc.waitCtx()
			defer cancel()
			_, err := cli.GetConfig(waitCtx, cli.AbtestContextFor(ctx, "u1", attrs), "ns1", "k1", "def")
			if !errors.Is(err, tc.wantErr) {
				t.Fatalf("first read err = %v, want %v", err, tc.wantErr)
			}

			abctx := cli.AbtestContextFor(ctx, "u1", attrs)
			if v := mustGetConfig(t, cli, context.Background(), abctx, "ns1", "k1"); v != "ab1" {
				t.Fatalf("later read k1 = %q, want ab1 (the RPC must not be cancelled by the wait ctx)", v)
			}
			if got := h.abServer.Calls("ns1"); got != 1 {
				t.Fatalf("RPCs = %d, want 1", got)
			}
		})
	}
}

// S8 (last sentence): the install ctx is cancelled while the RPC is in flight
// ⇒ the RPC is not cancelled, completes within AbtestTimeout and its result is
// memoised.
func TestAbtestContextFor_InstallCtxCancelledMidRPC_RPCCompletes(t *testing.T) {
	h, cli := newAbctxCacheHarness(t, func(cfg *Config) { cfg.AbtestTimeout = 3 * time.Second })
	h.abServer.SetDelay(200 * time.Millisecond)
	installCtx, cancel := context.WithCancel(context.Background())
	defer cancel()
	ctx := WithAbtestContextCache(installCtx)

	abctx := cli.AbtestContextFor(ctx, "u1", map[string]any{"country": "US"})
	abctx.PrefetchConfigVersionFlatKvForNamespace("ns1")
	if !waitFor(t, 2*time.Second, func() bool { return h.abServer.Calls("ns1") == 1 }) {
		t.Fatal("prefetch RPC never reached the fake server")
	}
	beforeCanceled := cli.Metrics().AbtestCanceledTotal("ns1")
	cancel() // request ends while the RPC is in flight

	if v := mustGetConfig(t, cli, context.Background(), abctx, "ns1", "k1"); v != "ab1" {
		t.Fatalf("k1 = %q, want ab1 (install ctx cancel must not cancel the RPC)", v)
	}
	if v := mustGetConfig(t, cli, context.Background(), abctx, "ns1", "k2"); v != "ab2" {
		t.Fatalf("k2 = %q, want ab2 (result must be memoised)", v)
	}
	if got := h.abServer.Calls("ns1"); got != 1 {
		t.Fatalf("RPCs = %d, want 1", got)
	}
	if d := cli.Metrics().AbtestCanceledTotal("ns1") - beforeCanceled; d != 0 {
		t.Fatalf("abtestCanceled delta = %d, want 0", d)
	}
}

// S9: every abctx of one cache shares its trace id — the given one, or one
// UUID generated at install time — and so does every RPC they issue.
func TestAbtestContextFor_TraceIDSharedPerCache(t *testing.T) {
	t.Run("given", func(t *testing.T) {
		h, cli := newAbctxCacheHarness(t, nil)
		ctx := WithAbtestContextCacheTraceID(context.Background(), "trace-S9")
		a := cli.AbtestContextFor(ctx, "u1", map[string]any{"country": "US"})
		b := cli.AbtestContextFor(ctx, "u2", nil)
		if a.TraceID() != "trace-S9" || b.TraceID() != "trace-S9" {
			t.Fatalf("trace ids = %q / %q, want trace-S9", a.TraceID(), b.TraceID())
		}
		mustGetConfig(t, cli, ctx, a, "ns1", "k1")
		mustGetConfig(t, cli, ctx, b, "ns2", "k1")
		reqs := h.abServer.Requests()
		if len(reqs) != 2 {
			t.Fatalf("RPCs = %d, want 2", len(reqs))
		}
		for i, r := range reqs {
			if r.GetTraceId() != "trace-S9" {
				t.Fatalf("RPC %d trace_id = %q, want trace-S9", i, r.GetTraceId())
			}
		}
	})
	for _, tc := range []struct {
		name    string
		install func(context.Context) context.Context
	}{
		{"WithAbtestContextCache", WithAbtestContextCache},
		{"empty traceID", func(ctx context.Context) context.Context { return WithAbtestContextCacheTraceID(ctx, "") }},
	} {
		t.Run("generated/"+tc.name, func(t *testing.T) {
			cli := newClientForMiddleware(t)
			ctx := tc.install(context.Background())
			a := cli.AbtestContextFor(ctx, "u1", map[string]any{"country": "US"})
			b := cli.AbtestContextFor(ctx, "u1", map[string]any{"country": "JP"})
			if !uuidV4Pattern.MatchString(a.TraceID()) {
				t.Fatalf("trace id = %q, want an SDK-generated UUID", a.TraceID())
			}
			if a.TraceID() != b.TraceID() {
				t.Fatalf("trace ids = %q / %q, want one per cache", a.TraceID(), b.TraceID())
			}
			other := cli.AbtestContextFor(tc.install(context.Background()), "u1", nil)
			if other.TraceID() == a.TraceID() {
				t.Fatal("a second cache must generate its own trace id")
			}
		})
	}
}

// S11: changing the caller's map after AbtestContextFor does not change the
// returned abctx; the changed map maps to another abctx.
func TestAbtestContextFor_CallerMapMutation_Isolated(t *testing.T) {
	h, cli := newAbctxCacheHarness(t, nil)
	ctx := WithAbtestContextCache(context.Background())

	attrs := map[string]any{"country": "US"}
	a := cli.AbtestContextFor(ctx, "u1", attrs)
	attrs["country"] = "JP"
	attrs["vip"] = true

	mustGetConfig(t, cli, ctx, a, "ns1", "k1")
	if got := a.UserInfo().Attrs; len(got) != 1 || got["country"] != "US" {
		t.Fatalf("UserInfo().Attrs = %v, want {country: US}", got)
	}
	b := cli.AbtestContextFor(ctx, "u1", attrs)
	if b == a {
		t.Fatal("the mutated map must map to another AbtestContext")
	}
	mustGetConfig(t, cli, ctx, b, "ns1", "k1")

	reqs := h.abServer.Requests()
	if len(reqs) != 2 {
		t.Fatalf("RPCs = %d, want 2", len(reqs))
	}
	if ua := reqs[0].GetUserAttrs(); len(ua) != 1 || ua["country"].GetS() != "US" {
		t.Fatalf("first RPC user_attrs = %v, want the attrs at AbtestContextFor time {country: US}", ua)
	}
	if ua := reqs[1].GetUserAttrs(); len(ua) != 2 || ua["country"].GetS() != "JP" || !ua["vip"].GetB() {
		t.Fatalf("second RPC user_attrs = %v, want {country: JP, vip: true}", ua)
	}
}

// S12: installing again on a ctx that already has a cache keeps the existing
// cache (entries still found) and ignores the second trace id.
func TestWithAbtestContextCache_ReinstallKeepsExistingCache(t *testing.T) {
	cli := newClientForMiddleware(t)
	attrs := map[string]any{"country": "US"}
	ctx1 := WithAbtestContextCacheTraceID(context.Background(), "trace-first")
	a := cli.AbtestContextFor(ctx1, "u1", attrs)

	ctx2 := WithAbtestContextCacheTraceID(ctx1, "trace-second")
	if ctx2 != ctx1 {
		t.Fatal("installing on a ctx that already has a cache must return that ctx unchanged")
	}
	if got := cli.AbtestContextFor(ctx2, "u1", attrs); got != a {
		t.Fatal("the existing cache entry must still be found")
	}
	if b := cli.AbtestContextFor(ctx2, "u1", map[string]any{"country": "JP"}); b.TraceID() != "trace-first" {
		t.Fatalf("new entry trace id = %q, want trace-first (second trace id must not take effect)", b.TraceID())
	}

	// The same holds for a ctx derived from the cached one.
	type otherKey struct{}
	derived := context.WithValue(ctx1, otherKey{}, "v")
	if got := WithAbtestContextCache(derived); got != derived {
		t.Fatal("installing on a derived ctx that already has a cache must return it unchanged")
	}
	if got := cli.AbtestContextFor(WithAbtestContextCache(derived), "u1", attrs); got != a {
		t.Fatal("the derived ctx must keep using the request's cache")
	}
}

// S13: two clients on one request, same uid + attrs ⇒ each gets its own abctx.
func TestAbtestContextFor_TwoClients_SeparateAbctx(t *testing.T) {
	h, cli1 := newAbctxCacheHarness(t, nil)
	cli2 := initClient(t, h.baseConfig(abctxCacheNamespaces))
	ctx := WithAbtestContextCache(context.Background())
	attrs := map[string]any{"country": "US"}

	a1 := cli1.AbtestContextFor(ctx, "u1", attrs)
	a2 := cli2.AbtestContextFor(ctx, "u1", attrs)
	if a1 == a2 {
		t.Fatal("two clients must not share an AbtestContext")
	}
	if a1.owner != cli1 || a2.owner != cli2 {
		t.Fatal("each AbtestContext must be bound to the client that built it")
	}
	if cli1.AbtestContextFor(ctx, "u1", attrs) != a1 || cli2.AbtestContextFor(ctx, "u1", attrs) != a2 {
		t.Fatal("each client must keep getting its own cached AbtestContext")
	}
	mustGetConfig(t, cli1, ctx, a1, "ns1", "k1")
	mustGetConfig(t, cli2, ctx, a2, "ns1", "k1")
	if got := h.abServer.Calls("ns1"); got != 2 {
		t.Fatalf("RPCs = %d, want 2 (one per client)", got)
	}
}

// S14: uid "" / "0" ⇒ an abctx whose reads issue no RPC and resolve to full
// release (the existing no-user short-circuit).
func TestAbtestContextFor_NoUserUID_ZeroRPC(t *testing.T) {
	for _, uid := range []string{"", "0"} {
		t.Run("uid="+quoteUID(uid), func(t *testing.T) {
			h, cli := newAbctxCacheHarness(t, nil)
			ctx := WithAbtestContextCache(context.Background())
			abctx := cli.AbtestContextFor(ctx, uid, map[string]any{"country": "US"})
			if abctx == nil {
				t.Fatal("AbtestContextFor must return an AbtestContext for a no-user uid")
			}
			if v := mustGetConfig(t, cli, ctx, abctx, "ns1", "k1"); v != "full1" {
				t.Fatalf("k1 = %q, want full1", v)
			}
			if got := h.abServer.TotalCalls(); got != 0 {
				t.Fatalf("RPCs = %d, want 0", got)
			}
		})
	}
}

// S16: after the install ctx is cancelled, reads on
// context.WithoutCancel(cached ctx) still find the request's cache; a
// not-yet-fetched ns issues an RPC and gets the real result, an already
// fetched ns issues none. Holds for an existing entry and for a new one.
func TestAbtestContextFor_AfterInstallCtxCancelled_WithoutCancelDerived(t *testing.T) {
	h, cli := newAbctxCacheHarness(t, nil)
	installCtx, cancel := context.WithCancel(context.Background())
	ctx := WithAbtestContextCache(installCtx)
	attrsA := map[string]any{"country": "US"}

	existing := cli.AbtestContextFor(ctx, "u1", attrsA)
	if v := mustGetConfig(t, cli, ctx, existing, "ns1", "k1"); v != "ab1" {
		t.Fatalf("pre-cancel ns1/k1 = %q, want ab1", v)
	}
	cancel() // request ends / client disconnects
	derived := context.WithoutCancel(ctx)

	if got := cli.AbtestContextFor(derived, "u1", attrsA); got != existing {
		t.Fatal("the WithoutCancel-derived ctx must find the request's cache entry")
	}
	// First read of ns2 happens only after the cancel.
	if v := mustGetConfig(t, cli, derived, existing, "ns2", "k1"); v != "ab1" {
		t.Fatalf("existing abctx, ns2/k1 = %q, want ab1 (real experiment result)", v)
	}
	if got := h.abServer.Calls("ns2"); got != 1 {
		t.Fatalf("existing abctx, ns2 RPCs = %d, want 1", got)
	}
	if v := mustGetConfig(t, cli, derived, existing, "ns1", "k2"); v != "ab2" {
		t.Fatalf("existing abctx, ns1/k2 = %q, want ab2", v)
	}
	if got := h.abServer.Calls("ns1"); got != 1 {
		t.Fatalf("existing abctx, ns1 RPCs = %d, want 1 (already fetched)", got)
	}

	created := cli.AbtestContextFor(derived, "u1", map[string]any{"country": "JP"})
	if created == existing {
		t.Fatal("other attrs must get another AbtestContext")
	}
	if v := mustGetConfig(t, cli, derived, created, "ns1", "k1"); v != "ab1" {
		t.Fatalf("new abctx, ns1/k1 = %q, want ab1 (real experiment result)", v)
	}
	if got := h.abServer.Calls("ns1"); got != 2 {
		t.Fatalf("ns1 RPCs = %d, want 2 (one more for the new abctx)", got)
	}
	if got := cli.AbtestContextFor(derived, "u1", map[string]any{"country": "JP"}); got != created {
		t.Fatal("the new entry must be cached in the request's cache")
	}
}
