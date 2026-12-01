package io.github.lightspeedintelligence.abconfig.web;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNotSame;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;

import com.sun.net.httpserver.HttpHandler;
import io.github.lightspeedintelligence.abconfig.AbtestContext;
import io.github.lightspeedintelligence.abconfig.AbtestContextCache;
import io.github.lightspeedintelligence.abconfig.UserInfo;
import io.github.lightspeedintelligence.abconfig.web.HttpServerSupportTest.FakeHttpExchange;
import java.util.HashMap;
import java.util.Map;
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
 * {@link HttpServerSupport#wrap} with the per-request {@link AbtestContextCache}
 * (scenario S10, impl note N-2: both the "provider returns a user" path and the
 * "provider absent / returns null / throws" path; N-6: the bound context keeps a
 * shallow copy of the provider's attrs).
 */
final class HttpServerSupportCacheTest {

    private WebTestClient web;

    @BeforeEach
    void setUp() {
        web = WebTestClient.create();
        AbtestContextHolder.clear();
    }

    @AfterEach
    void tearDown() {
        AbtestContextHolder.clear();
        if (web != null) {
            web.close();
        }
    }

    @Test
    @DisplayName("S10: provider returns (uid, attrs) -> cache bound; abtestContextFor(cache, uid, attrs) is the bound abctx")
    void providerUserIsTakenFromTheBoundCache() throws Exception {
        AtomicReference<AbtestContextCache> cacheSeen = new AtomicReference<>();
        AtomicReference<AbtestContext> boundSeen = new AtomicReference<>();
        AtomicReference<AbtestContext> sameSeen = new AtomicReference<>();
        AtomicReference<AbtestContext> otherSeen = new AtomicReference<>();
        HttpHandler next = exchange -> {
            AbtestContextCache cache = AbtestContextHolder.getCache();
            cacheSeen.set(cache);
            boundSeen.set(AbtestContextHolder.get());
            sameSeen.set(web.client.abtestContextFor(cache, "user-42", Map.of("plan", "pro")));
            otherSeen.set(web.client.abtestContextFor(cache, "user-42", Map.of("plan", "free")));
        };
        HttpHandler wrapped = HttpServerSupport.wrap(
                web.client, ex -> UserInfo.of("user-42", Map.of("plan", "pro")), next);

        wrapped.handle(FakeHttpExchange.withHeaders(h -> h.add("X-Trace-Id", "trace-s10")));

        assertNotNull(cacheSeen.get(), "wrap binds a cache for the request");
        AbtestContext bound = boundSeen.get();
        assertNotNull(bound);
        assertEquals("user-42", bound.experimentHashId());
        assertEquals("trace-s10", bound.traceId(), "the cache carries the extracted trace id");
        assertSame(bound, sameSeen.get(),
                "abtestContextFor with the provider's uid + attrs returns the bound abctx");
        assertNotSame(bound, otherSeen.get(), "different attrs -> a new abctx");
        assertEquals(bound.traceId(), otherSeen.get().traceId(),
                "a new abctx from the request cache shares the bound abctx's trace id");

        assertNull(AbtestContextHolder.get(), "context cleared after the handler");
        assertNull(AbtestContextHolder.getCache(), "cache cleared after the handler");
    }

    @Test
    @DisplayName("N-6: the bound abctx keeps a shallow copy of the provider's attrs")
    void boundContextCopiesProviderAttrs() throws Exception {
        Map<String, Object> providerAttrs = new HashMap<>();
        providerAttrs.put("plan", "pro");
        AtomicReference<Map<String, Object>> attrsAfterMutation = new AtomicReference<>();
        HttpHandler next = exchange -> {
            providerAttrs.put("plan", "free");
            providerAttrs.put("age", 30);
            attrsAfterMutation.set(Map.copyOf(AbtestContextHolder.get().userInfo().attrs()));
        };
        HttpServerSupport.wrap(web.client, ex -> UserInfo.of("user-42", providerAttrs), next)
                .handle(FakeHttpExchange.withHeaders(h -> { }));

        assertEquals(Map.of("plan", "pro"), attrsAfterMutation.get(),
                "mutating the provider's map after wrap does not change the bound abctx");
    }

    static Stream<Arguments> degradedProviders() {
        HttpServerSupport.AbtestUserProvider returnsNull = ex -> null;
        HttpServerSupport.AbtestUserProvider throwing = ex -> {
            throw new IllegalStateException("provider blew up");
        };
        return Stream.of(
                Arguments.of("null provider", null),
                Arguments.of("provider returns null", returnsNull),
                Arguments.of("provider throws", throwing));
    }

    @ParameterizedTest(name = "S10 degraded: {0}")
    @MethodSource("degradedProviders")
    void degradedProviderBindsEmptyContextOutsideTheCache(
            String name, HttpServerSupport.AbtestUserProvider provider) throws Exception {
        AtomicReference<AbtestContextCache> cacheSeen = new AtomicReference<>();
        AtomicReference<AbtestContext> boundSeen = new AtomicReference<>();
        AtomicReference<AbtestContext> fromCache = new AtomicReference<>();
        HttpHandler next = exchange -> {
            AbtestContextCache cache = AbtestContextHolder.getCache();
            cacheSeen.set(cache);
            boundSeen.set(AbtestContextHolder.get());
            fromCache.set(web.client.abtestContextFor(cache, "", null));
        };
        HttpServerSupport.wrap(web.client, provider, next)
                .handle(FakeHttpExchange.withHeaders(h -> h.add("X-Trace-Id", "trace-degraded")));

        assertNotNull(cacheSeen.get(), name + ": a cache is still bound");
        assertNotNull(boundSeen.get(), name + ": an empty abctx is still bound");
        assertEquals("", boundSeen.get().experimentHashId(), name + ": the bound abctx is empty");
        assertNotSame(boundSeen.get(), fromCache.get(),
                name + ": the empty abctx is not put into the cache");
        assertEquals("trace-degraded", fromCache.get().traceId(),
                name + ": the cache still carries the extracted trace id");

        assertNull(AbtestContextHolder.get());
        assertNull(AbtestContextHolder.getCache());
    }

    @Test
    @DisplayName("S10: each request gets its own cache")
    void eachRequestGetsItsOwnCache() throws Exception {
        AtomicReference<AbtestContextCache> first = new AtomicReference<>();
        AtomicReference<AbtestContextCache> second = new AtomicReference<>();
        AtomicReference<AtomicReference<AbtestContextCache>> slot = new AtomicReference<>(first);
        HttpHandler wrapped = HttpServerSupport.wrap(
                web.client, ex -> UserInfo.of("user-42", Map.of()),
                exchange -> slot.get().set(AbtestContextHolder.getCache()));

        wrapped.handle(FakeHttpExchange.withHeaders(h -> { }));
        slot.set(second);
        wrapped.handle(FakeHttpExchange.withHeaders(h -> { }));

        assertNotNull(first.get());
        assertNotNull(second.get());
        assertNotSame(first.get(), second.get(), "a fresh cache per request");
    }

    @Test
    @DisplayName("S10: the cache is cleared even when the wrapped handler throws")
    void cacheClearedOnHandlerThrow() {
        java.io.IOException boom = new java.io.IOException("handler boom");
        HttpHandler wrapped = HttpServerSupport.wrap(
                web.client, ex -> UserInfo.of("u", Map.of()), exchange -> {
                    assertNotNull(AbtestContextHolder.getCache());
                    throw boom;
                });
        assertSame(boom, assertThrows(java.io.IOException.class,
                () -> wrapped.handle(FakeHttpExchange.withHeaders(h -> { }))));
        assertNull(AbtestContextHolder.get());
        assertNull(AbtestContextHolder.getCache());
    }
}
