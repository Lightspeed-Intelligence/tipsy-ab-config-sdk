package io.github.lightspeedintelligence.abconfig.web;

import static org.junit.jupiter.api.Assertions.assertDoesNotThrow;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNotSame;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import ch.qos.logback.classic.Level;
import ch.qos.logback.classic.Logger;
import ch.qos.logback.classic.spi.ILoggingEvent;
import ch.qos.logback.core.read.ListAppender;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpHandler;
import io.github.lightspeedintelligence.abconfig.AbtestContext;
import io.github.lightspeedintelligence.abconfig.AbtestContextCache;
import io.github.lightspeedintelligence.abconfig.web.HttpServerSupportTest.FakeHttpExchange;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import java.util.function.Function;
import java.util.stream.Collectors;
import java.util.stream.Stream;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;
import org.slf4j.LoggerFactory;

/**
 * {@link HttpServerSupport#wrapCache}: the cache-only wrapper (design "SDK
 * 只装缓存的中间件", scenario S8).
 */
final class HttpServerSupportWrapCacheTest {

    private WebTestClient web;
    private Logger logger;
    private ListAppender<ILoggingEvent> appender;

    @BeforeEach
    void setUp() {
        web = WebTestClient.create();
        AbtestContextHolder.clear();
        logger = (Logger) LoggerFactory.getLogger(HttpServerSupport.class);
        appender = new ListAppender<>();
        appender.start();
        logger.addAppender(appender);
    }

    @AfterEach
    void tearDown() {
        logger.detachAppender(appender);
        appender.stop();
        AbtestContextHolder.clear();
        if (web != null) {
            web.close();
        }
    }

    private List<ILoggingEvent> warns() {
        return new ArrayList<>(appender.list).stream()
                .filter(e -> e.getLevel() == Level.WARN)
                .collect(Collectors.toList());
    }

    @Test
    @DisplayName("S8: cache bound with the function's trace id; no abctx bound; For / ForUid take from this cache")
    void installsOnlyTheCacheWithTheGivenTraceId() throws Exception {
        AtomicInteger traceCalls = new AtomicInteger();
        AtomicReference<HttpExchange> traceArg = new AtomicReference<>();
        Function<HttpExchange, String> traceId = ex -> {
            traceCalls.incrementAndGet();
            traceArg.set(ex);
            return ex.getRequestHeaders().getFirst("X-Biz-Trace");
        };
        AtomicReference<AbtestContextCache> cacheSeen = new AtomicReference<>();
        AtomicReference<AbtestContext> boundSeen = new AtomicReference<>(web.client.emptyAbtestContext());
        AtomicReference<AbtestContext> forSeen = new AtomicReference<>();
        AtomicReference<AbtestContext> forAgainSeen = new AtomicReference<>();
        AtomicReference<AbtestContext> forUidSeen = new AtomicReference<>();
        AtomicReference<AbtestContext> otherUidSeen = new AtomicReference<>();
        HttpHandler next = exchange -> {
            AbtestContextCache cache = AbtestContextHolder.getCache();
            cacheSeen.set(cache);
            boundSeen.set(AbtestContextHolder.get());
            forSeen.set(web.client.abtestContextFor(cache, "user-42", Map.of("plan", "pro")));
            forAgainSeen.set(web.client.abtestContextFor(cache, "user-42", Map.of("plan", "pro")));
            forUidSeen.set(web.client.abtestContextForUid(cache, "user-42"));
            otherUidSeen.set(web.client.abtestContextForUid(cache, "user-7"));
        };
        FakeHttpExchange exchange = FakeHttpExchange.withHeaders(h -> h.add("X-Biz-Trace", "trace-s8"));

        HttpServerSupport.wrapCache(traceId, next).handle(exchange);

        assertNotNull(cacheSeen.get(), "wrapCache binds a cache for the request");
        assertNull(boundSeen.get(), "wrapCache creates no abctx and leaves AbtestContextHolder.get() unbound");
        assertEquals(1, traceCalls.get(), "the trace id function is asked once per request");
        assertSame(exchange, traceArg.get(), "the trace id function receives the request's exchange");

        assertSame(forSeen.get(), forAgainSeen.get(), "abtestContextFor reuses the abctx of the bound cache");
        assertSame(forSeen.get(), forUidSeen.get(), "abtestContextForUid returns the abctx of the bound cache");
        assertNotSame(forSeen.get(), otherUidSeen.get());
        assertEquals("trace-s8", forSeen.get().traceId(), "abctx from the cache carry the function's trace id");
        assertEquals("trace-s8", otherUidSeen.get().traceId(),
                "an abctx created by abtestContextForUid carries it too");

        assertNull(AbtestContextHolder.getCache(), "cache cleared after the handler");
        assertNull(AbtestContextHolder.get());
        assertTrue(warns().isEmpty(), "a working trace id function logs no WARN");
    }

    static Stream<Arguments> noTraceIdFunctions() {
        Function<HttpExchange, String> returnsNull = ex -> null;
        Function<HttpExchange, String> returnsEmpty = ex -> "";
        Function<HttpExchange, String> throwing = ex -> {
            throw new IllegalStateException("trace id blew up");
        };
        return Stream.of(
                Arguments.of("null function", null, 0),
                Arguments.of("function returns null", returnsNull, 0),
                Arguments.of("function returns \"\"", returnsEmpty, 0),
                Arguments.of("function throws", throwing, 1));
    }

    @ParameterizedTest(name = "S8 generated trace id: {0}")
    @MethodSource("noTraceIdFunctions")
    void missingTraceIdIsGeneratedAndRequestStillServed(
            String name, Function<HttpExchange, String> traceId, int expectedWarns) throws Exception {
        List<String> traceIds = new ArrayList<>();
        HttpHandler wrapped = HttpServerSupport.wrapCache(traceId, exchange -> {
            AbtestContextCache cache = AbtestContextHolder.getCache();
            assertNotNull(cache, name + ": a cache is still bound");
            AbtestContext a = web.client.abtestContextFor(cache, "user-42", Map.of("plan", "pro"));
            AbtestContext b = web.client.abtestContextForUid(cache, "user-7");
            assertEquals(a.traceId(), b.traceId(), name + ": one trace id for the whole request");
            traceIds.add(a.traceId());
        });

        wrapped.handle(FakeHttpExchange.withHeaders(h -> { }));
        wrapped.handle(FakeHttpExchange.withHeaders(h -> { }));

        assertEquals(2, traceIds.size(), name + ": both requests reached the handler");
        for (String tid : traceIds) {
            assertDoesNotThrow(() -> UUID.fromString(tid), name + ": SDK-generated UUID, got " + tid);
        }
        assertNotEquals(traceIds.get(0), traceIds.get(1), name + ": each request gets its own trace id");
        assertEquals(2 * expectedWarns, warns().size(), name + ": WARN count over two requests");
        assertNull(AbtestContextHolder.getCache());
    }

    @Test
    @DisplayName("S8: a throwing trace id function logs one WARN carrying the exception")
    void throwingTraceIdFunctionLogsOneWarn() throws Exception {
        IllegalStateException boom = new IllegalStateException("trace id blew up");
        AtomicInteger handled = new AtomicInteger();
        HttpServerSupport.wrapCache(ex -> {
            throw boom;
        }, exchange -> handled.incrementAndGet()).handle(FakeHttpExchange.withHeaders(h -> { }));

        assertEquals(1, handled.get(), "the request is served despite the failing trace id function");
        List<ILoggingEvent> warns = warns();
        assertEquals(1, warns.size(), "exactly one WARN");
        assertTrue(warns.get(0).getFormattedMessage().contains("trace id function failed"),
                warns.get(0).getFormattedMessage());
        assertNotNull(warns.get(0).getThrowableProxy(), "the WARN carries the exception");
        assertEquals("trace id blew up", warns.get(0).getThrowableProxy().getMessage());
    }

    @Test
    @DisplayName("S8: every request gets a new cache, even when one is already bound to the thread")
    void eachRequestGetsANewCache() throws Exception {
        List<AbtestContextCache> seen = new ArrayList<>();
        HttpHandler wrapped = HttpServerSupport.wrapCache(
                ex -> "trace-fixed", exchange -> seen.add(AbtestContextHolder.getCache()));

        AbtestContextCache preBound = new AbtestContextCache("trace-pre");
        AbtestContextHolder.setCache(preBound);
        wrapped.handle(FakeHttpExchange.withHeaders(h -> { }));
        assertNull(AbtestContextHolder.getCache(), "the holder is cleared, not restored");
        wrapped.handle(FakeHttpExchange.withHeaders(h -> { }));

        assertEquals(2, seen.size());
        assertNotNull(seen.get(0));
        assertNotNull(seen.get(1));
        assertNotSame(preBound, seen.get(0), "an already-bound cache is replaced, not reused");
        assertNotSame(seen.get(0), seen.get(1), "a fresh cache per request");
        assertEquals("trace-fixed", web.client.abtestContextForUid(seen.get(0), "u").traceId());
    }

    @Test
    @DisplayName("S8: the cache is cleared even when the wrapped handler throws")
    void cacheClearedOnHandlerThrow() {
        java.io.IOException boom = new java.io.IOException("handler boom");
        HttpHandler wrapped = HttpServerSupport.wrapCache(ex -> "trace-x", exchange -> {
            assertNotNull(AbtestContextHolder.getCache());
            throw boom;
        });
        assertSame(boom, assertThrows(java.io.IOException.class,
                () -> wrapped.handle(FakeHttpExchange.withHeaders(h -> { }))));
        assertNull(AbtestContextHolder.getCache());
        assertNull(AbtestContextHolder.get());
    }

    @Test
    @DisplayName("wrapCache: null next handler -> NullPointerException")
    void nullNextThrows() {
        assertThrows(NullPointerException.class, () -> HttpServerSupport.wrapCache(ex -> "t", null));
    }
}
