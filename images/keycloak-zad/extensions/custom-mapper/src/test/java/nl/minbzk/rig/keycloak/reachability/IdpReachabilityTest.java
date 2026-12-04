package nl.minbzk.rig.keycloak.reachability;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.net.ServerSocket;
import java.net.URI;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;
import org.junit.Test;

public class IdpReachabilityTest {

    private static final String SSO = "https://engine.example.invalid/authentication/idp/single-sign-on";

    private final AtomicLong now = new AtomicLong(1_000_000L);
    private final AtomicBoolean answers = new AtomicBoolean(true);
    private final AtomicInteger probes = new AtomicInteger();

    private final IdpReachability reachability = new IdpReachability(now::get, uri -> {
        probes.incrementAndGet();
        return answers.get();
    });

    @Test
    public void aHostThatAnswersIsReachable() {
        assertTrue(reachability.isReachable(SSO));
    }

    @Test
    public void aHostThatDoesNotAnswerIsNot() {
        answers.set(false);

        assertFalse(reachability.isReachable(SSO));
    }

    @Test
    public void theOutcomeIsRememberedSoNotEveryLoginProbes() {
        answers.set(false);
        reachability.isReachable(SSO);
        answers.set(true);

        assertFalse(reachability.isReachable(SSO));
        assertEquals(1, probes.get());
    }

    @Test
    public void anExpiredOutcomeIsProbedAgain() {
        answers.set(false);
        reachability.isReachable(SSO);
        answers.set(true);
        now.addAndGet(IdpReachability.REMEMBER_MILLIS);

        assertTrue(reachability.isReachable(SSO));
        assertEquals(2, probes.get());
    }

    @Test
    public void aUrlWithoutAHostFailsOpenWithoutAProbe() {
        answers.set(false);

        assertTrue(reachability.isReachable(null));
        assertTrue(reachability.isReachable(""));
        assertTrue(reachability.isReachable("not a url"));
        assertEquals(0, probes.get());
    }

    @Test
    public void thePortFollowsTheScheme() {
        assertEquals(443, IdpReachability.port(URI.create("https://idp.example.invalid/sso")));
        assertEquals(80, IdpReachability.port(URI.create("http://idp.example.invalid/sso")));
        assertEquals(8443, IdpReachability.port(URI.create("https://idp.example.invalid:8443/sso")));
        assertNull(IdpReachability.parse("/relative/path"));
    }

    @Test
    public void theRealProbeSeesAListeningPortAndAnUnknownHost() throws Exception {
        IdpReachability real = IdpReachability.shared();
        try (ServerSocket listening = new ServerSocket(0)) {
            assertTrue(real.isReachable("http://127.0.0.1:" + listening.getLocalPort() + "/sso"));
        }
        // .invalid never resolves (RFC 6761).
        assertFalse(real.isReachable("https://sso.example.invalid/sso"));
    }
}
