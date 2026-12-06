package tipsyabconfig

// Tests for Client.AbtestContextForUID and HasAbtestContextCache. Scenario ids
// (S1…S7, S9a) refer to the abctx-for-uid design. RPC counts and the
// user_attrs of each RPC come from the in-process fake AbtestService
// (harness_test.go); the harness and helpers are the ones of
// abtest_context_cache_test.go.

import (
	"context"
	"sync"
	"testing"
	"time"
)

// S1: the cache holds one abctx for (client, uid, attrs A) ⇒
// AbtestContextForUID returns it: no new entry, no RPC, and a ns it already
// fetched is not fetched again.
func TestAbtestContextForUID_SingleExisting_ReturnsItNoNewNoRPC(t *testing.T) {
	h, cli := newAbctxCacheHarness(t, nil)
	ctx := WithAbtestContextCache(context.Background())

	a := cli.AbtestContextFor(ctx, "u1", map[string]any{"country": "US"})
	if v := mustGetConfig(t, cli, ctx, a, "ns1", "k1"); v != "ab1" {
		t.Fatalf("k1 = %q, want ab1", v)
	}

	got := cli.AbtestContextForUID(ctx, "u1")
	if got != a {
		t.Fatal("AbtestContextForUID must return the AbtestContext already built for this uid")
	}
	if n := abctxCacheEntries(t, ctx); n != 1 {
		t.Fatalf("cache entries = %d, want 1 (no new AbtestContext)", n)
	}
	if calls := h.abServer.TotalCalls(); calls != 1 {
		t.Fatalf("RPCs after AbtestContextForUID = %d, want 1 (it must not issue one)", calls)
	}
	if v := mustGetConfig(t, cli, ctx, got, "ns1", "k2"); v != "ab2" {
		t.Fatalf("k2 = %q, want ab2", v)
	}
	if calls := h.abServer.Calls("ns1"); calls != 1 {
		t.Fatalf("ns1 RPCs = %d, want 1 (the borrowed AbtestContext already fetched ns1)", calls)
	}
	if ua := h.abServer.LastRequest().GetUserAttrs(); len(ua) != 1 || ua["country"].GetS() != "US" {
		t.Fatalf("RPC user_attrs = %v, want {country: US}", ua)
	}
}

// S2: the same uid got abctxs for attrs A, then B ⇒ AbtestContextForUID
// returns A (the first built) on every call, also after more abctxs — the
// empty-attrs one included — are built for the uid.
func TestAbtestContextForUID_MultipleExisting_ReturnsFirstBuiltEveryTime(t *testing.T) {
	cli := newClientForMiddleware(t)
	ctx := WithAbtestContextCache(context.Background())

	a := cli.AbtestContextFor(ctx, "u1", map[string]any{"country": "US"})
	b := cli.AbtestContextFor(ctx, "u1", map[string]any{"country": "JP"})
	if a == b {
		t.Fatal("attrs A and B must get different AbtestContexts")
	}
	for i := 0; i < 3; i++ {
		if got := cli.AbtestContextForUID(ctx, "u1"); got != a {
			t.Fatalf("call %d: AbtestContextForUID must return A (the first built)", i)
		}
	}

	// Later entries for the uid do not take over, whatever their attrs; neither
	// does asking for B again.
	cli.AbtestContextFor(ctx, "u1", map[string]any{"country": "DE"})
	empty := cli.AbtestContextFor(ctx, "u1", nil)
	if empty == a {
		t.Fatal("empty attrs must get their own AbtestContext")
	}
	if cli.AbtestContextFor(ctx, "u1", map[string]any{"country": "JP"}) != b {
		t.Fatal("attrs B must keep returning its own AbtestContext")
	}
	for i := 0; i < 3; i++ {
		if got := cli.AbtestContextForUID(ctx, "u1"); got != a {
			t.Fatalf("call %d after more entries: AbtestContextForUID must still return A", i)
		}
	}
	if n := abctxCacheEntries(t, ctx); n != 4 {
		t.Fatalf("cache entries = %d, want 4 (AbtestContextForUID builds none)", n)
	}
}

// S3: the cache only holds abctxs of other uids ⇒ AbtestContextForUID builds
// the (client, uid, empty attrs) entry; AbtestContextFor(uid, empty attrs) and
// later AbtestContextForUID calls return that same one.
func TestAbtestContextForUID_NoneForUID_GetsOrCreatesEmptyAttrsEntry(t *testing.T) {
	h, cli := newAbctxCacheHarness(t, nil)
	ctx := WithAbtestContextCacheTraceID(context.Background(), "trace-S3")
	other := cli.AbtestContextFor(ctx, "u2", map[string]any{"country": "US"})

	got := cli.AbtestContextForUID(ctx, "u1")
	if got == nil || got == other {
		t.Fatal("AbtestContextForUID must build a new AbtestContext, not return another uid's")
	}
	if got.ExperimentHashID() != "u1" || len(got.UserInfo().Attrs) != 0 {
		t.Fatalf("built AbtestContext = (%q, %v), want (u1, empty attrs)", got.ExperimentHashID(), got.UserInfo().Attrs)
	}
	if got.TraceID() != "trace-S3" {
		t.Fatalf("trace id = %q, want trace-S3 (the cache's)", got.TraceID())
	}
	if n := abctxCacheEntries(t, ctx); n != 2 {
		t.Fatalf("cache entries = %d, want 2", n)
	}
	if cli.AbtestContextFor(ctx, "u1", nil) != got {
		t.Fatal("AbtestContextFor(uid, nil) must return the AbtestContext AbtestContextForUID built")
	}
	if cli.AbtestContextFor(ctx, "u1", map[string]any{}) != got {
		t.Fatal("AbtestContextFor(uid, empty map) must return the AbtestContext AbtestContextForUID built")
	}
	if cli.AbtestContextForUID(ctx, "u1") != got {
		t.Fatal("a second AbtestContextForUID must return the same AbtestContext")
	}
	if cli.AbtestContextForUID(ctx, "u2") != other {
		t.Fatal("the other uid must keep getting its own AbtestContext")
	}
	if n := abctxCacheEntries(t, ctx); n != 2 {
		t.Fatalf("cache entries = %d, want 2 (nothing built by the later calls)", n)
	}

	if v := mustGetConfig(t, cli, ctx, got, "ns1", "k1"); v != "ab1" {
		t.Fatalf("k1 = %q, want ab1", v)
	}
	reqs := h.abServer.Requests()
	if len(reqs) != 1 {
		t.Fatalf("RPCs = %d, want 1", len(reqs))
	}
	if reqs[0].GetUserId() != "u1" || len(reqs[0].GetUserAttrs()) != 0 || reqs[0].GetTraceId() != "trace-S3" {
		t.Fatalf("RPC = (uid %q, user_attrs %v, trace %q), want (u1, none, trace-S3)",
			reqs[0].GetUserId(), reqs[0].GetUserAttrs(), reqs[0].GetTraceId())
	}

	// An empty-attrs entry built first by AbtestContextFor is found the same way.
	pre := cli.AbtestContextFor(ctx, "u3", nil)
	if cli.AbtestContextForUID(ctx, "u3") != pre {
		t.Fatal("AbtestContextForUID must return the empty-attrs AbtestContext AbtestContextFor built")
	}
}

// S4: no cache on ctx ⇒ a fresh empty-attrs abctx per call, behaving like
// NewAbtestContext(ctx, uid, nil) (own SDK trace id, one RPC each, fetch under
// the caller's ctx); a nil ctx does not panic.
func TestAbtestContextForUID_NoCache_FreshAbctxEachCall(t *testing.T) {
	h, cli := newAbctxCacheHarness(t, nil)
	ctx := context.Background()

	a := cli.AbtestContextForUID(ctx, "u1")
	b := cli.AbtestContextForUID(ctx, "u1")
	if a == nil || b == nil {
		t.Fatal("AbtestContextForUID without a cache must still return an AbtestContext")
	}
	if a == b {
		t.Fatal("without a cache every call must build a fresh AbtestContext")
	}
	if !uuidV4Pattern.MatchString(a.TraceID()) || !uuidV4Pattern.MatchString(b.TraceID()) || a.TraceID() == b.TraceID() {
		t.Fatalf("trace ids = %q / %q, want two distinct SDK-generated UUIDs", a.TraceID(), b.TraceID())
	}
	for _, abctx := range []*AbtestContext{a, b} {
		if abctx.ExperimentHashID() != "u1" || abctx.UserInfo().Attrs != nil {
			t.Fatalf("AbtestContext = (%q, %v), want (u1, nil attrs)", abctx.ExperimentHashID(), abctx.UserInfo().Attrs)
		}
		if v := mustGetConfig(t, cli, ctx, abctx, "ns1", "k1"); v != "ab1" {
			t.Fatalf("k1 = %q, want ab1", v)
		}
	}
	reqs := h.abServer.Requests()
	if len(reqs) != 2 {
		t.Fatalf("RPCs = %d, want 2 (one per fresh AbtestContext)", len(reqs))
	}
	for i, r := range reqs {
		if len(r.GetUserAttrs()) != 0 {
			t.Fatalf("RPC %d user_attrs = %v, want none", i, r.GetUserAttrs())
		}
	}
	if HasAbtestContextCache(ctx) {
		t.Fatal("AbtestContextForUID must not install a cache")
	}

	// Like NewAbtestContext, the fetch runs under the caller's ctx: a dead
	// caller ctx degrades the read to full release.
	dead, cancel := context.WithCancel(context.Background())
	cancel()
	c := cli.AbtestContextForUID(dead, "u1")
	if v := mustGetConfig(t, cli, context.Background(), c, "ns1", "k1"); v != "full1" {
		t.Fatalf("fetch under a cancelled caller ctx: k1 = %q, want full1", v)
	}

	var nilCtx context.Context
	if n := cli.AbtestContextForUID(nilCtx, "u1"); n == nil || n == a || n == b {
		t.Fatal("AbtestContextForUID(nil ctx) must return a fresh AbtestContext")
	}
}

// S5: client X built an abctx for the uid ⇒ client Y's AbtestContextForUID on
// the same cache does not return it and builds Y's own (S3); each client keeps
// getting its own.
func TestAbtestContextForUID_TwoClients_Isolated(t *testing.T) {
	h, cliX := newAbctxCacheHarness(t, nil)
	cliY := initClient(t, h.baseConfig(abctxCacheNamespaces))
	ctx := WithAbtestContextCache(context.Background())

	x := cliX.AbtestContextFor(ctx, "u1", map[string]any{"country": "US"})
	y := cliY.AbtestContextForUID(ctx, "u1")
	if y == x {
		t.Fatal("client Y must not get client X's AbtestContext")
	}
	if y.owner != cliY || len(y.UserInfo().Attrs) != 0 {
		t.Fatalf("client Y's AbtestContext: owner is Y = %v, attrs = %v; want Y's own with empty attrs", y.owner == cliY, y.UserInfo().Attrs)
	}
	if cliY.AbtestContextFor(ctx, "u1", nil) != y || cliY.AbtestContextForUID(ctx, "u1") != y {
		t.Fatal("client Y must keep getting the AbtestContext it built")
	}
	if cliX.AbtestContextForUID(ctx, "u1") != x {
		t.Fatal("client X must keep getting its own AbtestContext")
	}

	mustGetConfig(t, cliX, ctx, x, "ns1", "k1")
	mustGetConfig(t, cliY, ctx, y, "ns1", "k1")
	if got := h.abServer.Calls("ns1"); got != 2 {
		t.Fatalf("RPCs = %d, want 2 (one per client)", got)
	}
}

// S6: concurrent first AbtestContextForUID calls for a uid the cache does not
// hold ⇒ one abctx for all, 1 RPC for the ns they all read. Meant to run under
// -race (make test).
func TestAbtestContextForUID_ConcurrentFirstAccess_OneAbctxOneRPC(t *testing.T) {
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
			got[i] = cli.AbtestContextForUID(ctx, "u1")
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
	if entries := abctxCacheEntries(t, ctx); entries != 1 {
		t.Fatalf("cache entries = %d, want 1", entries)
	}
}

// S6, mixed: AbtestContextForUID racing AbtestContextFor calls with different
// attrs for the same uid ⇒ every AbtestContextForUID caller gets the same
// abctx, and it is one of the cache's entries. Meant to run under -race.
func TestAbtestContextForUID_ConcurrentWithAbtestContextFor_OneAnswer(t *testing.T) {
	cli := newClientForMiddleware(t)
	ctx := WithAbtestContextCache(context.Background())
	attrs := []map[string]any{nil, {"country": "US"}, {"country": "JP"}}

	const n = 48
	byUID := make([]*AbtestContext, n)
	byAttrs := make([]*AbtestContext, n)
	start := make(chan struct{})
	var wg sync.WaitGroup
	for i := 0; i < n; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			<-start
			if i%2 == 0 {
				byUID[i] = cli.AbtestContextForUID(ctx, "u1")
			} else {
				byAttrs[i] = cli.AbtestContextFor(ctx, "u1", attrs[i%len(attrs)])
			}
		}(i)
	}
	close(start)
	wg.Wait()

	first := byUID[0]
	for i := 0; i < n; i += 2 {
		if byUID[i] != first {
			t.Fatalf("goroutine %d: AbtestContextForUID returned a different AbtestContext", i)
		}
	}
	if cli.AbtestContextForUID(ctx, "u1") != first {
		t.Fatal("a later AbtestContextForUID must return the same AbtestContext")
	}
	if cli.AbtestContextFor(ctx, "u1", first.UserInfo().Attrs) != first {
		t.Fatal("the AbtestContextForUID result must be the cache entry for its own attrs")
	}
	if entries := abctxCacheEntries(t, ctx); entries != len(attrs) {
		t.Fatalf("cache entries = %d, want %d (one per distinct attrs)", entries, len(attrs))
	}
}

// S7: uid "" / "0" ⇒ an abctx whose reads issue no RPC and resolve to full
// release (the existing no-user short-circuit), with and without a cache.
func TestAbtestContextForUID_NoUserUID_ZeroRPC(t *testing.T) {
	installs := []struct {
		name string
		ctx  func() context.Context
	}{
		{"cache", func() context.Context { return WithAbtestContextCache(context.Background()) }},
		{"no cache", context.Background},
	}
	for _, in := range installs {
		for _, uid := range []string{"", "0"} {
			t.Run(in.name+"/uid="+quoteUID(uid), func(t *testing.T) {
				h, cli := newAbctxCacheHarness(t, nil)
				ctx := in.ctx()
				abctx := cli.AbtestContextForUID(ctx, uid)
				if abctx == nil {
					t.Fatal("AbtestContextForUID must return an AbtestContext for a no-user uid")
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
}

// S9a: HasAbtestContextCache is true for a ctx carrying a cache and for
// anything derived from it, false for a ctx without one and for a nil ctx, and
// builds nothing.
func TestHasAbtestContextCache(t *testing.T) {
	type otherKey struct{}
	cached := WithAbtestContextCache(context.Background())
	withCancel, cancel := context.WithCancel(cached)
	defer cancel()
	withTimeout, cancelTimeout := context.WithTimeout(cached, time.Minute)
	defer cancelTimeout()
	cancelled, cancelNow := context.WithCancel(cached)
	cancelNow()

	yes := []struct {
		name string
		ctx  context.Context
	}{
		{"WithAbtestContextCache", cached},
		{"WithAbtestContextCacheTraceID", WithAbtestContextCacheTraceID(context.Background(), "trace-S9a")},
		{"derived WithValue", context.WithValue(cached, otherKey{}, "v")},
		{"derived WithCancel", withCancel},
		{"derived WithTimeout", withTimeout},
		{"derived WithoutCancel", context.WithoutCancel(cached)},
		{"derived, already cancelled", cancelled},
	}
	for _, tc := range yes {
		t.Run("true/"+tc.name, func(t *testing.T) {
			if !HasAbtestContextCache(tc.ctx) {
				t.Fatal("HasAbtestContextCache = false, want true")
			}
		})
	}

	plainCancel, cancelPlain := context.WithCancel(context.Background())
	defer cancelPlain()
	no := []struct {
		name string
		ctx  context.Context
	}{
		{"nil ctx", nil},
		{"Background", context.Background()},
		{"WithValue without a cache", context.WithValue(context.Background(), otherKey{}, "v")},
		{"WithCancel without a cache", plainCancel},
	}
	for _, tc := range no {
		t.Run("false/"+tc.name, func(t *testing.T) {
			if HasAbtestContextCache(tc.ctx) {
				t.Fatal("HasAbtestContextCache = true, want false")
			}
			// Asking does not install a cache.
			if HasAbtestContextCache(tc.ctx) || abtestContextCacheFrom(tc.ctx) != nil {
				t.Fatal("HasAbtestContextCache must not install a cache")
			}
		})
	}

	t.Run("builds nothing", func(t *testing.T) {
		ctx := WithAbtestContextCache(context.Background())
		for i := 0; i < 3; i++ {
			HasAbtestContextCache(ctx)
		}
		if n := abctxCacheEntries(t, ctx); n != 0 {
			t.Fatalf("cache entries = %d, want 0", n)
		}
	})

	t.Run("ctx without a cache stays without one for AbtestContextFor", func(t *testing.T) {
		cli := newClientForMiddleware(t)
		ctx := context.Background()
		if HasAbtestContextCache(ctx) {
			t.Fatal("HasAbtestContextCache = true, want false")
		}
		if cli.AbtestContextFor(ctx, "u1", nil) == cli.AbtestContextFor(ctx, "u1", nil) {
			t.Fatal("without a cache every AbtestContextFor call must build a fresh AbtestContext")
		}
	})
}
