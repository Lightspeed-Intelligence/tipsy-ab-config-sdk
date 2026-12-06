package tipsyabconfig

import "net/http"

// GinLikeContext is the minimal subset of *gin.Context the SDK adapter
// needs. We keep it as an interface so callers can use the SDK with gin
// without forcing every consumer to depend on the gin module.
//
// *gin.Context does not satisfy it by itself (Request is a field, not a
// method), so wrap it in your glue:
//
//	type ginAdapter struct{ c *gin.Context }
//
//	func (a ginAdapter) Request() *http.Request     { return a.c.Request }
//	func (a ginAdapter) SetRequest(r *http.Request) { a.c.Request = r }
//	func (a ginAdapter) Set(k string, v any)        { a.c.Set(k, v) }
//
// To wire gin in your service:
//
//	engine := gin.New()
//	engine.Use(func(gc *gin.Context) {
//	    sdk.GinMiddleware(ginAdapter{gc}, userProvider)
//	    gc.Next()
//	})
//
// where sdk is your *Client and userProvider is your UserProvider.
type GinLikeContext interface {
	Request() *http.Request
	SetRequest(*http.Request)
	Set(key string, value any)
}

// GinMiddleware is the adapter form of Middleware for gin-shaped contexts.
// It mutates gc to expose the AbtestContext both via gc.Set("abtest_ctx",
// ...) and via the request ctx (so downstream handlers can pull it through
// AbtestContextFromContext as well).
//
// trace_id is extracted from the inbound *http.Request headers via
// extractTraceFromRequest (X-Trace-Id → X-Request-Id → generated UUID,
// sdk-trace-id §4). gin.Context.GetHeader delegates to the same request
// headers, so reading via gc.Request().Header is exactly equivalent and
// avoids broadening the GinLikeContext interface.
//
// Like Middleware, it installs an AbtestContext cache (with that trace id) on
// the request ctx it sets back via gc.SetRequest, and takes the AbtestContext
// from it via AbtestContextFor when the provider succeeds (see Middleware for
// what that changes); a nil provider or a provider error builds an
// EmptyAbtestContext, which is not cached. In gin handlers pass
// c.Request.Context() (not the *gin.Context itself) to AbtestContextFor, or
// enable gin's ContextWithFallback: by default (*gin.Context).Value does not
// fall back to the request ctx, so the cache is not found and every call
// builds a fresh, uncached AbtestContext.
//
// Like Middleware, construction issues NO prefetch RPC by default. Pass
// PrefetchPaths(...) to opt specific exact request paths into
// default-namespace prefetch (gated on a real user ctx + non-empty
// defaultNamespace).
//
// Callers wrap this in a tiny gin.HandlerFunc closure in their own glue
// code; doing so avoids any compile-time dep on the gin module from this
// package.
func (c *Client) GinMiddleware(gc GinLikeContext, provider UserProvider, opts ...MiddlewareOption) {
	if gc == nil {
		return
	}
	req := gc.Request()
	if req == nil {
		return
	}
	mc := resolveMiddlewareConfig(opts)
	traceID := extractTraceFromRequest(req)
	ctx := WithAbtestContextCacheTraceID(req.Context(), traceID)
	var abctx *AbtestContext
	realUser := false
	if provider == nil {
		abctx = c.EmptyAbtestContext()
	} else {
		experimentHashID, attrs, err := provider(req.Context(), req)
		if err != nil {
			c.logger.Error("tipsyabconfig: user provider failed; using empty abtest ctx", "err", err, "trace_id", traceID)
			abctx = c.EmptyAbtestContext()
		} else {
			abctx = c.AbtestContextFor(ctx, experimentHashID, attrs)
			realUser = true
		}
	}
	// Whitelist-gated prefetch: only for a real user ctx on an exactly matched
	// request path; empty defaultNamespace ⇒ no-op inside prefetch.
	if realUser && c.defaultNamespace != "" && mc.shouldPrefetch(req.URL.Path) {
		abctx.PrefetchConfigVersionFlatKvForNamespace(c.defaultNamespace)
	}
	gc.Set("abtest_ctx", abctx)
	gc.SetRequest(req.WithContext(WithAbtestContext(ctx, abctx)))
}

// GinCacheMiddleware is the adapter form of CacheMiddleware for gin-shaped
// contexts: it only installs an AbtestContext cache on the request ctx and
// sets the request back via gc.SetRequest. It takes no UserProvider, builds no
// AbtestContext, does not gc.Set("abtest_ctx", ...) and issues no RPC. See
// CacheMiddleware for the traceID rules (nil func / empty result / panic ⇒
// SDK-generated UUID) and for reuse of a cache already on the request.
//
// Pass the same adapter as for GinMiddleware (ginAdapter in the GinLikeContext
// doc). traceID receives gc.Request(). When the trace id lives on the gin
// context rather than on the request, close over the *gin.Context:
//
//	engine.Use(func(gc *gin.Context) {
//	    tipsyabconfig.GinCacheMiddleware(ginAdapter{gc}, func(*http.Request) string {
//	        return gc.GetString("trace")
//	    })
//	    gc.Next()
//	})
//
// As with GinMiddleware, handlers must pass c.Request.Context() (not the
// *gin.Context itself) to AbtestContextFor / AbtestContextForUID /
// HasAbtestContextCache, or enable gin's ContextWithFallback.
func GinCacheMiddleware(gc GinLikeContext, traceID func(*http.Request) string) {
	if gc == nil {
		return
	}
	req := gc.Request()
	if req == nil {
		return
	}
	ctx := WithAbtestContextCacheTraceID(req.Context(), cacheMiddlewareTraceID(traceID, req))
	gc.SetRequest(req.WithContext(ctx))
}
