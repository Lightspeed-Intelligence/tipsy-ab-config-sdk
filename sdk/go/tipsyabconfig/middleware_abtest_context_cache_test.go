package tipsyabconfig

// S10 / N-1 / N-2 / S16 coverage for the AbtestContext cache the SDK
// middlewares install: Middleware (net/http) and GinMiddleware each get the
// "UserProvider returns normally", "UserProvider nil / failing" and "request
// already carries a cache" cases.

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
)

// abctxCacheMiddlewareEntry runs one SDK middleware entry for req and returns
// the request ctx the downstream handler sees plus the AbtestContext attached
// to it.
type abctxCacheMiddlewareEntry struct {
	name string
	run  func(t *testing.T, cli *Client, provider UserProvider, req *http.Request) (context.Context, *AbtestContext)
}

var abctxCacheMiddlewareEntries = []abctxCacheMiddlewareEntry{
	{"Middleware", func(t *testing.T, cli *Client, provider UserProvider, req *http.Request) (context.Context, *AbtestContext) {
		t.Helper()
		var reqCtx context.Context
		cli.Middleware(provider)(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
			reqCtx = r.Context()
		})).ServeHTTP(httptest.NewRecorder(), req)
		if reqCtx == nil {
			t.Fatal("handler was not called")
		}
		return reqCtx, AbtestContextFromContext(reqCtx)
	}},
	{"GinMiddleware", func(t *testing.T, cli *Client, provider UserProvider, req *http.Request) (context.Context, *AbtestContext) {
		t.Helper()
		gc := &fakeGinContext{req: req, setKeys: map[string]any{}}
		cli.GinMiddleware(gc, provider)
		attached := AbtestContextFromContext(gc.req.Context())
		if set, _ := gc.setKeys["abtest_ctx"].(*AbtestContext); set != attached {
			t.Fatal(`gc.Set("abtest_ctx") and the request ctx must carry the same AbtestContext`)
		}
		return gc.req.Context(), attached
	}},
}

// abctxCacheEntries returns the number of entries in the cache on ctx.
func abctxCacheEntries(t *testing.T, ctx context.Context) int {
	t.Helper()
	cache := abtestContextCacheFrom(ctx)
	if cache == nil {
		t.Fatal("no AbtestContext cache on the request ctx")
	}
	cache.mu.Lock()
	defer cache.mu.Unlock()
	return len(cache.entries)
}

// S10, provider returns normally: the request carries a cache, AbtestContextFor
// with the provider's (uid, attrs) returns the attached abctx, other attrs get
// a new abctx with the same trace id.
func TestMiddlewareCache_ProviderOK_AttachedAbctxFromCache(t *testing.T) {
	for _, entry := range abctxCacheMiddlewareEntries {
		t.Run(entry.name, func(t *testing.T) {
			cli := newClientForMiddleware(t)
			providerAttrs := map[string]any{"country": "US"}
			provider := func(context.Context, *http.Request) (string, map[string]any, error) {
				return "u1", providerAttrs, nil
			}
			req := httptest.NewRequest(http.MethodGet, "/", nil)
			req.Header.Set("X-Trace-Id", "trace-mw")

			reqCtx, attached := entry.run(t, cli, provider, req)
			if attached == nil || attached.empty {
				t.Fatalf("attached AbtestContext = %+v, want a real user ctx", attached)
			}
			if n := abctxCacheEntries(t, reqCtx); n != 1 {
				t.Fatalf("cache entries = %d, want 1", n)
			}
			if got := cli.AbtestContextFor(reqCtx, "u1", map[string]any{"country": "US"}); got != attached {
				t.Fatal("AbtestContextFor(uid, attrs) must return the AbtestContext the middleware attached")
			}
			other := cli.AbtestContextFor(reqCtx, "u1", map[string]any{"country": "JP"})
			if other == attached {
				t.Fatal("other attrs must get a new AbtestContext")
			}
			if attached.TraceID() != "trace-mw" || other.TraceID() != "trace-mw" {
				t.Fatalf("trace ids = %q / %q, want trace-mw", attached.TraceID(), other.TraceID())
			}
			// Cache-built ⇒ Attrs is a shallow copy of the provider's map.
			providerAttrs["country"] = "XX"
			if got := attached.UserInfo().Attrs["country"]; got != "US" {
				t.Fatalf("UserInfo().Attrs[country] = %v, want US (shallow copy)", got)
			}
		})
	}
}

// S10, provider nil / failing: the request still carries a cache, the
// attached abctx is the empty one and it is not put into the cache.
func TestMiddlewareCache_ProviderNilOrError_EmptyAbctxNotCached(t *testing.T) {
	providers := []struct {
		name     string
		provider UserProvider
	}{
		{"nil provider", nil},
		{"provider error", func(context.Context, *http.Request) (string, map[string]any, error) {
			return "u1", nil, errors.New("no auth header")
		}},
	}
	for _, entry := range abctxCacheMiddlewareEntries {
		for _, p := range providers {
			t.Run(entry.name+"/"+p.name, func(t *testing.T) {
				cli := newClientForMiddleware(t)
				req := httptest.NewRequest(http.MethodGet, "/", nil)
				req.Header.Set("X-Trace-Id", "trace-mw-empty")

				reqCtx, attached := entry.run(t, cli, p.provider, req)
				if attached == nil || !attached.empty {
					t.Fatalf("attached AbtestContext = %+v, want the empty ctx", attached)
				}
				if n := abctxCacheEntries(t, reqCtx); n != 0 {
					t.Fatalf("cache entries = %d, want 0 (empty abctx is not cached)", n)
				}
				got := cli.AbtestContextFor(reqCtx, "u1", nil)
				if got == attached || got.empty {
					t.Fatal("AbtestContextFor must build a real AbtestContext, not return the empty one")
				}
				if got.TraceID() != "trace-mw-empty" {
					t.Fatalf("cache-built trace id = %q, want trace-mw-empty", got.TraceID())
				}
			})
		}
	}
}

// N-1: the request already carries a cache ⇒ the middleware reuses it; the
// attached abctx uses that cache's trace id (not the header one), an existing
// entry for the same key is returned as is, and later AbtestContextFor entries
// share the trace id.
func TestMiddlewareCache_RequestAlreadyHasCache_Reused(t *testing.T) {
	attrs := map[string]any{"country": "US"}
	provider := func(context.Context, *http.Request) (string, map[string]any, error) {
		return "u1", attrs, nil
	}
	for _, entry := range abctxCacheMiddlewareEntries {
		t.Run(entry.name+"/new entry", func(t *testing.T) {
			cli := newClientForMiddleware(t)
			outer := WithAbtestContextCacheTraceID(context.Background(), "trace-outer")
			req := httptest.NewRequest(http.MethodGet, "/", nil).WithContext(outer)
			req.Header.Set("X-Trace-Id", "trace-header")

			reqCtx, attached := entry.run(t, cli, provider, req)
			if abtestContextCacheFrom(reqCtx) != abtestContextCacheFrom(outer) {
				t.Fatal("middleware must reuse the cache already on the request")
			}
			if attached.TraceID() != "trace-outer" {
				t.Fatalf("attached trace id = %q, want trace-outer (the first-installed cache's)", attached.TraceID())
			}
			later := cli.AbtestContextFor(reqCtx, "u1", map[string]any{"country": "JP"})
			if later.TraceID() != attached.TraceID() {
				t.Fatalf("later entry trace id = %q, want %q", later.TraceID(), attached.TraceID())
			}
		})
		t.Run(entry.name+"/existing entry", func(t *testing.T) {
			cli := newClientForMiddleware(t)
			outer := WithAbtestContextCacheTraceID(context.Background(), "trace-outer")
			pre := cli.AbtestContextFor(outer, "u1", attrs)
			req := httptest.NewRequest(http.MethodGet, "/", nil).WithContext(outer)
			req.Header.Set("X-Trace-Id", "trace-header")

			_, attached := entry.run(t, cli, provider, req)
			if attached != pre {
				t.Fatal("middleware must attach the existing cache entry for the same uid + attrs")
			}
		})
	}
}

// S16 for the middleware-attached abctx: after the request ctx is cancelled,
// a WithoutCancel-derived ctx still finds it, an unfetched ns gets the real
// result with one RPC and an already fetched ns issues none.
func TestMiddlewareCache_AfterRequestCancelled_AttachedAbctxStillFetches(t *testing.T) {
	for _, entry := range abctxCacheMiddlewareEntries {
		t.Run(entry.name, func(t *testing.T) {
			h, cli := newAbctxCacheHarness(t, nil)
			attrs := map[string]any{"country": "US"}
			provider := func(context.Context, *http.Request) (string, map[string]any, error) {
				return "u1", attrs, nil
			}
			parent, cancel := context.WithCancel(context.Background())
			req := httptest.NewRequest(http.MethodGet, "/", nil).WithContext(parent)

			reqCtx, attached := entry.run(t, cli, provider, req)
			if v := mustGetConfig(t, cli, reqCtx, attached, "ns1", "k1"); v != "ab1" {
				t.Fatalf("in-request ns1/k1 = %q, want ab1", v)
			}
			cancel() // client disconnected / request finished
			derived := context.WithoutCancel(reqCtx)

			abctx := cli.AbtestContextFor(derived, "u1", attrs)
			if abctx != attached {
				t.Fatal("the WithoutCancel-derived ctx must find the middleware-attached AbtestContext")
			}
			if v := mustGetConfig(t, cli, derived, abctx, "ns2", "k1"); v != "ab1" {
				t.Fatalf("post-cancel ns2/k1 = %q, want ab1 (real experiment result)", v)
			}
			if got := h.abServer.Calls("ns2"); got != 1 {
				t.Fatalf("ns2 RPCs = %d, want 1", got)
			}
			if v := mustGetConfig(t, cli, derived, abctx, "ns1", "k2"); v != "ab2" {
				t.Fatalf("post-cancel ns1/k2 = %q, want ab2", v)
			}
			if got := h.abServer.Calls("ns1"); got != 1 {
				t.Fatalf("ns1 RPCs = %d, want 1 (already fetched)", got)
			}
		})
	}
}
