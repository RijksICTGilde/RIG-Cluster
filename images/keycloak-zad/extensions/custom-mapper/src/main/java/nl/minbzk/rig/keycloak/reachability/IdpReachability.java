package nl.minbzk.rig.keycloak.reachability;

import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URI;
import java.net.URISyntaxException;
import java.util.HashMap;
import java.util.Map;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.function.LongSupplier;
import java.util.function.Predicate;
import org.jboss.logging.Logger;

/**
 * Whether the host of an identity provider resolves and accepts a TCP connection, remembered
 * per host for {@link #REMEMBER_MILLIS}.
 *
 * <p>Fails open: a URL without a host, or an interrupted probe, counts as reachable. Only a
 * failed lookup, a refused connection or a timeout counts as unreachable.
 */
final class IdpReachability {

    private static final Logger LOG = Logger.getLogger(IdpReachability.class);

    static final long REMEMBER_MILLIS = 30_000L;

    static final int TIMEOUT_MILLIS = 3_000;

    // A lookup cannot be given a timeout of its own, so the probe runs on a thread we can
    // stop waiting for. Daemon threads, so a hanging lookup never holds up a shutdown.
    private static final ExecutorService PROBES = Executors.newCachedThreadPool(runnable -> {
        Thread thread = new Thread(runnable, "zad-idp-reachability");
        thread.setDaemon(true);
        return thread;
    });

    private static final IdpReachability SHARED =
            new IdpReachability(System::currentTimeMillis, IdpReachability::probe);

    private final LongSupplier clock;
    private final Predicate<URI> probe;
    private final Map<String, Outcome> remembered = new HashMap<>();

    private record Outcome(boolean reachable, long checkedAt) {}

    IdpReachability(LongSupplier clock, Predicate<URI> probe) {
        this.clock = clock;
        this.probe = probe;
    }

    static IdpReachability shared() {
        return SHARED;
    }

    /**
     * Synchronized, so an expired entry costs one probe and not one per waiting login: during
     * an outage every login would otherwise start a lookup of its own.
     */
    synchronized boolean isReachable(String url) {
        URI uri = parse(url);
        if (uri == null) {
            return true;
        }

        String key = uri.getHost() + ":" + port(uri);
        long now = clock.getAsLong();
        Outcome previous = remembered.get(key);
        if (previous != null && now - previous.checkedAt() < REMEMBER_MILLIS) {
            return previous.reachable();
        }

        boolean reachable = probe.test(uri);
        remembered.put(key, new Outcome(reachable, now));
        if (!reachable && (previous == null || previous.reachable())) {
            LOG.warnf("Identity provider host %s does not answer; logins get the unreachable page", key);
        } else if (reachable && previous != null && !previous.reachable()) {
            LOG.infof("Identity provider host %s answers again", key);
        }
        return reachable;
    }

    static URI parse(String url) {
        if (url == null || url.isBlank()) {
            return null;
        }
        try {
            URI uri = new URI(url.trim());
            return uri.getHost() == null ? null : uri;
        } catch (URISyntaxException e) {
            return null;
        }
    }

    static int port(URI uri) {
        if (uri.getPort() != -1) {
            return uri.getPort();
        }
        return "http".equalsIgnoreCase(uri.getScheme()) ? 80 : 443;
    }

    private static boolean probe(URI uri) {
        Future<Boolean> attempt = PROBES.submit(() -> connect(uri));
        try {
            return attempt.get(TIMEOUT_MILLIS, TimeUnit.MILLISECONDS);
        } catch (TimeoutException e) {
            attempt.cancel(true);
            return false;
        } catch (ExecutionException e) {
            return false;
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return true;
        }
    }

    private static boolean connect(URI uri) throws IOException {
        try (Socket socket = new Socket()) {
            socket.connect(new InetSocketAddress(uri.getHost(), port(uri)), TIMEOUT_MILLIS);
            return true;
        }
    }
}
