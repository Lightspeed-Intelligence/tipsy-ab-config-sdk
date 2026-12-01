package io.github.lightspeedintelligence.abconfig;

import static org.junit.jupiter.api.Assertions.assertDoesNotThrow;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNotSame;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertTrue;

import io.github.lightspeedintelligence.abconfig.AbtestTestSupport.NsCache;
import io.github.lightspeedintelligence.abconfig.proto.abtest.v1.GetExperimentResultRequest;
import io.github.lightspeedintelligence.abconfig.proto.abtest.v1.Value;
import java.time.Duration;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;
import java.util.stream.Stream;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;

/**
 * Tests for {@link AbtestContextCache} and
 * {@link TipsyAbConfigClient#abtestContextFor(AbtestContextCache, String, Map)}
 * (design "SDK 请求内按 uid + 条件复用 AbtestContext", scenarios S1–S7, S9, S11,
 * S13, S14; S10 lives in the {@code web} package tests).
 *
 * <p>RPC counts and request attrs are observed through the call-counting
 * {@link AbtestTestSupport.FakeAbtestService}.
 */
final class AbtestContextCacheTest {

    private static final String NS = "checkout";
    private static final Duration WAIT = Duration.ofSeconds(10);

    private AbtestTestSupport h;

    @BeforeEach
    void setUp() {
        h = newHarness(Duration.ofSeconds(2));
    }

    @AfterEach
    void tearDown() {
        if (h != null) {
            h.close();
        }
    }

    private static AbtestTestSupport newHarness(Duration abtestTimeout) {
        NsCache cache = new NsCache(2, 2)
                .key("color", 7L, Map.of(7L, "blue", 9L, "gold"))
                .key("size", 4L, Map.of(4L, "M", 6L, "L"));
        return AbtestTestSupport.newBuilder()
                .namespaces(NS)
                .snapshot(NS, cache)
                .abtestConfigFlatKv(NS, Map.of("color", 9L, "size", 6L))
                .abtestTimeout(abtestTimeout)
                .build();
    }

    /** A mutable map from alternating key/value pairs; values may be {@code null}. */
    private static Map<String, Object> attrs(Object... kv) {
        Map<String, Object> m = new LinkedHashMap<>();
        for (int i = 0; i < kv.length; i += 2) {
            m.put((String) kv[i], kv[i + 1]);
        }
        return m;
    }

    private static Value s(String v) {
        return Value.newBuilder().setS(v).build();
    }

    private static Value i(long v) {
        return Value.newBuilder().setI(v).build();
    }

    private List<GetExperimentResultRequest> requests() {
        return new ArrayList<>(h.abtest.requests);
    }

    // ------------------------------------------------------------------
    // S1: same uid + attrs -> same abctx -> one RPC for two keys.
    // ------------------------------------------------------------------

    @Test
    @DisplayName("S1: same uid + attrs twice -> same abctx; two keys of one ns -> 1 RPC")
    void s1SameUidSameAttrsSharesContext() {
        AbtestContextCache cache = new AbtestContextCache();
        AbtestContext a = h.client.abtestContextFor(cache, "u-1", attrs("plan", "pro"));
        AbtestContext b = h.client.abtestContextFor(cache, "u-1", attrs("plan", "pro"));
        assertSame(a, b, "same uid + same attrs -> the same AbtestContext");

        assertEquals("gold", h.client.getConfig(a, NS, "color", "DEF"));
        assertEquals("L", h.client.getConfig(b, NS, "size", "DEF"));
        assertEquals(1, h.abtest.callsFor(NS), "two dynamic keys of one ns -> exactly 1 RPC");
    }

    @Test
    @DisplayName("S1: a cached abctx keeps the explicit prefetch behaviour (prefetch + read -> 1 RPC)")
    void s1CachedContextSupportsPrefetch() {
        AbtestContextCache cache = new AbtestContextCache();
        AbtestContext a = h.client.abtestContextFor(cache, "u-1", attrs("plan", "pro"));
        assertEquals(0, h.abtest.totalCalls.get(), "creating through the cache issues no RPC");
        a.prefetchConfigVersionFlatKvForNamespace(NS);
        assertTrue(AbtestTestSupport.awaitTrue(() -> h.abtest.callsFor(NS) >= 1, WAIT));
        AbtestContext again = h.client.abtestContextFor(cache, "u-1", attrs("plan", "pro"));
        assertEquals("gold", h.client.getConfig(again, NS, "color", "DEF"));
        assertEquals(1, h.abtest.callsFor(NS));
    }

    // ------------------------------------------------------------------
    // S2: different attrs -> separate abctx, separate RPCs, no merging.
    // ------------------------------------------------------------------

    @Test
    @DisplayName("S2: attrs A, B, A, B -> A twice the same, B twice the same, 2 RPCs with matching attrs")
    void s2DifferentAttrsSeparateContexts() {
        AbtestContextCache cache = new AbtestContextCache();
        Map<String, Object> condA = attrs("plan", "pro");
        Map<String, Object> condB = attrs("plan", "free", "age", 30);

        AbtestContext a1 = h.client.abtestContextFor(cache, "u-1", condA);
        h.client.getConfig(a1, NS, "color", "DEF");
        AbtestContext b1 = h.client.abtestContextFor(cache, "u-1", condB);
        h.client.getConfig(b1, NS, "color", "DEF");
        AbtestContext a2 = h.client.abtestContextFor(cache, "u-1", condA);
        h.client.getConfig(a2, NS, "color", "DEF");
        AbtestContext b2 = h.client.abtestContextFor(cache, "u-1", condB);
        h.client.getConfig(b2, NS, "color", "DEF");

        assertSame(a1, a2, "attrs A -> the same abctx both times");
        assertSame(b1, b2, "attrs B -> the same abctx both times");
        assertNotSame(a1, b1, "attrs A and B never share an abctx");
        assertEquals(2, h.abtest.callsFor(NS), "one RPC per distinct attrs, no merging");

        List<GetExperimentResultRequest> reqs = requests();
        assertEquals(Map.of("plan", s("pro")), reqs.get(0).getUserAttrsMap(),
                "the first RPC carries exactly attrs A");
        assertEquals(Map.of("plan", s("free"), "age", i(30)), reqs.get(1).getUserAttrsMap(),
                "the second RPC carries exactly attrs B");
    }

    // ------------------------------------------------------------------
    // S3: wire-equivalent attrs -> same abctx (table-driven).
    // ------------------------------------------------------------------

    static Stream<Arguments> equivalentAttrs() {
        return Stream.of(
                Arguments.of("null vs empty map", null, attrs()),
                Arguments.of("Integer vs Long", attrs("n", 1), attrs("n", 1L)),
                Arguments.of("Integer vs Short", attrs("n", 1), attrs("n", (short) 1)),
                Arguments.of("Integer vs Byte", attrs("n", 1), attrs("n", (byte) 1)),
                Arguments.of("Long vs Short", attrs("n", 1L), attrs("n", (short) 1)),
                Arguments.of("Long vs Byte", attrs("n", 1L), attrs("n", (byte) 1)),
                Arguments.of("Short vs Byte", attrs("n", (short) -5), attrs("n", (byte) -5)),
                Arguments.of("Float vs Double (0.5)", attrs("f", 0.5f), attrs("f", 0.5d)),
                Arguments.of("key order", attrs("a", 1, "b", "x", "c", true),
                        attrs("c", true, "b", "x", "a", 1)),
                Arguments.of("extra list-valued key", attrs("a", 1),
                        attrs("a", 1, "tags", List.of("x", "y"))),
                Arguments.of("extra null-valued key", attrs("a", 1), attrs("a", 1, "z", null)),
                Arguments.of("extra unsupported key vs null attrs", null,
                        attrs("obj", new Object())),
                Arguments.of("mixed types + order", attrs("a", 7, "b", 0.25f, "c", "s", "d", false),
                        attrs("d", false, "c", "s", "b", 0.25d, "a", 7L)));
    }

    @ParameterizedTest(name = "S3 equivalent: {0}")
    @MethodSource("equivalentAttrs")
    void s3EquivalentAttrsShareContext(String name, Map<String, Object> x, Map<String, Object> y) {
        AbtestContextCache cache = new AbtestContextCache();
        AbtestContext ax = h.client.abtestContextFor(cache, "u-1", x);
        AbtestContext ay = h.client.abtestContextFor(cache, "u-1", y);
        assertSame(ax, ay, name + ": wire-equivalent attrs -> the same abctx");

        h.client.getConfig(ax, NS, "color", "DEF");
        h.client.getConfig(ay, NS, "color", "DEF");
        assertEquals(1, h.abtest.callsFor(NS), name + ": one RPC for both reads");
    }

    // ------------------------------------------------------------------
    // S4: wire-different attrs -> different abctx (table-driven, incl. N-3).
    // ------------------------------------------------------------------

    static Stream<Arguments> differentAttrs() {
        return Stream.of(
                // Same key, the four wire types pairwise.
                Arguments.of("int 1 vs double 1.0", attrs("k", 1), attrs("k", 1.0)),
                Arguments.of("int 1 vs string \"1\"", attrs("k", 1), attrs("k", "1")),
                Arguments.of("int 1 vs bool true", attrs("k", 1), attrs("k", true)),
                Arguments.of("double 1.0 vs string \"1\"", attrs("k", 1.0), attrs("k", "1")),
                Arguments.of("double 1.0 vs bool true", attrs("k", 1.0), attrs("k", true)),
                Arguments.of("string \"1\" vs bool true", attrs("k", "1"), attrs("k", true)),
                Arguments.of("int 0 vs bool false", attrs("k", 0), attrs("k", false)),
                Arguments.of("string \"\" vs bool false", attrs("k", ""), attrs("k", false)),
                // Float widening changes the value: 0.1f != 0.1d on the wire.
                Arguments.of("Float 0.1f vs Double 0.1", attrs("k", 0.1f), attrs("k", 0.1d)),
                // Key sets / values.
                Arguments.of("different key name", attrs("a", 1), attrs("b", 1)),
                Arguments.of("extra supported key", attrs("a", 1), attrs("a", 1, "b", 1)),
                Arguments.of("null vs one empty-string attr", null, attrs("a", "")),
                Arguments.of("int value differs", attrs("a", 1), attrs("a", 2)),
                Arguments.of("string value differs", attrs("a", "x"), attrs("a", "y")),
                Arguments.of("bool value differs", attrs("a", true), attrs("a", false)),
                Arguments.of("double value differs", attrs("a", 0.1), attrs("a", 0.2)),
                // N-3: separator characters inside key names / string values.
                Arguments.of("'=' moved across key/value", attrs("a=b", "c"), attrs("a", "b=c")),
                Arguments.of("',' + '=' forge a second entry", attrs("a", "x,b=y"),
                        attrs("a", "x", "b", "y")),
                Arguments.of("NUL moved across key/value", attrs("a\u0000b", "c"),
                        attrs("a", "b\u0000c")),
                Arguments.of("NUL forges a second entry", attrs("a", "x\u0000b\u0000y"),
                        attrs("a", "x", "b", "y")),
                Arguments.of("':' moved across key/value", attrs("a:s", "1"), attrs("a", "s:1")),
                Arguments.of("'|' and ';' separators", attrs("a", "b|c;d"),
                        attrs("a", "b", "c;d", "")),
                Arguments.of("NUL value vs empty value", attrs("a", "\u0000"), attrs("a", "")),
                Arguments.of("type tag text inside value", attrs("a", "i1"), attrs("a", 1)));
    }

    @ParameterizedTest(name = "S4 different: {0}")
    @MethodSource("differentAttrs")
    void s4DifferentAttrsSeparateContexts(String name, Map<String, Object> x, Map<String, Object> y) {
        AbtestContextCache cache = new AbtestContextCache();
        AbtestContext ax = h.client.abtestContextFor(cache, "u-1", x);
        AbtestContext ay = h.client.abtestContextFor(cache, "u-1", y);
        assertNotSame(ax, ay, name + ": wire-different attrs -> different abctx");
        assertSame(ax, h.client.abtestContextFor(cache, "u-1", x), name + ": x is still cached");
        assertSame(ay, h.client.abtestContextFor(cache, "u-1", y), name + ": y is still cached");
    }

    // ------------------------------------------------------------------
    // S5: different uid, same attrs -> different abctx.
    // ------------------------------------------------------------------

    @Test
    @DisplayName("S5: different uid, same attrs -> different abctx, one RPC each")
    void s5DifferentUidSeparateContexts() {
        AbtestContextCache cache = new AbtestContextCache();
        AbtestContext a = h.client.abtestContextFor(cache, "u-1", attrs("plan", "pro"));
        AbtestContext b = h.client.abtestContextFor(cache, "u-2", attrs("plan", "pro"));
        assertNotSame(a, b);
        assertEquals("u-1", a.experimentHashId());
        assertEquals("u-2", b.experimentHashId());
        h.client.getConfig(a, NS, "color", "DEF");
        h.client.getConfig(b, NS, "color", "DEF");
        assertEquals(2, h.abtest.callsFor(NS));
    }

    // ------------------------------------------------------------------
    // S6: no cache -> a fresh abctx every call, same as newAbtestContext.
    // ------------------------------------------------------------------

    @Test
    @DisplayName("S6: null cache -> a fresh abctx per call; reads behave like newAbtestContext")
    void s6NullCacheCreatesFreshContexts() {
        AbtestContext a = h.client.abtestContextFor(null, "u-1", attrs("plan", "pro"));
        AbtestContext b = h.client.abtestContextFor(null, "u-1", attrs("plan", "pro"));
        assertNotNull(a);
        assertNotSame(a, b, "without a cache every call creates a new abctx");
        assertNotEquals(a.traceId(), b.traceId(), "each fresh abctx gets its own trace id");
        assertDoesNotThrow(() -> UUID.fromString(a.traceId()));

        AbtestContext manual = h.client.newAbtestContext("u-1", attrs("plan", "pro"));
        assertEquals(h.client.getConfig(manual, NS, "color", "DEF"),
                h.client.getConfig(a, NS, "color", "DEF"));
        assertEquals("gold", h.client.getConfig(b, NS, "color", "DEF"));
        assertEquals(3, h.abtest.callsFor(NS), "three independent abctx -> three RPCs");
        for (GetExperimentResultRequest r : requests()) {
            assertEquals(Map.of("plan", s("pro")), r.getUserAttrsMap());
        }
    }

    @Test
    @DisplayName("S6: null cache passes attrs through like newAbtestContext (aliased, not copied)")
    void s6NullCacheMatchesNewAbtestContextAttrs() {
        Map<String, Object> m = attrs("plan", "pro");
        AbtestContext a = h.client.abtestContextFor(null, "u-1", m);
        m.put("plan", "free");
        assertEquals("free", a.userInfo().attrs().get("plan"),
                "the no-cache path is exactly newAbtestContext (which aliases attrs)");
        assertEquals(Map.of(), h.client.abtestContextFor(null, "u-1", null).userInfo().attrs());
    }

    // ------------------------------------------------------------------
    // S7: concurrent first access from many threads -> one abctx, one RPC.
    // ------------------------------------------------------------------

    @Test
    @DisplayName("S7: 16 threads concurrently first-call abtestContextFor + read -> one abctx, 1 RPC")
    void s7ConcurrentFirstAccessSharesContext() throws Exception {
        h.close();
        h = newHarness(Duration.ofSeconds(30)); // never let the gated RPC deadline-fail
        final int n = 16;
        CountDownLatch gate = new CountDownLatch(1);
        h.abtest.releaseGate = gate;

        AbtestContextCache cache = new AbtestContextCache();
        CountDownLatch ready = new CountDownLatch(n);
        CountDownLatch go = new CountDownLatch(1);
        ExecutorService pool = Executors.newFixedThreadPool(n);
        AtomicReference<Throwable> firstError = new AtomicReference<>();
        AbtestContext[] seen = new AbtestContext[n];
        String[] values = new String[n];
        try {
            for (int t = 0; t < n; t++) {
                final int idx = t;
                pool.submit(() -> {
                    ready.countDown();
                    try {
                        go.await();
                        // Each thread builds its own, wire-equivalent map.
                        Map<String, Object> cond = new HashMap<>();
                        cond.put("plan", "pro");
                        cond.put("level", idx % 2 == 0 ? (Object) 3 : (Object) 3L);
                        AbtestContext abctx = h.client.abtestContextFor(cache, "u-1", cond);
                        seen[idx] = abctx;
                        values[idx] = h.client.getConfig(abctx, NS, "color", "DEF");
                    } catch (Throwable e) {
                        firstError.compareAndSet(null, e);
                    }
                });
            }
            assertTrue(ready.await(5, TimeUnit.SECONDS), "all workers should be ready");
            go.countDown();
            assertTrue(AbtestTestSupport.awaitTrue(() -> h.abtest.callsFor(NS) >= 1, WAIT),
                    "the single RPC should reach the server");
            gate.countDown();
        } finally {
            gate.countDown();
            pool.shutdown();
            assertTrue(pool.awaitTermination(15, TimeUnit.SECONDS), "workers should finish");
        }

        assertNull(firstError.get(), "no worker should fail: " + firstError.get());
        for (int t = 0; t < n; t++) {
            assertSame(seen[0], seen[t], "every thread gets the same abctx");
            assertEquals("gold", values[t]);
        }
        assertEquals(1, h.abtest.callsFor(NS), "one RPC for all concurrent first accessors");
        assertEquals(1, h.abtest.totalCalls.get());
    }

    // ------------------------------------------------------------------
    // S9: one trace id for every abctx of a cache.
    // ------------------------------------------------------------------

    @Test
    @DisplayName("S9: given trace id -> every abctx of the cache carries it, on the wire too")
    void s9GivenTraceIdSharedByAllContexts() {
        AbtestContextCache cache = new AbtestContextCache("trace-s9");
        AbtestContext a = h.client.abtestContextFor(cache, "u-1", attrs("plan", "pro"));
        AbtestContext b = h.client.abtestContextFor(cache, "u-1", attrs("plan", "free"));
        AbtestContext c = h.client.abtestContextFor(cache, "u-2", null);
        assertEquals("trace-s9", a.traceId());
        assertEquals("trace-s9", b.traceId());
        assertEquals("trace-s9", c.traceId());

        h.client.getConfig(a, NS, "color", "DEF");
        h.client.getConfig(b, NS, "color", "DEF");
        h.client.getConfig(c, NS, "color", "DEF");
        assertEquals(3, h.abtest.callsFor(NS));
        for (GetExperimentResultRequest r : requests()) {
            assertEquals("trace-s9", r.getTraceId(), "every RPC carries the cache's trace id");
        }
    }

    @Test
    @DisplayName("S9: no / null / empty trace id -> a UUID generated at construction, shared by the cache")
    void s9GeneratedTraceIdSharedByAllContexts() {
        for (AbtestContextCache cache : List.of(
                new AbtestContextCache(), new AbtestContextCache(null), new AbtestContextCache(""))) {
            String tid = cache.traceId();
            assertDoesNotThrow(() -> UUID.fromString(tid), "generated trace id is a UUID: " + tid);
            AbtestContext a = h.client.abtestContextFor(cache, "u-1", attrs("plan", "pro"));
            AbtestContext b = h.client.abtestContextFor(cache, "u-1", attrs("plan", "free"));
            assertEquals(tid, a.traceId());
            assertEquals(tid, b.traceId());
        }
        assertNotEquals(new AbtestContextCache().traceId(), new AbtestContextCache().traceId(),
                "each cache generates its own trace id");
    }

    // ------------------------------------------------------------------
    // S11: the cached abctx keeps a snapshot of the caller's attrs (N-5).
    // ------------------------------------------------------------------

    @Test
    @DisplayName("S11: caller mutates its attrs map after For -> abctx keeps the old attrs; new For -> new abctx")
    void s11CallerMutationDoesNotLeakIntoCachedContext() {
        AbtestContextCache cache = new AbtestContextCache();
        Map<String, Object> m = attrs("plan", "pro");
        AbtestContext a = h.client.abtestContextFor(cache, "u-1", m);
        m.put("plan", "free");
        m.put("age", 30);

        assertEquals(Map.of("plan", "pro"), a.userInfo().attrs(), "the abctx keeps a shallow copy");
        h.client.getConfig(a, NS, "color", "DEF");
        assertEquals(Map.of("plan", s("pro")), requests().get(0).getUserAttrsMap(),
                "the RPC carries the attrs as of the For call");

        AbtestContext b = h.client.abtestContextFor(cache, "u-1", m);
        assertNotSame(a, b, "the mutated map is a different condition");
        h.client.getConfig(b, NS, "color", "DEF");
        assertEquals(Map.of("plan", s("free"), "age", i(30)), requests().get(1).getUserAttrsMap());
    }

    @Test
    @DisplayName("N-5: attrs with a null value are copied without NPE and match the map without that key")
    void n5NullValuedAttrIsCopiedWithoutNpe() {
        AbtestContextCache cache = new AbtestContextCache();
        Map<String, Object> withNull = attrs("plan", "pro", "nickname", null);
        AbtestContext a = assertDoesNotThrow(() -> h.client.abtestContextFor(cache, "u-1", withNull));
        assertTrue(a.userInfo().attrs().containsKey("nickname"), "the null-valued entry is kept in the copy");
        assertNull(a.userInfo().attrs().get("nickname"));
        assertSame(a, h.client.abtestContextFor(cache, "u-1", attrs("plan", "pro")));
        assertEquals("gold", h.client.getConfig(a, NS, "color", "DEF"));
        assertEquals(Map.of("plan", s("pro")), requests().get(0).getUserAttrsMap(),
                "the null value is dropped on the wire as before");
    }

    // ------------------------------------------------------------------
    // S13: two clients sharing one cache never share an abctx.
    // ------------------------------------------------------------------

    @Test
    @DisplayName("S13: two clients, one cache, same uid + attrs -> each client gets its own abctx")
    void s13TwoClientsGetSeparateContexts() {
        try (AbtestTestSupport other = newHarness(Duration.ofSeconds(2))) {
            AbtestContextCache cache = new AbtestContextCache();
            AbtestContext mine = h.client.abtestContextFor(cache, "u-1", attrs("plan", "pro"));
            AbtestContext theirs = other.client.abtestContextFor(cache, "u-1", attrs("plan", "pro"));
            assertNotSame(mine, theirs, "abctx is bound to the client that created it");
            assertSame(mine, h.client.abtestContextFor(cache, "u-1", attrs("plan", "pro")));
            assertSame(theirs, other.client.abtestContextFor(cache, "u-1", attrs("plan", "pro")));

            assertEquals("gold", h.client.getConfig(mine, NS, "color", "DEF"));
            assertEquals("gold", other.client.getConfig(theirs, NS, "color", "DEF"));
            assertEquals(1, h.abtest.callsFor(NS), "the first client's abctx RPCs through its own client");
            assertEquals(1, other.abtest.callsFor(NS), "the second client's abctx RPCs through its own client");
        }
    }

    // ------------------------------------------------------------------
    // S14: no-user uid -> no RPC, full release. N-4: null uid -> "".
    // ------------------------------------------------------------------

    @Test
    @DisplayName("S14: uid \"\" / \"0\" -> abctx returned, reads issue no RPC and resolve to full release")
    void s14NoUserUidShortCircuits() {
        AbtestContextCache cache = new AbtestContextCache();
        for (String uid : new String[] {"", "0"}) {
            AbtestContext a = h.client.abtestContextFor(cache, uid, attrs("plan", "pro"));
            assertNotNull(a);
            assertEquals("blue", h.client.getConfig(a, NS, "color", "DEF"), "full release for uid=" + uid);
            assertEquals("M", h.client.getConfig(a, NS, "size", "DEF"));
        }
        assertEquals(0, h.abtest.totalCalls.get(), "no-user uids never issue an RPC");
    }

    @Test
    @DisplayName("N-4: null uid normalises to \"\" before keying (same abctx as \"\", no NPE)")
    void n4NullUidNormalisesToEmpty() {
        AbtestContextCache cache = new AbtestContextCache();
        AbtestContext a = assertDoesNotThrow(() -> h.client.abtestContextFor(cache, null, null));
        assertEquals("", a.experimentHashId());
        assertSame(a, h.client.abtestContextFor(cache, "", Map.of()));
        assertNotSame(a, h.client.abtestContextFor(cache, "0", Map.of()), "\"0\" is a different uid");
        assertEquals("blue", h.client.getConfig(a, NS, "color", "DEF"));
        assertEquals(0, h.abtest.totalCalls.get());
    }
}
