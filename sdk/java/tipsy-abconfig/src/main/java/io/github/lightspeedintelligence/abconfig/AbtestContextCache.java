package io.github.lightspeedintelligence.abconfig;

import io.github.lightspeedintelligence.abconfig.proto.abtest.v1.Value;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;

/**
 * A request-scoped cache of {@link AbtestContext}s keyed by
 * "client + experimentHashId + attrs". Create one per inbound request (or per
 * task), pass it explicitly to every
 * {@link TipsyAbConfigClient#abtestContextFor(AbtestContextCache, String, Map)}
 * call within that request, then let it go out of scope at request end.
 *
 * <p>Within one cache, reads with the same client, the same
 * {@code experimentHashId} and wire-equivalent attrs get the SAME
 * {@link AbtestContext}, and therefore share its per-namespace memoised
 * {@code GetExperimentResult} results (at most one RPC per namespace). Reads
 * with different attrs get separate contexts and issue their own RPCs; the SDK
 * never merges attrs.
 *
 * <p>The cache also remembers, per client and {@code experimentHashId}, the
 * context it created FIRST for that pair;
 * {@link TipsyAbConfigClient#abtestContextForUid(AbtestContextCache, String)}
 * returns that one without comparing attrs.
 *
 * <p>"Equivalent attrs" is judged by what is sent on the wire, using the same
 * per-value encoding as the RPC (see
 * {@link TipsyAbConfigClient#newAbtestContext(String, Map)} for the supported types):
 * {@code null} and an empty map are equal; {@code Integer/Long/Short/Byte}
 * compare as 64-bit integers; {@code Float/Double} compare by their 64-bit
 * double bit pattern; entries with an unsupported value type (dropped on the
 * wire) are ignored; key order is irrelevant. Different wire types (e.g.
 * {@code 1}, {@code 1.0}, {@code "1"}, {@code true}) are never equal.
 *
 * <p>Every context created through one cache carries the cache's trace id:
 * the one given to {@link #AbtestContextCache(String)}, or a fresh UUID when it
 * is {@code null} / empty.
 *
 * <p>The cache has NO size bound and NO eviction: scope it to one request or
 * one task. A cache held by a long-lived object grows without limit and keeps
 * serving the experiment results it memoised first.
 *
 * <p>Safe for concurrent use by all threads participating in the same request;
 * passing it explicitly is fan-out safe. The thread-bound
 * {@code io.github.lightspeedintelligence.abconfig.web.AbtestContextHolder#getCache()}
 * is an optional convenience with the holder's fan-out caveat.
 */
public final class AbtestContextCache {

    private final String traceId;

    /**
     * Normalised key &rarr; context. Guarded by {@code synchronized(this)} on
     * every read/insert, matching {@link AbtestContext}'s locking style.
     */
    private final Map<Key, AbtestContext> contexts = new HashMap<>();

    /**
     * (client, uid) &rarr; the context created FIRST for that pair. Written only
     * when a new entry goes into {@link #contexts} and the pair has no index yet
     * (never overwritten; the cache never removes entries, so neither does the
     * index). Guarded by {@code synchronized(this)} like {@link #contexts}.
     */
    private final Map<UidKey, AbtestContext> firstByUid = new HashMap<>();

    /** Creates a cache whose contexts share a freshly generated UUID trace id. */
    public AbtestContextCache() {
        this(null);
    }

    /**
     * Creates a cache whose contexts all carry {@code traceId}. A {@code null}
     * or empty {@code traceId} &rArr; the SDK generates a fresh UUID.
     *
     * @param traceId the per-request trace id (may be {@code null} / empty)
     */
    public AbtestContextCache(String traceId) {
        this.traceId = (traceId == null || traceId.isEmpty())
                ? UUID.randomUUID().toString() : traceId;
    }

    /** The trace id every context created through this cache carries. */
    String traceId() {
        return traceId;
    }

    /**
     * Returns the cached context for {@code (client, experimentHashId, attrs)},
     * creating it on first use. Creation issues no RPC, so the critical section
     * holds no I/O. A created context stores a shallow copy of {@code attrs}
     * ({@code new HashMap<>}, which tolerates {@code null} values).
     */
    AbtestContext getOrCreate(
            TipsyAbConfigClient client, String experimentHashId, Map<String, Object> attrs) {
        String uid = experimentHashId == null ? "" : experimentHashId;
        Key key = new Key(client, uid, normalizeAttrs(attrs));
        synchronized (this) {
            AbtestContext abctx = contexts.get(key);
            if (abctx == null) {
                Map<String, Object> copy = attrs == null ? null : new HashMap<>(attrs);
                abctx = client.newAbtestContextInternal(uid, copy, traceId);
                contexts.put(key, abctx);
                firstByUid.putIfAbsent(new UidKey(client, uid), abctx);
            }
            return abctx;
        }
    }

    /**
     * Returns the context created first for {@code (client, experimentHashId)}
     * regardless of its attrs; when the cache holds none for that pair, gets or
     * creates the one for {@code (client, experimentHashId, empty attrs)} exactly
     * like {@link #getOrCreate}. No RPC is issued inside the critical section.
     */
    AbtestContext getOrCreateForUid(TipsyAbConfigClient client, String experimentHashId) {
        String uid = experimentHashId == null ? "" : experimentHashId;
        // The index lookup and the get-or-create must stay in ONE critical
        // section. Split in two, a concurrent getOrCreate(uid, attrs) could index
        // its context between them, and this call would return the empty-attrs
        // entry instead of the first-created one.
        synchronized (this) {
            AbtestContext first = firstByUid.get(new UidKey(client, uid));
            if (first != null) {
                return first;
            }
            return getOrCreate(client, uid, null);
        }
    }

    /**
     * Normalises {@code attrs} to its wire form: each entry encoded with
     * {@code AbtestContext.encodeValue}, unsupported values dropped (silently —
     * the RPC path already WARNs), sorted by key name. Entries are compared
     * structurally, so no key name or string value can collide with another.
     */
    static List<Attr> normalizeAttrs(Map<String, Object> attrs) {
        if (attrs == null || attrs.isEmpty()) {
            return List.of();
        }
        List<Attr> out = new ArrayList<>(attrs.size());
        for (Map.Entry<String, Object> e : attrs.entrySet()) {
            Value v = AbtestContext.encodeValue(e.getValue());
            if (v != null) {
                out.add(Attr.of(e.getKey(), v));
            }
        }
        out.sort(Comparator.comparing(Attr::name, Comparator.nullsFirst(Comparator.naturalOrder())));
        return out;
    }

    /**
     * One normalised attr: key name, wire type tag and wire value. {@code num}
     * holds the {@code i} value, the {@code d} value's
     * {@link Double#doubleToLongBits} pattern, or {@code 1}/{@code 0} for
     * {@code b}; {@code str} holds the {@code s} value.
     */
    record Attr(String name, Value.VCase tag, long num, String str) {
        static Attr of(String name, Value v) {
            return switch (v.getVCase()) {
                case S -> new Attr(name, Value.VCase.S, 0L, v.getS());
                case I -> new Attr(name, Value.VCase.I, v.getI(), null);
                case D -> new Attr(name, Value.VCase.D, Double.doubleToLongBits(v.getD()), null);
                case B -> new Attr(name, Value.VCase.B, v.getB() ? 1L : 0L, null);
                default -> throw new IllegalStateException("unset Value: " + v);
            };
        }
    }

    /** Cache key: the owning client by identity, the uid, and the normalised attrs. */
    private static final class Key {
        private final TipsyAbConfigClient client;
        private final String uid;
        private final List<Attr> attrs;
        private final int hash;

        Key(TipsyAbConfigClient client, String uid, List<Attr> attrs) {
            this.client = client;
            this.uid = uid;
            this.attrs = attrs;
            this.hash = 31 * (31 * System.identityHashCode(client) + uid.hashCode()) + attrs.hashCode();
        }

        @Override
        public boolean equals(Object o) {
            if (this == o) {
                return true;
            }
            if (!(o instanceof Key k)) {
                return false;
            }
            return client == k.client && uid.equals(k.uid) && attrs.equals(k.attrs);
        }

        @Override
        public int hashCode() {
            return hash;
        }
    }

    /** Index key: the owning client by identity and the uid. */
    private static final class UidKey {
        private final TipsyAbConfigClient client;
        private final String uid;
        private final int hash;

        UidKey(TipsyAbConfigClient client, String uid) {
            this.client = client;
            this.uid = uid;
            this.hash = 31 * System.identityHashCode(client) + uid.hashCode();
        }

        @Override
        public boolean equals(Object o) {
            if (this == o) {
                return true;
            }
            if (!(o instanceof UidKey k)) {
                return false;
            }
            return client == k.client && uid.equals(k.uid);
        }

        @Override
        public int hashCode() {
            return hash;
        }
    }
}
