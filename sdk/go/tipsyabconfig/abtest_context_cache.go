package tipsyabconfig

import (
	"cmp"
	"context"
	"encoding/binary"
	"maps"
	"math"
	"slices"
	"sync"

	abtestv1 "github.com/Lightspeed-Intelligence/tipsy-ab-config-sdk/api/gen/go/tipsy/abtest/v1"
	"github.com/google/uuid"
)

// abtestContextCacheCtxKey is the unexported key used to stash the
// AbtestContext cache on a ctx. Install one via WithAbtestContextCache.
type abtestContextCacheCtxKey struct{}

// abtestContextCache is the request-scoped AbtestContext cache: a small
// mutable table from (client, experimentHashID, canonical user attrs) to the
// AbtestContext built for that combination, so every read point in one request
// that asks for the same uid + wire-equivalent attrs shares one AbtestContext
// (and therefore its per-namespace memoised experiment results).
//
// It is unbounded and never evicts: one request only ever sees a handful of
// distinct combinations. It must therefore be installed per request / per task,
// never on a process-lifetime ctx.
type abtestContextCache struct {
	// installCtx is the ctx passed to WithAbtestContextCache. Every
	// AbtestContext the cache builds fetches under
	// context.WithoutCancel(installCtx): it keeps installCtx's values but not
	// its cancellation / deadline, so a read after the request ends (on a
	// context.WithoutCancel-derived ctx) still gets the real experiment result.
	// Each RPC is still bounded by Config.AbtestTimeout.
	installCtx context.Context
	// traceID is shared by every AbtestContext the cache builds. Always
	// non-empty: the installer falls back to uuid.New().String().
	traceID string

	mu      sync.Mutex
	entries map[abtestContextCacheKey]*AbtestContext
	// firstByUID indexes, per (client, experimentHashID), the first
	// AbtestContext the cache built for it — whatever its attrs. Written only
	// when an entry is created and never overwritten or deleted (the cache
	// never evicts), so AbtestContextForUID is an O(1) lookup that does not
	// depend on map iteration order.
	firstByUID map[abtestContextCacheUIDKey]*AbtestContext
}

// abtestContextCacheKey identifies one cache entry. Struct equality keeps the
// three parts apart; attrs is the length-prefixed canonical encoding built by
// abtestContextCacheAttrsKey.
type abtestContextCacheKey struct {
	owner            *Client
	experimentHashID string
	attrs            string
}

// abtestContextCacheUIDKey identifies one firstByUID entry: an
// abtestContextCacheKey without the attrs part.
type abtestContextCacheUIDKey struct {
	owner            *Client
	experimentHashID string
}

// WithAbtestContextCache returns a child of ctx carrying a fresh AbtestContext
// cache with an SDK-generated trace id. Afterwards every
// Client.AbtestContextFor call on ctx (or on anything derived from it) with the
// same experimentHashID and wire-equivalent userAttrs returns the same
// AbtestContext, so the request issues at most one GetExperimentResult RPC per
// namespace per distinct (experimentHashID, userAttrs). Different attrs get
// different AbtestContexts; the SDK never merges attrs.
//
// When ctx already carries a cache, ctx is returned unchanged (the existing
// cache, its entries and its trace id stay in effect).
//
// Install the cache per inbound request or per task. It has no size bound and
// lives as long as the ctx holding it; a task that outlives the request (for
// example one started on context.WithoutCancel(r.Context())) keeps using the
// request's cache and its memoised results — start such tasks from a fresh
// ctx, or use NewAbtestContext directly. Middleware / GinMiddleware install a
// cache automatically; CacheMiddleware / GinCacheMiddleware install one and do
// nothing else.
func WithAbtestContextCache(ctx context.Context) context.Context {
	return WithAbtestContextCacheTraceID(ctx, "")
}

// WithAbtestContextCacheTraceID is WithAbtestContextCache with an explicit
// trace id shared by every AbtestContext the cache builds (and every
// GetExperimentResult RPC they issue). Empty traceID ⇒ the SDK generates a
// fresh uuid.New().String(). When ctx already carries a cache, ctx is returned
// unchanged and traceID has no effect.
func WithAbtestContextCacheTraceID(ctx context.Context, traceID string) context.Context {
	if ctx == nil {
		ctx = context.Background()
	}
	if abtestContextCacheFrom(ctx) != nil {
		return ctx
	}
	if traceID == "" {
		traceID = uuid.New().String()
	}
	return context.WithValue(ctx, abtestContextCacheCtxKey{}, &abtestContextCache{
		installCtx: ctx,
		traceID:    traceID,
		entries:    make(map[abtestContextCacheKey]*AbtestContext, 1),
		firstByUID: make(map[abtestContextCacheUIDKey]*AbtestContext, 1),
	})
}

// HasAbtestContextCache reports whether ctx carries an AbtestContext cache
// (installed on it or on a ctx it derives from; see WithAbtestContextCache).
// It returns false for a ctx without a cache and for a nil ctx, and never
// installs or builds anything.
//
// Use it when the no-cache path needs something AbtestContextFor does not do
// there, e.g. building the AbtestContext through NewAbtestContextWithTraceID to
// keep a business trace id.
func HasAbtestContextCache(ctx context.Context) bool {
	return abtestContextCacheFrom(ctx) != nil
}

// abtestContextCacheFrom returns the cache installed on ctx, or nil.
func abtestContextCacheFrom(ctx context.Context) *abtestContextCache {
	if ctx == nil {
		return nil
	}
	v, _ := ctx.Value(abtestContextCacheCtxKey{}).(*abtestContextCache)
	return v
}

// AbtestContextFor returns the AbtestContext for (experimentHashID, userAttrs)
// from the cache installed on ctx (see WithAbtestContextCache), creating and
// caching it on first use. Same experimentHashID + wire-equivalent userAttrs ⇒
// the same AbtestContext for this client; it never issues an RPC itself.
//
// "Wire-equivalent" means the attrs encode to the same GetExperimentResult
// user_attrs: nil and an empty map are equal; int / int32 / int64 with the same
// value are equal; float32 / float64 are equal when their float64 values are
// bit-identical; values of unsupported types are dropped (as on the wire).
// Integers, floats, strings and bools never equal each other.
//
// An AbtestContext built by the cache:
//   - stores a shallow copy of userAttrs, so later changes to the caller's map
//     do not affect it (a changed map maps to another AbtestContext);
//   - uses the cache's trace id;
//   - fetches under context.WithoutCancel(the ctx the cache was installed
//     on): experiment RPCs keep that ctx's values but do not follow the
//     request's cancellation or deadline, only Config.AbtestTimeout. The ctx
//     passed to GetConfig* still bounds how long each read waits.
//
// Otherwise it behaves exactly like a NewAbtestContext result (lazy per-ns
// fetch, concurrent first-access dedup, the ""/"0" no-user short-circuit,
// Prefetch*).
//
// Without a cache on ctx, AbtestContextFor is NewAbtestContext(ctx,
// experimentHashID, userAttrs): a fresh AbtestContext per call.
func (c *Client) AbtestContextFor(ctx context.Context, experimentHashID string, userAttrs map[string]any) *AbtestContext {
	cache := abtestContextCacheFrom(ctx)
	if cache == nil {
		return c.NewAbtestContext(ctx, experimentHashID, userAttrs)
	}
	key := abtestContextCacheKey{
		owner:            c,
		experimentHashID: experimentHashID,
		attrs:            abtestContextCacheAttrsKey(userAttrs),
	}
	cache.mu.Lock()
	defer cache.mu.Unlock()
	return cache.getOrCreateLocked(key, userAttrs)
}

// AbtestContextForUID returns an AbtestContext for experimentHashID from the
// cache installed on ctx (see WithAbtestContextCache) without looking at user
// attrs: when the cache already holds AbtestContexts this client built for
// experimentHashID, it returns the one built first — whatever attrs that one
// carries — and keeps returning it for the rest of the request. When it holds
// none, the AbtestContext for (experimentHashID, empty attrs) is created and
// cached, so a later AbtestContextFor(ctx, experimentHashID, nil) returns this
// same one. It never issues an RPC itself.
//
// The returned AbtestContext may therefore carry the attrs of another read
// point. Use AbtestContextForUID only for experiments that do not gate
// enrollment on user attrs and group purely by uid ratio or whitelist; for
// those the attrs do not change the result, so the read can borrow whatever
// the request already fetched. Reads that depend on attrs must use
// AbtestContextFor with their own attrs.
//
// AbtestContexts built by another Client are never returned. The ""/"0"
// no-user short-circuit applies as with AbtestContextFor.
//
// Without a cache on ctx, AbtestContextForUID is NewAbtestContext(ctx,
// experimentHashID, nil): a fresh AbtestContext per call.
func (c *Client) AbtestContextForUID(ctx context.Context, experimentHashID string) *AbtestContext {
	cache := abtestContextCacheFrom(ctx)
	if cache == nil {
		return c.NewAbtestContext(ctx, experimentHashID, nil)
	}
	cache.mu.Lock()
	defer cache.mu.Unlock()
	if abctx, ok := cache.firstByUID[abtestContextCacheUIDKey{owner: c, experimentHashID: experimentHashID}]; ok {
		return abctx
	}
	return cache.getOrCreateLocked(abtestContextCacheKey{owner: c, experimentHashID: experimentHashID}, nil)
}

// getOrCreateLocked returns the entry for key, building it from userAttrs (the
// attrs key.attrs was derived from) on first use. A new entry also becomes the
// firstByUID entry of its (client, experimentHashID) when there is none yet.
// The caller must hold cache.mu.
func (cache *abtestContextCache) getOrCreateLocked(key abtestContextCacheKey, userAttrs map[string]any) *AbtestContext {
	if abctx, ok := cache.entries[key]; ok {
		return abctx
	}
	// Pure-create, no RPC: nothing under the lock blocks on I/O.
	abctx := key.owner.newAbtestContext(context.WithoutCancel(cache.installCtx), key.experimentHashID, maps.Clone(userAttrs), cache.traceID)
	cache.entries[key] = abctx
	uidKey := abtestContextCacheUIDKey{owner: key.owner, experimentHashID: key.experimentHashID}
	if _, ok := cache.firstByUID[uidKey]; !ok {
		cache.firstByUID[uidKey] = abctx
	}
	return abctx
}

// abtestContextCacheAttrsKey canonicalises userAttrs into the attrs part of a
// cache key. Each attr goes through encodeValue — the same rule the RPC uses —
// so "same key" and "same on the wire" are one decision; attrs encodeValue
// rejects are dropped (silently: the RPC path already WARNs). The surviving
// entries are sorted by name and appended as
//
//	uvarint(len(name)) name tag payload
//
// where tag is the wire oneof ('s', 'b', 'i', 'd') and payload is
// uvarint(len)+bytes for 's', one byte for 'b', and 8 big-endian bytes for 'i'
// (int64) and 'd' (math.Float64bits). Every variable-length part is length
// prefixed and every fixed part has a tag-determined width, so the encoding
// cannot be ambiguous whatever bytes names and values contain.
func abtestContextCacheAttrsKey(userAttrs map[string]any) string {
	if len(userAttrs) == 0 {
		return ""
	}
	type attr struct {
		name string
		val  *abtestv1.Value
	}
	encoded := make([]attr, 0, len(userAttrs))
	for name, v := range userAttrs {
		if val := encodeValue(v); val != nil {
			encoded = append(encoded, attr{name: name, val: val})
		}
	}
	slices.SortFunc(encoded, func(a, b attr) int { return cmp.Compare(a.name, b.name) })
	var buf []byte
	for _, a := range encoded {
		buf = binary.AppendUvarint(buf, uint64(len(a.name)))
		buf = append(buf, a.name...)
		switch x := a.val.V.(type) {
		case *abtestv1.Value_S:
			buf = append(buf, 's')
			buf = binary.AppendUvarint(buf, uint64(len(x.S)))
			buf = append(buf, x.S...)
		case *abtestv1.Value_B:
			buf = append(buf, 'b')
			if x.B {
				buf = append(buf, 1)
			} else {
				buf = append(buf, 0)
			}
		case *abtestv1.Value_I:
			buf = append(buf, 'i')
			buf = binary.BigEndian.AppendUint64(buf, uint64(x.I))
		case *abtestv1.Value_D:
			buf = append(buf, 'd')
			buf = binary.BigEndian.AppendUint64(buf, math.Float64bits(x.D))
		}
	}
	return string(buf)
}
