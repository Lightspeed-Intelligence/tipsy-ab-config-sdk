package tipsyabconfig

// S8 coverage for the cache-only middlewares (abctx-for-uid design):
// CacheMiddleware (net/http) and GinCacheMiddleware each get the "trace id from
// the caller's func", "nil / empty / panicking func", "builds nothing",
// "handler abctxs come from the cache" and "request already carries a cache"
// cases.

import (
	"context"
	"log"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// cacheMiddlewareEntry runs one cache-only middleware entry for req and
// returns the request ctx the downstream handler sees.
type cacheMiddlewareEntry struct {
	name string
	run  func(t *testing.T, traceID func(*http.Request) string, req *http.Request) context.Context
}

var cacheMiddlewareEntries = []cacheMiddlewareEntry{
	{"CacheMiddleware", func(t *testing.T, traceID func(*http.Request) string, req *http.Request) context.Context {
		t.Helper()
		var reqCtx context.Context
		calls := 0
		CacheMiddleware(traceID)(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
			calls++
			reqCtx = r.Context()
		})).ServeHTTP(httptest.NewRecorder(), req)
		if calls != 1 {
			t.Fatalf("next handler called %d times, want 1", calls)
		}
		return reqCtx
	}},
	{"GinCacheMiddleware", func(t *testing.T, traceID func(*http.Request) string, req *http.Request) context.Context {
		t.Helper()
		gc := &fakeGinContext{req: req, setKeys: map[string]any{}}
		GinCacheMiddleware(gc, traceID)
		if len(gc.setKeys) != 0 {
			t.Fatalf("gc.Set keys = %v, want none (GinCacheMiddleware sets no abtest_ctx)", gc.setKeys)
		}
		if gc.req == nil {
			t.Fatal("GinCacheMiddleware set a nil request")
		}
		return gc.req.Context()
	}},
}

// cacheMiddlewareTraceIDOf returns the trace id of the cache on ctx.
func cacheMiddlewareTraceIDOf(t *testing.T, ctx context.Context) string {
	t.Helper()
	cache := abtestContextCacheFrom(ctx)
	if cache == nil {
		t.Fatal("no AbtestContext cache on the request ctx")
	}
	return cache.traceID
}

// captureDefaultSlog routes slog.Default() — where the cache-only middlewares
// log, having no Client — into a buffer for the duration of the test.
func captureDefaultSlog(t *testing.T) *syncBuffer {
	t.Helper()
	buf := newSyncBuffer()
	prev, prevWriter, prevFlags := slog.Default(), log.Writer(), log.Flags()
	slog.SetDefault(slog.New(slog.NewJSONHandler(buf, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() {
		slog.SetDefault(prev)
		// slog.SetDefault also pointed the std log package at the handler; put
		// its writer and flags back.
		log.SetOutput(prevWriter)
		log.SetFlags(prevFlags)
	})
	return buf
}

const cacheMiddlewarePanicLogMsg = "cache middleware trace id func panicked"

// S8, trace id from the caller's func: the request carries a cache whose trace
// id is the func's return value; the func receives the inbound request and the
// trace headers are not consulted.
func TestCacheMiddleware_InstallsCacheWithCallerTraceID(t *testing.T) {
	for _, entry := range cacheMiddlewareEntries {
		t.Run(entry.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodGet, "/chat", nil)
			req.Header.Set("X-Trace-Id", "trace-header")
			if HasAbtestContextCache(req.Context()) {
				t.Fatal("precondition: the inbound request must not carry a cache")
			}

			var seen []*http.Request
			reqCtx := entry.run(t, func(r *http.Request) string {
				seen = append(seen, r)
				return "trace-fn"
			}, req)

			if !HasAbtestContextCache(reqCtx) {
				t.Fatal("the request ctx must carry an AbtestContext cache after the middleware")
			}
			if got := cacheMiddlewareTraceIDOf(t, reqCtx); got != "trace-fn" {
				t.Fatalf("cache trace id = %q, want trace-fn (the func's return value)", got)
			}
			if len(seen) != 1 || seen[0] != req {
				t.Fatalf("trace id func calls = %d (got the inbound request: %v), want 1 call with the inbound request",
					len(seen), len(seen) == 1 && seen[0] == req)
			}
		})
	}
}

// S8, nil func / func returning "" / func panicking: the SDK generates a UUID
// (one per request) and the request is still served; only the panic logs a
// WARN.
func TestCacheMiddleware_TraceIDFallback_GeneratesUUID(t *testing.T) {
	funcs := []struct {
		name      string
		traceID   func(*http.Request) string
		wantWarns int
	}{
		{"nil func", nil, 0},
		{"func returns empty", func(*http.Request) string { return "" }, 0},
		{"func panics", func(*http.Request) string { panic("boom") }, 1},
	}
	for _, entry := range cacheMiddlewareEntries {
		for _, f := range funcs {
			t.Run(entry.name+"/"+f.name, func(t *testing.T) {
				logBuf := captureDefaultSlog(t)
				newReq := func() *http.Request {
					req := httptest.NewRequest(http.MethodGet, "/", nil)
					req.Header.Set("X-Trace-Id", "trace-header")
					req.Header.Set("X-Request-Id", "request-header")
					return req
				}

				first := cacheMiddlewareTraceIDOf(t, entry.run(t, f.traceID, newReq()))
				if !uuidV4Pattern.MatchString(first) {
					t.Fatalf("cache trace id = %q, want an SDK-generated UUID", first)
				}
				if got := strings.Count(logBuf.String(), cacheMiddlewarePanicLogMsg); got != f.wantWarns {
					t.Fatalf("panic log lines = %d, want %d; log:\n%s", got, f.wantWarns, logBuf.String())
				}
				if f.wantWarns > 0 {
					if !findLogLineWithField(t, logBuf, cacheMiddlewarePanicLogMsg, "level", "WARN") {
						t.Fatalf("the panic must be logged at WARN; log:\n%s", logBuf.String())
					}
					if !findLogLineWithField(t, logBuf, cacheMiddlewarePanicLogMsg, "panic", "boom") {
						t.Fatalf("the WARN must carry the panic value; log:\n%s", logBuf.String())
					}
				}

				second := cacheMiddlewareTraceIDOf(t, entry.run(t, f.traceID, newReq()))
				if !uuidV4Pattern.MatchString(second) || second == first {
					t.Fatalf("second request trace id = %q (first %q), want another SDK-generated UUID", second, first)
				}
			})
		}
	}
}

// S8, the middleware itself builds nothing: no cache entry, no AbtestContext
// attached to the request ctx, no RPC.
func TestCacheMiddleware_BuildsNoAbctxIssuesNoRPC(t *testing.T) {
	for _, entry := range cacheMiddlewareEntries {
		t.Run(entry.name, func(t *testing.T) {
			h, _ := newAbctxCacheHarness(t, nil)
			req := httptest.NewRequest(http.MethodGet, "/", nil)
			req.Header.Set("X-User-Id", "u1")

			reqCtx := entry.run(t, func(*http.Request) string { return "trace-fn" }, req)

			if n := abctxCacheEntries(t, reqCtx); n != 0 {
				t.Fatalf("cache entries = %d, want 0 (the middleware builds no AbtestContext)", n)
			}
			if abctx := AbtestContextFromContext(reqCtx); abctx != nil {
				t.Fatalf("AbtestContextFromContext = %+v, want nil (the middleware attaches none)", abctx)
			}
			if got := h.abServer.TotalCalls(); got != 0 {
				t.Fatalf("RPCs = %d, want 0", got)
			}
		})
	}
}

// S8, handler side: AbtestContextFor and AbtestContextForUID on the request
// ctx both take their abctxs from the middleware's cache and carry its trace
// id, as do the RPCs they issue.
func TestCacheMiddleware_HandlerAbctxsComeFromCache(t *testing.T) {
	for _, entry := range cacheMiddlewareEntries {
		t.Run(entry.name, func(t *testing.T) {
			h, cli := newAbctxCacheHarness(t, nil)
			req := httptest.NewRequest(http.MethodGet, "/", nil)
			reqCtx := entry.run(t, func(*http.Request) string { return "trace-fn" }, req)

			byAttrs := cli.AbtestContextFor(reqCtx, "u1", map[string]any{"country": "US"})
			if cli.AbtestContextFor(reqCtx, "u1", map[string]any{"country": "US"}) != byAttrs {
				t.Fatal("AbtestContextFor must reuse the entry of the middleware's cache")
			}
			if cli.AbtestContextForUID(reqCtx, "u1") != byAttrs {
				t.Fatal("AbtestContextForUID must return the AbtestContext already in the middleware's cache")
			}
			byUID := cli.AbtestContextForUID(reqCtx, "u2")
			if byUID == byAttrs || cli.AbtestContextForUID(reqCtx, "u2") != byUID || cli.AbtestContextFor(reqCtx, "u2", nil) != byUID {
				t.Fatal("AbtestContextForUID for a new uid must build one entry in the middleware's cache and keep returning it")
			}
			if n := abctxCacheEntries(t, reqCtx); n != 2 {
				t.Fatalf("cache entries = %d, want 2", n)
			}
			if byAttrs.TraceID() != "trace-fn" || byUID.TraceID() != "trace-fn" {
				t.Fatalf("trace ids = %q / %q, want trace-fn", byAttrs.TraceID(), byUID.TraceID())
			}

			if v := mustGetConfig(t, cli, reqCtx, byAttrs, "ns1", "k1"); v != "ab1" {
				t.Fatalf("u1 k1 = %q, want ab1", v)
			}
			if v := mustGetConfig(t, cli, reqCtx, cli.AbtestContextForUID(reqCtx, "u1"), "ns1", "k2"); v != "ab2" {
				t.Fatalf("u1 k2 = %q, want ab2", v)
			}
			if v := mustGetConfig(t, cli, reqCtx, byUID, "ns1", "k1"); v != "ab1" {
				t.Fatalf("u2 k1 = %q, want ab1", v)
			}
			reqs := h.abServer.Requests()
			if len(reqs) != 2 {
				t.Fatalf("RPCs = %d, want 2 (one per uid)", len(reqs))
			}
			for i, r := range reqs {
				if r.GetTraceId() != "trace-fn" {
					t.Fatalf("RPC %d trace_id = %q, want trace-fn", i, r.GetTraceId())
				}
			}
		})
	}
}

// S8, the request already carries a cache: the middleware reuses it with its
// entries and its trace id; the func's trace id does not take effect.
func TestCacheMiddleware_RequestAlreadyHasCache_Reused(t *testing.T) {
	for _, entry := range cacheMiddlewareEntries {
		t.Run(entry.name, func(t *testing.T) {
			cli := newClientForMiddleware(t)
			outer := WithAbtestContextCacheTraceID(context.Background(), "trace-outer")
			pre := cli.AbtestContextFor(outer, "u1", map[string]any{"country": "US"})
			req := httptest.NewRequest(http.MethodGet, "/", nil).WithContext(outer)

			reqCtx := entry.run(t, func(*http.Request) string { return "trace-fn" }, req)

			if abtestContextCacheFrom(reqCtx) != abtestContextCacheFrom(outer) {
				t.Fatal("the middleware must reuse the cache already on the request")
			}
			if cli.AbtestContextForUID(reqCtx, "u1") != pre {
				t.Fatal("the existing cache entry must still be found")
			}
			if later := cli.AbtestContextForUID(reqCtx, "u2"); later.TraceID() != "trace-outer" {
				t.Fatalf("new entry trace id = %q, want trace-outer (the first-installed cache's)", later.TraceID())
			}
		})
	}
}

// GinCacheMiddleware with a nil gin context or a nil request is a no-op, like
// GinMiddleware.
func TestGinCacheMiddleware_NilContextOrRequest_NoOp(t *testing.T) {
	traceID := func(*http.Request) string {
		t.Error("trace id func must not be called without a request")
		return "trace-fn"
	}
	GinCacheMiddleware(nil, traceID)

	gc := &fakeGinContext{setKeys: map[string]any{}}
	GinCacheMiddleware(gc, traceID)
	if gc.req != nil || len(gc.setKeys) != 0 {
		t.Fatalf("gin context touched: req = %v, set keys = %v", gc.req, gc.setKeys)
	}
}
