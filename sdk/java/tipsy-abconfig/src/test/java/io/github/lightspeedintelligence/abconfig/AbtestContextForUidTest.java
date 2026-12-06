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
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;

/**
 * Tests for
 * {@link TipsyAbConfigClient#abtestContextForUid(AbtestContextCache, String)}
 * (design "SDK 按 uid 取 abctx", scenarios S1–S7; S8 lives in the {@code web}
 * package tests).
 *
 * <p>RPC counts and request attrs are observed through the call-counting
 * {@link AbtestTestSupport.FakeAbtestService}.
 */
final class AbtestContextForUidTest {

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

    /** A mutable map from alternating key/value pairs. */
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

    private List<GetExperimentResultRequest> requests() {
        return new ArrayList<>(h.abtest.requests);
    }

    // ------------------------------------------------------------------
    // S1: one abctx for the uid -> ForUid returns it, no new abctx, no RPC.
    // ------------------------------------------------------------------

    @Test
    @DisplayName("S1: cache holds (uid, attrs A) -> abtestContextForUid returns it, no new abctx, no RPC")
    void s1ReturnsTheOnlyContextOfTheUid() {
        AbtestContextCache cache = new AbtestContextCache();
        AbtestContext a = h.client.abtestContextFor(cache, "u-1", attrs("plan", "pro"));
        assertEquals("gold", h.client.getConfig(a, NS, "color", "DEF"));
        assertEquals(1, h.abtest.callsFor(NS));

        AbtestContext byUid = h.client.abtestContextForUid(cache, "u-1");
        assertSame(a, byUid, "the uid's only abctx is returned, attrs are not compared");
        assertEquals(Map.of("plan", "pro"), byUid.userInfo().attrs(), "it keeps the attrs it was created with");
        assertEquals(1, h.abtest.totalCalls.get(), "abtestContextForUid itself issues no RPC");

        assertEquals("L", h.client.getConfig(byUid, NS, "size", "DEF"));
        assertEquals(1, h.abtest.totalCalls.get(), "the read reuses the memoised result of the shared abctx");
    }

    // ------------------------------------------------------------------
    // S2: several abctx for the uid -> the first created one, every time.
    // ------------------------------------------------------------------

    @Test
    @DisplayName("S2: attrs A then B created for one uid -> abtestContextForUid returns A on every call")
    void s2ReturnsTheFirstCreatedContext() {
        AbtestContextCache cache = new AbtestContextCache();
        AbtestContext a = h.client.abtestContextFor(cache, "u-1", attrs("plan", "pro"));
        AbtestContext b = h.client.abtestContextFor(cache, "u-1", attrs("plan", "free"));
        assertNotSame(a, b);

        for (int call = 1; call <= 3; call++) {
            assertSame(a, h.client.abtestContextForUid(cache, "u-1"), "call " + call + " returns the first created");
        }

        // Later entries for the same uid (incl. the empty-attrs one and a
        // repeated A / B lookup) never replace the first.
        AbtestContext c = h.client.abtestContextFor(cache, "u-1", attrs("plan", "trial"));
        AbtestContext empty = h.client.abtestContextFor(cache, "u-1", null);
        assertSame(b, h.client.abtestContextFor(cache, "u-1", attrs("plan", "free")));
        assertNotSame(a, c);
        assertNotSame(a, empty);
        for (int call = 4; call <= 6; call++) {
            assertSame(a, h.client.abtestContextForUid(cache, "u-1"), "call " + call + " still returns the first");
        }
        assertEquals(0, h.abtest.totalCalls.get(), "no read happened, so no RPC was issued");
    }

    // ------------------------------------------------------------------
    // S3: the uid is not in the cache -> get-or-create with empty attrs.
    // ------------------------------------------------------------------

    @Test
    @DisplayName("S3: only other uids cached -> creates (uid, empty attrs); For(uid, empty) and ForUid share it")
    void s3CreatesEmptyAttrsContextWhenUidAbsent() {
        AbtestContextCache cache = new AbtestContextCache("trace-s3");
        AbtestContext other = h.client.abtestContextFor(cache, "u-2", attrs("plan", "pro"));

        AbtestContext byUid = h.client.abtestContextForUid(cache, "u-1");
        assertNotSame(other, byUid, "another uid's abctx is never returned");
        assertEquals("u-1", byUid.experimentHashId());
        assertEquals(Map.of(), byUid.userInfo().attrs(), "created with empty attrs");
        assertEquals("trace-s3", byUid.traceId(), "created through the cache -> the cache's trace id");

        assertSame(byUid, h.client.abtestContextFor(cache, "u-1", null));
        assertSame(byUid, h.client.abtestContextFor(cache, "u-1", Map.of()));
        assertSame(byUid, h.client.abtestContextForUid(cache, "u-1"));
        assertSame(other, h.client.abtestContextForUid(cache, "u-2"), "the other uid still maps to its own");

        assertEquals("gold", h.client.getConfig(byUid, NS, "color", "DEF"));
        assertEquals(1, h.abtest.callsFor(NS));
        GetExperimentResultRequest req = requests().get(0);
        assertEquals("u-1", req.getUserId());
        assertEquals(Map.of(), req.getUserAttrsMap(), "the RPC carries no attrs");
        assertEquals("trace-s3", req.getTraceId());
    }

    @Test
    @DisplayName("S3: (uid, empty attrs) already cached -> abtestContextForUid returns it, creating nothing")
    void s3ReusesExistingEmptyAttrsContext() {
        AbtestContextCache cache = new AbtestContextCache();
        AbtestContext empty = h.client.abtestContextFor(cache, "u-1", Map.of());
        assertSame(empty, h.client.abtestContextForUid(cache, "u-1"));
        assertSame(empty, h.client.abtestContextFor(cache, "u-1", null));
    }

    // ------------------------------------------------------------------
    // S4: no cache -> a fresh empty-attrs abctx every call.
    // ------------------------------------------------------------------

    @Test
    @DisplayName("S4: null cache -> a fresh empty-attrs abctx per call, same as newAbtestContext(uid, null)")
    void s4NullCacheCreatesFreshContexts() {
        AbtestContext a = assertDoesNotThrow(() -> h.client.abtestContextForUid(null, "u-1"));
        AbtestContext b = h.client.abtestContextForUid(null, "u-1");
        assertNotNull(a);
        assertNotSame(a, b, "without a cache every call creates a new abctx");
        assertEquals("u-1", a.experimentHashId());
        assertEquals(Map.of(), a.userInfo().attrs());
        assertNotEquals(a.traceId(), b.traceId(), "each fresh abctx gets its own trace id");
        assertDoesNotThrow(() -> UUID.fromString(a.traceId()));

        AbtestContext manual = h.client.newAbtestContext("u-1", null);
        assertEquals(h.client.getConfig(manual, NS, "color", "DEF"),
                h.client.getConfig(a, NS, "color", "DEF"));
        assertEquals("gold", h.client.getConfig(b, NS, "color", "DEF"));
        assertEquals(3, h.abtest.callsFor(NS), "three independent abctx -> three RPCs");
        for (GetExperimentResultRequest r : requests()) {
            assertEquals("u-1", r.getUserId());
            assertEquals(Map.of(), r.getUserAttrsMap());
        }
    }

    // ------------------------------------------------------------------
    // S5: two clients sharing one cache never share an abctx.
    // ------------------------------------------------------------------

    @Test
    @DisplayName("S5: client X cached the uid -> client Y's abtestContextForUid creates Y's own (empty attrs)")
    void s5ClientsAreIsolated() {
        try (AbtestTestSupport other = newHarness(Duration.ofSeconds(2))) {
            AbtestContextCache cache = new AbtestContextCache();
            AbtestContext x = h.client.abtestContextFor(cache, "u-1", attrs("plan", "pro"));

            AbtestContext y = other.client.abtestContextForUid(cache, "u-1");
            assertNotSame(x, y, "client Y never gets client X's abctx");
            assertEquals(Map.of(), y.userInfo().attrs(), "Y's abctx is created with empty attrs");
            assertSame(y, other.client.abtestContextFor(cache, "u-1", null));
            assertSame(y, other.client.abtestContextForUid(cache, "u-1"));
            assertSame(x, h.client.abtestContextForUid(cache, "u-1"), "X's index is untouched by Y");

            assertEquals("gold", other.client.getConfig(y, NS, "color", "DEF"));
            assertEquals(0, h.abtest.totalCalls.get(), "Y's abctx never RPCs through client X");
            assertEquals(1, other.abtest.callsFor(NS), "Y's abctx RPCs through its own client");
        }
    }

    // ------------------------------------------------------------------
    // S6: concurrent first access from many threads -> one abctx, one RPC.
    // ------------------------------------------------------------------

    @Test
    @DisplayName("S6: 16 threads concurrently first-call abtestContextForUid + read -> one abctx, 1 RPC")
    void s6ConcurrentFirstAccessSharesContext() throws Exception {
        h.close();
        h = newHarness(Duration.ofSeconds(30)); // never let the gated RPC deadline-fail
        final int n = 16;
        CountDownLatch gate = new CountDownLatch(1);
        h.abtest.releaseGate = gate;

        AbtestContextCache cache = new AbtestContextCache();
        h.client.abtestContextFor(cache, "u-other", attrs("plan", "pro")); // the uid under test is absent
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
                        AbtestContext abctx = h.client.abtestContextForUid(cache, "u-1");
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
        assertNotNull(seen[0]);
        for (int t = 0; t < n; t++) {
            assertSame(seen[0], seen[t], "every thread gets the same abctx");
            assertEquals("gold", values[t]);
        }
        assertSame(seen[0], h.client.abtestContextFor(cache, "u-1", null),
                "the shared abctx is the (uid, empty attrs) entry");
        assertEquals(1, h.abtest.callsFor(NS), "one RPC for all concurrent first accessors");
        assertEquals(1, h.abtest.totalCalls.get());
    }

    @Test
    @DisplayName("S6: threads racing abtestContextFor (distinct attrs) and abtestContextForUid agree on one first abctx")
    void s6ConcurrentMixedAccessAgreesOnTheFirst() throws Exception {
        final int n = 16;
        AbtestContextCache cache = new AbtestContextCache();
        CountDownLatch ready = new CountDownLatch(n);
        CountDownLatch go = new CountDownLatch(1);
        ExecutorService pool = Executors.newFixedThreadPool(n);
        AtomicReference<Throwable> firstError = new AtomicReference<>();
        AbtestContext[] byAttrs = new AbtestContext[n];
        AbtestContext[] byUid = new AbtestContext[n];
        try {
            for (int t = 0; t < n; t++) {
                final int idx = t;
                pool.submit(() -> {
                    ready.countDown();
                    try {
                        go.await();
                        if (idx % 2 == 0) {
                            byAttrs[idx] = h.client.abtestContextFor(cache, "u-1", attrs("slot", idx));
                        }
                        byUid[idx] = h.client.abtestContextForUid(cache, "u-1");
                    } catch (Throwable e) {
                        firstError.compareAndSet(null, e);
                    }
                });
            }
            assertTrue(ready.await(5, TimeUnit.SECONDS), "all workers should be ready");
            go.countDown();
        } finally {
            pool.shutdown();
            assertTrue(pool.awaitTermination(15, TimeUnit.SECONDS), "workers should finish");
        }

        assertNull(firstError.get(), "no worker should fail: " + firstError.get());
        AbtestContext first = h.client.abtestContextForUid(cache, "u-1");
        for (int t = 0; t < n; t++) {
            assertSame(first, byUid[t], "every abtestContextForUid call returns the one first-created abctx");
        }
        List<AbtestContext> candidates = new ArrayList<>();
        for (int t = 0; t < n; t += 2) {
            candidates.add(byAttrs[t]);
        }
        candidates.add(h.client.abtestContextFor(cache, "u-1", null));
        assertTrue(candidates.stream().anyMatch(c -> c == first),
                "the first abctx is one of the entries actually stored in the cache");
        assertEquals(0, h.abtest.totalCalls.get(), "taking contexts issues no RPC");
    }

    // ------------------------------------------------------------------
    // S7: no-user uid -> no RPC, full release; null uid -> "".
    // ------------------------------------------------------------------

    @Test
    @DisplayName("S7: uid \"\" / \"0\" -> abctx returned (with and without a cache), reads issue no RPC")
    void s7NoUserUidShortCircuits() {
        AbtestContextCache cache = new AbtestContextCache();
        for (String uid : new String[] {"", "0"}) {
            for (AbtestContextCache c : new AbtestContextCache[] {cache, null}) {
                AbtestContext a = h.client.abtestContextForUid(c, uid);
                assertNotNull(a);
                assertEquals(uid, a.experimentHashId());
                assertEquals("blue", h.client.getConfig(a, NS, "color", "DEF"), "full release for uid=" + uid);
                assertEquals("M", h.client.getConfig(a, NS, "size", "DEF"));
            }
        }
        assertEquals(0, h.abtest.totalCalls.get(), "no-user uids never issue an RPC");
    }

    @Test
    @DisplayName("S7: null uid normalises to \"\" (same abctx as \"\", no NPE, no RPC)")
    void s7NullUidNormalisesToEmpty() {
        AbtestContextCache cache = new AbtestContextCache();
        AbtestContext a = assertDoesNotThrow(() -> h.client.abtestContextForUid(cache, null));
        assertEquals("", a.experimentHashId());
        assertSame(a, h.client.abtestContextForUid(cache, ""));
        assertSame(a, h.client.abtestContextFor(cache, null, null));
        assertNotSame(a, h.client.abtestContextForUid(cache, "0"), "\"0\" is a different uid");

        // A null-uid entry created by abtestContextFor is indexed under "".
        AbtestContextCache cache2 = new AbtestContextCache();
        AbtestContext viaFor = h.client.abtestContextFor(cache2, null, attrs("plan", "pro"));
        assertSame(viaFor, h.client.abtestContextForUid(cache2, ""));
        assertSame(viaFor, h.client.abtestContextForUid(cache2, null));

        AbtestContext noCache = assertDoesNotThrow(() -> h.client.abtestContextForUid(null, null));
        assertEquals("", noCache.experimentHashId());

        assertEquals("blue", h.client.getConfig(a, NS, "color", "DEF"));
        assertEquals("blue", h.client.getConfig(viaFor, NS, "color", "DEF"));
        assertEquals("blue", h.client.getConfig(noCache, NS, "color", "DEF"));
        assertEquals(0, h.abtest.totalCalls.get());
    }
}
