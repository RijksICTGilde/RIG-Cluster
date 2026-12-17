// Tests for the waker's two-speed poller (RC-124) and for the flip back into traffic
// when a woken deployment goes to sleep again while this pod is still alive.
//
// The behaviour under test is a trade: a sleeping deployment that nobody visits must stop
// asking ZAD for its status 1200 times an hour, WITHOUT losing the property that the pod
// discovers by itself that the app is back. That second half is the dangerous one, and
// TestWokenFromOutside is the test that guards it -- delete the slow cadence and it hangs
// until its deadline instead of passing. Its mirror is TestBackToSleepStepsBackIn: a pod
// that outlives its sleep cycle must not stay out of traffic forever.
package main

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// statusServer stands in for ZAD: it counts the status calls and answers whatever the
// test currently wants the deployment's state to be. POSTs to the wake endpoint are
// counted apart, so a test can see whether a wake call actually left the pod.
//
// It models sleep_state the way OPI does: a wake it accepted puts the deployment in
// "waking", and only the sweeper (here: the test) puts it back to "sleeping". A stub that
// kept answering "sleeping" right after accepting a wake would be the one situation that
// cannot happen, and the one the waker reacts to.
type statusServer struct {
	*httptest.Server
	calls      atomic.Int64
	wakes      atomic.Int64
	ready      atomic.Bool
	sleepState atomic.Value // awake | sleeping | waking
}

func newStatusServer() *statusServer {
	s := &statusServer{}
	s.sleepState.Store("sleeping")
	s.Server = httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/wake") {
			s.wakes.Add(1)
			s.sleepState.Store("waking")
			rw.WriteHeader(http.StatusAccepted)
			return
		}
		s.calls.Add(1)
		state := "starting"
		sleepState, _ := s.sleepState.Load().(string)
		if s.ready.Load() {
			state, sleepState = "ready", "awake"
		}
		rw.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprintf(rw, `{"state": %q, "sleep_state": %q}`, state, sleepState)
	}))
	return s
}

// statusServerWithoutSleepState stands in for an OPI from before RC-119: a status answer
// with the frozen "state" field and nothing else.
func statusServerWithoutSleepState() *statusServer {
	s := &statusServer{}
	s.sleepState.Store("sleeping")
	s.Server = httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/wake") {
			s.wakes.Add(1)
			rw.WriteHeader(http.StatusAccepted)
			return
		}
		s.calls.Add(1)
		rw.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprint(rw, `{"state": "starting"}`)
	}))
	return s
}

// testWaker is a waker pointed at the fake ZAD, with the two cadences shrunk so a test
// takes milliseconds. mode is "confirm" so nothing wakes unless the test asks for it.
func testWaker(t *testing.T, srv *statusServer, poll, idle time.Duration) *waker {
	t.Helper()
	return testWakerInMode(t, srv, "confirm", poll, idle)
}

func testWakerInMode(t *testing.T, srv *statusServer, mode string, poll, idle time.Duration) *waker {
	t.Helper()
	w := newWaker(config{
		apiURL:       srv.URL,
		project:      "demo",
		deployment:   "web",
		mode:         mode,
		pollInterval: poll,
		idleInterval: idle,
	})
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	go w.poll(ctx)
	return w
}

// waitFor polls a local condition until it holds, or fails after the deadline.
func waitFor(t *testing.T, deadline time.Duration, what string, cond func() bool) {
	t.Helper()
	stop := time.Now().Add(deadline)
	for time.Now().Before(stop) {
		if cond() {
			return
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatalf("timed out after %s waiting for %s", deadline, what)
}

func readyCode(t *testing.T, w *waker) int {
	t.Helper()
	rec := httptest.NewRecorder()
	w.handleReady(rec, httptest.NewRequest(http.MethodGet, "/__zad/ready", nil))
	return rec.Code
}

// TestWokenFromOutside is the core of RC-124: a deployment woken via zadctl, the API or
// the portal has no browser behind it, so the pod is never visited. It still has to notice
// the app is back and take itself out of the EndpointSlice -- its /__zad/ready is inverted
// (200 while the app is NOT back), so a pod that stopped asking would serve a wake page in
// front of a running application forever.
func TestWokenFromOutside(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	// A long fast interval and a short idle one: only the idle cadence can carry this
	// test. If the slow poll is removed (stop instead of slow down), nothing asks and
	// the waker never leaves traffic.
	w := testWaker(t, srv, time.Hour, 20*time.Millisecond)

	if got := readyCode(t, w); got != http.StatusOK {
		t.Fatalf("waker should serve traffic while the app is down, got ready=%d", got)
	}

	// The wake happens entirely outside this pod. No request ever reaches the waker.
	srv.ready.Store(true)

	waitFor(t, 2*time.Second, "the waker to notice an outside wake", func() bool {
		return w.appReady.Load()
	})
	if got := readyCode(t, w); got != http.StatusServiceUnavailable {
		t.Fatalf("waker should have left the EndpointSlice, got ready=%d", got)
	}
	if w.currentState() != "ready" {
		t.Fatalf("state should be ready, got %q", w.currentState())
	}
}

// TestBackToSleepStepsBackIn is the failure this test file's mirror image guards: the
// waker pod can outlive its sleep cycle, because nothing replaces the waker Deployment
// between two sleeps when the spec is unchanged. A waker whose ready-flip were one way
// would keep answering 503 in front of a re-sleeping deployment -- the Service ends up
// with no endpoints at all, the wake page is unreachable, and the surrounding tooling
// sees a rollout that never finishes. The waker has to notice "starting" again, step
// back into traffic, and re-arm the wake single-flight for the next visitor.
func TestBackToSleepStepsBackIn(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	w := testWaker(t, srv, time.Hour, 20*time.Millisecond)

	// Sleep, wake, back to sleep, all outside the pod.
	srv.ready.Store(true)
	waitFor(t, 2*time.Second, "the waker to step out of traffic", func() bool {
		return w.appReady.Load()
	})
	srv.ready.Store(false)
	waitFor(t, 2*time.Second, "the waker to step back into traffic", func() bool {
		return !w.appReady.Load()
	})

	if got := readyCode(t, w); got != http.StatusOK {
		t.Fatalf("waker should serve traffic again once the app sleeps, got ready=%d", got)
	}
	if w.wakeRequested.Load() {
		t.Fatal("the wake single-flight must be re-armed, or the next visitor's wake is swallowed")
	}

	// The proof of the re-arm: the next visitor's wake reaches ZAD again.
	w.wake()
	if got := srv.wakes.Load(); got != 1 {
		t.Fatalf("the wake after re-arm should reach ZAD exactly once, got %d calls", got)
	}
	if w.currentState() != "waking" {
		t.Fatalf("state should be waking after the new wake, got %q", w.currentState())
	}
}

// TestFailedWakeStaysLatched: a wake that never reached 2xx is not re-armed by a
// re-sleep signal -- a status poll says nothing about a wake call that never landed.
// What does re-arm it is errorRetryAfter; see TestFailedWakeRetriesAfterThePause.
func TestFailedWakeStaysLatched(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	w := testWaker(t, srv, time.Hour, 20*time.Millisecond)

	w.wakeRequested.Store(true)
	w.state.Store("error")

	waitFor(t, 2*time.Second, "at least one status poll", func() bool {
		return srv.calls.Load() >= 1
	})
	if !w.wakeRequested.Load() {
		t.Fatal("a failed wake must not be silently re-armed by a status poll")
	}
}

// TestIdleCadenceIsSlow pins the saving itself: with nobody waiting, the gap between two
// status calls is the idle interval and not the fast one.
func TestIdleCadenceIsSlow(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	poll, idle := 5*time.Millisecond, 400*time.Millisecond
	w := testWaker(t, srv, poll, idle)

	if w.waiting() {
		t.Fatal("a pod nobody has visited should not think someone is waiting")
	}
	if got := w.nextInterval(); got != idle {
		t.Fatalf("idle pod should use the idle interval, got %s", got)
	}

	waitFor(t, 2*time.Second, "the first status call", func() bool { return srv.calls.Load() >= 1 })
	first := time.Now()
	waitFor(t, 3*time.Second, "the second status call", func() bool { return srv.calls.Load() >= 2 })
	// Generous margin: this asserts "not the fast cadence", not the exact clock.
	if gap := time.Since(first); gap < idle/2 {
		t.Fatalf("second call came after %s, which is the fast cadence, not the idle one", gap)
	}
}

// TestVisitorGetsTheFastCadence is the other half of the trade: whoever is actually
// waiting must not wait longer than before. A visitor's first status poll both switches
// the cadence and triggers an immediate check, so no part of the idle pause is added to
// their wait.
func TestVisitorGetsTheFastCadence(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	// An idle interval far longer than the test: every call it makes is one the visitor
	// caused.
	w := testWaker(t, srv, 10*time.Millisecond, time.Hour)

	// The browser on the waker page polls /__zad/status.
	rec := httptest.NewRecorder()
	w.handleStatus(rec, httptest.NewRequest(http.MethodGet, "/__zad/status", nil))

	if !w.waiting() {
		t.Fatal("a status poll from the page means someone is waiting")
	}
	if got := w.nextInterval(); got != 10*time.Millisecond {
		t.Fatalf("a waiting visitor should get the fast interval, got %s", got)
	}
	waitFor(t, time.Second, "the visitor's immediate check", func() bool { return srv.calls.Load() >= 1 })
	waitFor(t, time.Second, "the fast cadence to continue", func() bool { return srv.calls.Load() >= 3 })

	srv.ready.Store(true)
	waitFor(t, 2*time.Second, "the app to be handed over", func() bool { return w.appReady.Load() })
}

// TestPageVisitCountsAsWaiting: the visitor's very first request is the page itself, not
// the status poll, and it has to switch the cadence too.
func TestPageVisitCountsAsWaiting(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	w := testWaker(t, srv, 10*time.Millisecond, time.Hour)

	rec := httptest.NewRecorder()
	w.handlePage(rec, httptest.NewRequest(http.MethodGet, "/some/deep/link", nil))

	if !w.waiting() {
		t.Fatal("a page view means someone is waiting")
	}
	waitFor(t, time.Second, "a status call caused by the page view", func() bool { return srv.calls.Load() >= 1 })
}

// TestProbesAreNotVisitors: the kubelet hits /__zad/ready and /__zad/healthz constantly.
// If those counted, the waker would always believe someone is waiting and nothing would
// be saved at all.
func TestProbesAreNotVisitors(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	w := testWaker(t, srv, 10*time.Millisecond, time.Hour)

	for i := 0; i < 5; i++ {
		w.handleReady(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/__zad/ready", nil))
		w.handleHealthz(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/__zad/healthz", nil))
	}
	if w.waiting() {
		t.Fatal("kubelet probes are not someone waiting for the answer")
	}
	if got := w.nextInterval(); got != time.Hour {
		t.Fatalf("probes should leave the idle cadence alone, got %s", got)
	}
}

// TestWaitingExpires: a visitor who closes the tab stops being someone who waits, so the
// pod returns to its slow cadence instead of polling fast for the rest of its life.
func TestWaitingExpires(t *testing.T) {
	w := newWaker(config{pollInterval: 5 * time.Millisecond, idleInterval: time.Minute})

	w.noteVisitor()
	if !w.waiting() {
		t.Fatal("a fresh visitor should be waiting")
	}
	// The window is three fast intervals; past that the tab is gone.
	w.lastVisitor.Store(time.Now().Add(-time.Second).UnixNano())
	if w.waiting() {
		t.Fatal("a visitor from a second ago should have expired at a 5ms interval")
	}
	if got := w.nextInterval(); got != time.Minute {
		t.Fatalf("expired visitor should return the pod to the idle cadence, got %s", got)
	}
}

// TestWakeInFlightKeepsTheFastCadence: after a wake the app is cold-starting and traffic
// is arriving, so the handover has to be seen at once even if the visitor walked away.
// A wake that FAILED is not in progress and must not hold the fast cadence forever.
func TestWakeInFlightKeepsTheFastCadence(t *testing.T) {
	w := newWaker(config{pollInterval: 5 * time.Millisecond, idleInterval: time.Minute})

	w.wakeRequested.Store(true)
	w.state.Store("waking")
	if !w.waiting() {
		t.Fatal("a wake in progress means the answer is being waited for")
	}
	if got := w.nextInterval(); got != 5*time.Millisecond {
		t.Fatalf("a wake in progress should poll fast, got %s", got)
	}

	w.state.Store("error")
	if w.waiting() {
		t.Fatal("a failed wake is not in progress and should release the fast cadence")
	}
}

// TestHandoverReleasesTheFastCadence: a wake in progress holds the fast cadence because
// the handover must be noticed at once -- but once the app IS back, the answer is no
// longer awaited here: the visitor moved to the real app. Holding 3s polls for the rest
// of the pod's life would undo the saving the idle cadence was for.
func TestHandoverReleasesTheFastCadence(t *testing.T) {
	w := newWaker(config{pollInterval: 5 * time.Millisecond, idleInterval: time.Minute})

	w.wakeRequested.Store(true)
	w.state.Store("waking")
	if !w.waiting() {
		t.Fatal("a wake in progress means the answer is being waited for")
	}

	w.appReady.Store(true)
	w.state.Store("ready")
	if w.waiting() {
		t.Fatal("once the app is back, nobody is waiting on the waker's answer anymore")
	}
	if got := w.nextInterval(); got != time.Minute {
		t.Fatalf("after the handover the idle cadence should apply, got %s", got)
	}
}

// TestDefaultIdleInterval: loadConfig fills the idle cadence in, so a ConfigMap that only
// sets ZAD_POLL_INTERVAL_SEC (which is all OPI writes) still gets the slow poll.
func TestDefaultIdleInterval(t *testing.T) {
	t.Setenv("ZAD_POLL_INTERVAL_SEC", "3")
	cfg := loadConfig()

	if cfg.pollInterval != 3*time.Second {
		t.Fatalf("fast interval should come from the env, got %s", cfg.pollInterval)
	}
	if cfg.idleInterval != idlePollInterval {
		t.Fatalf("idle interval should default to %s, got %s", idlePollInterval, cfg.idleInterval)
	}
	if cfg.idleInterval <= cfg.pollInterval {
		t.Fatal("the idle cadence must be slower than the fast one, or nothing is saved")
	}
}

// TestListenPortComesFromTheEnv: the waker joins the application's Service, so it has to
// listen on the port that Service targets. Hardcoding 8080 made the whole feature work
// only for applications that happen to use 8080; for the others the Service selected a
// healthy pod that answered nothing.
func TestListenPortComesFromTheEnv(t *testing.T) {
	t.Setenv("ZAD_PORT", "8000")

	if got := loadConfig().port; got != 8000 {
		t.Fatalf("port should come from ZAD_PORT, got %d", got)
	}
}

// TestListenPortFallsBackTo8080: an OPI that does not pass ZAD_PORT yet must keep the
// behaviour it has today. This is what makes publishing this image ahead of the OPI change
// a no-op rather than a change in production.
func TestListenPortFallsBackTo8080(t *testing.T) {
	if got := loadConfig().port; got != defaultPort {
		t.Fatalf("without ZAD_PORT the waker should stay on %d, got %d", defaultPort, got)
	}
}

// TestSurroundingWhitespaceIsIgnored: the same courtesy ZAD_WAKE_MODE already gets. A
// value that plainly means 8000 must not silently land on the fallback -- listening on the
// wrong port is the failure this whole change is about.
func TestSurroundingWhitespaceIsIgnored(t *testing.T) {
	t.Setenv("ZAD_PORT", "  8000\n")

	if got := loadConfig().port; got != 8000 {
		t.Fatalf("a padded ZAD_PORT should still be read, got %d", got)
	}
}

// TestAnUnusablePortFallsBackInsteadOfFailing: the waker is what a visitor sees instead of
// an error page. A typo in the value must not turn that into a CrashLoopBackOff.
func TestAnUnusablePortFallsBackInsteadOfFailing(t *testing.T) {
	for _, value := range []string{"", "http", "0", "-1", "65536"} {
		t.Run(value, func(t *testing.T) {
			t.Setenv("ZAD_PORT", value)

			if got := loadConfig().port; got != defaultPort {
				t.Fatalf("ZAD_PORT=%q should fall back to %d, got %d", value, defaultPort, got)
			}
		})
	}
}

// TestDisabledModeServes503AndNeverCallsZad covers the mode in front of a deployment that
// was switched off on purpose: every path answers the switched-off page with HTTP 503, and
// no request ever leaves the pod. The ZAD stand-in counts both status calls and wake
// calls, so a reintroduced poll or wake fails this test rather than silently offering a
// door that ZAD refuses to open.
func TestDisabledModeServes503AndNeverCallsZad(t *testing.T) {
	srv := newStatusServer()
	t.Cleanup(srv.Close)
	w := newWaker(config{
		apiURL:     srv.URL,
		project:    "demo",
		deployment: "web",
		title:      "web",
		mode:       modeDisabled,
	})
	handler := w.routes()

	for _, path := range []string{"/", "/deep/link", "/__zad/status", "/__zad/wake"} {
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
		if rec.Code != http.StatusServiceUnavailable {
			t.Fatalf("%s should answer 503, got %d", path, rec.Code)
		}
		if !strings.Contains(rec.Body.String(), "Deze applicatie is uitgeschakeld") {
			t.Fatalf("%s should serve the switched-off page, got %q", path, rec.Body.String())
		}
	}
	if got := srv.calls.Load() + srv.wakes.Load(); got != 0 {
		t.Fatalf("disabled mode must not talk to ZAD, saw %d calls", got)
	}
}

// TestDisabledModeStaysInTraffic: nothing sets appReady in this mode, so the readiness
// probe must keep answering 200. A pod that took itself out of the EndpointSlice would
// leave the hostname with no endpoints at all, which is the router's bare error again.
func TestDisabledModeStaysInTraffic(t *testing.T) {
	w := newWaker(config{mode: modeDisabled})

	if got := readyCode(t, w); got != http.StatusOK {
		t.Fatalf("readiness should stay 200 in disabled mode, got %d", got)
	}
}

// TestDisabledModeIsAKnownMode: the mode arrives as ZAD_WAKE_MODE, and an unknown value
// falls back to "auto" -- which wakes. So the value has to be in the switch.
func TestDisabledModeIsAKnownMode(t *testing.T) {
	t.Setenv("ZAD_WAKE_MODE", "disabled")

	if got := loadConfig().mode; got != modeDisabled {
		t.Fatalf("ZAD_WAKE_MODE=disabled should give %q, got %q", modeDisabled, got)
	}
}

// TestDisabledPageShowsTheReasonEscaped: the reason is text the user typed in the portal,
// so it is shown, and shown as text rather than markup.
func TestDisabledPageShowsTheReasonEscaped(t *testing.T) {
	w := newWaker(config{title: "web", mode: modeDisabled, description: "Lek in <b>login</b>"})
	rec := httptest.NewRecorder()
	w.routes().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/", nil))
	body := rec.Body.String()
	if !strings.Contains(body, "Lek in &lt;b&gt;login&lt;/b&gt;") {
		t.Fatalf("the reason should be on the page, escaped, got %q", body)
	}
}

// TestDisabledPageWithoutReasonHasNoEmptyParagraph: no reason, only the one sentence.
func TestDisabledPageWithoutReasonHasNoEmptyParagraph(t *testing.T) {
	w := newWaker(config{title: "web", mode: modeDisabled})
	rec := httptest.NewRecorder()
	w.routes().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/", nil))
	if strings.Contains(rec.Body.String(), `class="reden"`) {
		t.Fatalf("without a reason the page should hold no reason element, got %q", rec.Body.String())
	}
}

// TestExpiredWakeRearms is RC-494: the waker asked for a wake, the app never became
// ready (a readiness probe that always fails, say), the sweeper put the deployment back
// to sleep -- and the waker stayed latched. On production that lasted three days: every
// visitor got the page, nobody got a wake call. ZAD reporting the deployment asleep
// again after the wake call means that wake is over, so the next visit wakes afresh.
func TestExpiredWakeRearms(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	w := testWakerInMode(t, srv, "auto", 20*time.Millisecond, 20*time.Millisecond)

	// The first visitor's wake. The deployment goes to "waking" and never gets ready.
	w.handlePage(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/", nil))
	waitFor(t, 2*time.Second, "the first wake to reach ZAD", func() bool { return srv.wakes.Load() == 1 })
	waitFor(t, 2*time.Second, "a status poll after that wake", func() bool { return srv.calls.Load() >= 1 })
	if !w.wakeRequested.Load() {
		t.Fatal("a wake in progress must stay latched while ZAD reports waking")
	}

	// The sweeper gives up on the wake and puts the deployment back to sleep.
	srv.sleepState.Store("sleeping")
	waitFor(t, 2*time.Second, "the waker to release the expired wake", func() bool {
		return !w.wakeRequested.Load()
	})

	// The proof: the next visitor's wake reaches ZAD a second time.
	w.handlePage(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/", nil))
	waitFor(t, 2*time.Second, "the second wake to reach ZAD", func() bool { return srv.wakes.Load() == 2 })
}

// TestSleepingFromBeforeTheWakeDoesNotRearm is the race that makes the release above
// dangerous: a status poll that left before the wake call returned is still carrying
// "sleeping" from before the wake. Acting on it would release the single-flight on the
// first poll after every wake, so every single visitor would wake the deployment again.
func TestSleepingFromBeforeTheWakeDoesNotRearm(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	w := newWaker(config{apiURL: srv.URL, project: "demo", deployment: "web", mode: "auto"})

	w.wake()
	if got := srv.wakes.Load(); got != 1 {
		t.Fatalf("the wake should have reached ZAD once, got %d", got)
	}
	departed := w.wakeDoneAt.Load() - int64(time.Millisecond)

	w.releaseExpiredWake(departed, "sleeping")

	if !w.wakeRequested.Load() {
		t.Fatal("a status fetched before the wake call returned must not release the single-flight")
	}
	w.wake()
	if got := srv.wakes.Load(); got != 1 {
		t.Fatalf("a stale sleeping answer must not cause a second wake, got %d calls", got)
	}
}

// TestOldOpiWithoutSleepStateStaysLatched: sleep_state arrived in RC-119, so an older OPI
// does not send it. Without that field the waker behaves exactly as it did, and only the
// ready-to-sleeping transition releases the wake.
func TestOldOpiWithoutSleepStateStaysLatched(t *testing.T) {
	srv := statusServerWithoutSleepState()
	defer srv.Close()
	w := testWakerInMode(t, srv, "auto", 20*time.Millisecond, 20*time.Millisecond)

	w.handlePage(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/", nil))
	waitFor(t, 2*time.Second, "the wake to reach ZAD", func() bool { return srv.wakes.Load() == 1 })
	waitFor(t, 2*time.Second, "several status polls after the wake", func() bool { return srv.calls.Load() >= 3 })

	if !w.wakeRequested.Load() {
		t.Fatal("an answer without sleep_state must not release the single-flight")
	}
	if got := srv.wakes.Load(); got != 1 {
		t.Fatalf("exactly one wake per sleep cycle, got %d", got)
	}
}

// TestFailedWakeRetriesAfterThePause: an OPI that was briefly unreachable used to disable
// a waker for the rest of its pod life. ZAD repairs itself, so after errorRetryAfter the
// next visit tries again -- and not before, or a down OPI gets a wake call per visitor.
func TestFailedWakeRetriesAfterThePause(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	w := newWaker(config{apiURL: srv.URL, project: "demo", deployment: "web", mode: "auto"})

	// The state a wake leaves behind when OPI did not answer three times over.
	w.wakeRequested.Store(true)
	w.state.Store("error")
	w.wakeFailedAt.Store(time.Now().UnixNano())

	w.wake()
	if got := srv.wakes.Load(); got != 0 {
		t.Fatalf("a wake that just failed must not be retried at once, got %d calls", got)
	}

	w.wakeFailedAt.Store(time.Now().Add(-errorRetryAfter - time.Second).UnixNano())
	w.wake()
	if got := srv.wakes.Load(); got != 1 {
		t.Fatalf("after the pause the next visit should wake again, got %d calls", got)
	}
	if w.currentState() != "waking" {
		t.Fatalf("state should be waking after the retry, got %q", w.currentState())
	}
}

// TestConfirmModeRetriesTheFailedWakeOnTheNextVisit: in confirm mode nothing calls wake
// until the button is pressed, and that button is not on the page while the error panel
// is the open one. The visit itself therefore has to re-arm, or a briefly unreachable OPI
// switches that waker off for the rest of the pod's life -- confirm is the default mode.
func TestConfirmModeRetriesTheFailedWakeOnTheNextVisit(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	w := newWaker(config{apiURL: srv.URL, project: "demo", deployment: "web", title: "web", mode: "confirm"})
	handler := w.routes()

	// What a wake leaves behind when OPI did not answer, longer ago than the pause.
	w.wakeRequested.Store(true)
	w.state.Store("error")
	w.wakeFailedAt.Store(time.Now().Add(-errorRetryAfter - time.Second).UnixNano())

	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/", nil))
	if open := openPanel(t, rec.Body.String()); open != "confirm" {
		t.Fatalf("after the pause the visitor should get the button back, got the %s panel", open)
	}

	handler.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(http.MethodPost, "/__zad/wake", nil))
	if got := srv.wakes.Load(); got != 1 {
		t.Fatalf("the click after the pause should reach ZAD, got %d wake calls", got)
	}
}

// TestOnlyPostWakes: a wake changes state, so every other method is refused. Without this
// an <img src="https://<sleeping-app>/__zad/wake"> on any other site wakes the deployment,
// which in confirm mode is exactly what the button is there to prevent.
func TestOnlyPostWakes(t *testing.T) {
	for _, mode := range []string{"auto", "confirm", "manual"} {
		for _, method := range []string{http.MethodGet, http.MethodHead, http.MethodPut} {
			t.Run(mode+"/"+method, func(t *testing.T) {
				srv := newStatusServer()
				defer srv.Close()
				w := newWaker(config{apiURL: srv.URL, project: "demo", deployment: "web", title: "web", mode: mode})

				rec := httptest.NewRecorder()
				w.routes().ServeHTTP(rec, httptest.NewRequest(method, "/__zad/wake", nil))

				if rec.Code != http.StatusMethodNotAllowed {
					t.Fatalf("%s should be refused with 405, got %d", method, rec.Code)
				}
				if got := rec.Header().Get("Allow"); got != http.MethodPost {
					t.Fatalf("the refusal should name the one allowed method, got Allow: %q", got)
				}
				if got := srv.wakes.Load(); got != 0 {
					t.Fatalf("%s must not reach ZAD, got %d wake calls", method, got)
				}
				if w.lastVisitor.Load() != 0 {
					t.Fatalf("%s must not count as a visitor waiting for an answer", method)
				}
			})
		}
	}
}

// TestPostStillWakes is the other half: the button's POST does what it always did, and
// manual mode still refuses it with 403 rather than 405.
func TestPostStillWakes(t *testing.T) {
	for mode, wantCode := range map[string]int{"auto": http.StatusAccepted, "confirm": http.StatusAccepted, "manual": http.StatusForbidden} {
		t.Run(mode, func(t *testing.T) {
			srv := newStatusServer()
			defer srv.Close()
			w := newWaker(config{apiURL: srv.URL, project: "demo", deployment: "web", title: "web", mode: mode})

			rec := httptest.NewRecorder()
			w.routes().ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/__zad/wake", nil))

			if rec.Code != wantCode {
				t.Fatalf("POST in %s mode should answer %d, got %d", mode, wantCode, rec.Code)
			}
			wantWakes := int64(1)
			if mode == "manual" {
				wantWakes = 0
			}
			if got := srv.wakes.Load(); got != wantWakes {
				t.Fatalf("POST in %s mode should make %d wake calls, got %d", mode, wantWakes, got)
			}
		})
	}
}

// TestAwakeWithoutTheAppFailsTheWake is RC-586: on production (11-12-2026) OPI accepted a
// wake, its processing of the deployment failed on a migrating Keycloak, and the sweeper put
// the project file back to "awake". The render of that wake never reached the cluster, so the
// app stayed at zero pods and this pod kept serving its page -- latched forever, because
// releaseExpiredWake only releases on "sleeping". ZAD calling the deployment awake while the
// app is not back means this wake failed, and a failed wake is one the next visit retries.
func TestAwakeWithoutTheAppFailsTheWake(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	w := newWaker(config{apiURL: srv.URL, project: "demo", deployment: "web", mode: "auto"})

	w.wake()
	// Older than the grace: the render has had every chance to arrive.
	w.wakeDoneAt.Store(time.Now().Add(-awakeWithoutAppGrace - time.Second).UnixNano())

	w.failStrandedWake(time.Now().UnixNano(), "awake")

	if w.currentState() != "error" {
		t.Fatalf("a wake that never landed should put the waker in error, got %q", w.currentState())
	}
	if w.wakeFailedAt.Load() == 0 {
		t.Fatal("the failure has to be stamped, or releaseFailedWake never retries")
	}
}

// TestAwakeWithinTheGraceKeepsWaiting: between ZAD committing "awake" and the render that
// removes this pod, awake-without-the-app is the normal picture. Failing on it at once would
// turn every successful wake into an error panel.
func TestAwakeWithinTheGraceKeepsWaiting(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	w := newWaker(config{apiURL: srv.URL, project: "demo", deployment: "web", mode: "auto"})

	w.wake()
	w.failStrandedWake(time.Now().UnixNano(), "awake")

	if w.currentState() != "waking" {
		t.Fatalf("inside the grace the waker should still be waking, got %q", w.currentState())
	}
	if w.wakeFailedAt.Load() != 0 {
		t.Fatal("inside the grace nothing failed yet")
	}
}

// TestStrandedWakeRetriesAfterThePause is what the failure is for: with a new OPI the retried
// call makes ZAD re-render the deployment, so this is the half that actually repairs it.
func TestStrandedWakeRetriesAfterThePause(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	w := newWaker(config{apiURL: srv.URL, project: "demo", deployment: "web", mode: "auto"})

	w.wake()
	w.wakeDoneAt.Store(time.Now().Add(-awakeWithoutAppGrace - time.Second).UnixNano())
	w.failStrandedWake(time.Now().UnixNano(), "awake")

	w.wake()
	if got := srv.wakes.Load(); got != 1 {
		t.Fatalf("a wake that just failed must not be retried at once, got %d calls", got)
	}

	w.wakeFailedAt.Store(time.Now().Add(-errorRetryAfter - time.Second).UnixNano())
	w.wake()
	if got := srv.wakes.Load(); got != 2 {
		t.Fatalf("after the pause the next visit should ask ZAD again, got %d calls", got)
	}
}

// TestAwakeFromBeforeTheWakeDoesNotFail is the mirror of
// TestSleepingFromBeforeTheWakeDoesNotRearm: a status poll that left before the wake call
// returned still carries the old "awake". Acting on it would fail every wake on its first
// poll.
func TestAwakeFromBeforeTheWakeDoesNotFail(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	w := newWaker(config{apiURL: srv.URL, project: "demo", deployment: "web", mode: "auto"})

	w.wake()
	w.wakeDoneAt.Store(time.Now().Add(-awakeWithoutAppGrace - time.Second).UnixNano())
	departed := w.wakeDoneAt.Load() - int64(time.Millisecond)

	w.failStrandedWake(departed, "awake")

	if w.wakeFailedAt.Load() != 0 {
		t.Fatal("a status fetched before the wake call returned must not fail that wake")
	}
}

// TestWakingStaysLatched: while ZAD is still working on the wake there is nothing wrong.
// The deadline of OPI and its sweeper decide when a "waking" is over, and the answer after
// that is "awake" -- which is the case above.
func TestWakingStaysLatched(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	w := testWakerInMode(t, srv, "auto", 20*time.Millisecond, 20*time.Millisecond)

	w.handlePage(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/", nil))
	waitFor(t, 2*time.Second, "the wake to reach ZAD", func() bool { return srv.wakes.Load() == 1 })
	w.wakeDoneAt.Store(time.Now().Add(-awakeWithoutAppGrace - time.Second).UnixNano())
	waitFor(t, 2*time.Second, "several status polls after the wake", func() bool { return srv.calls.Load() >= 3 })

	if w.currentState() != "waking" {
		t.Fatalf("a wake ZAD still reports as waking must stay latched, got %q", w.currentState())
	}
	if got := srv.wakes.Load(); got != 1 {
		t.Fatalf("exactly one wake while ZAD reports waking, got %d", got)
	}
}

// TestStrandedWakeFailsOnceAndNoMore: the polls keep coming after the failure, and each one
// would push the retry pause forward again -- so the retry would never arrive.
func TestStrandedWakeFailsOnceAndNoMore(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	w := newWaker(config{apiURL: srv.URL, project: "demo", deployment: "web", mode: "auto"})

	w.wake()
	w.wakeDoneAt.Store(time.Now().Add(-awakeWithoutAppGrace - time.Second).UnixNano())
	w.failStrandedWake(time.Now().UnixNano(), "awake")
	first := w.wakeFailedAt.Load()

	w.failStrandedWake(time.Now().UnixNano(), "awake")

	if w.wakeFailedAt.Load() != first {
		t.Fatal("a second poll must not restamp the failure, or errorRetryAfter never passes")
	}
}

// TestStrandedWakeThroughTheRealPoller: the same thing through checkStatus, so the wiring in
// the poll loop is covered and not only the function.
func TestStrandedWakeThroughTheRealPoller(t *testing.T) {
	srv := newStatusServer()
	defer srv.Close()
	w := testWakerInMode(t, srv, "auto", 20*time.Millisecond, 20*time.Millisecond)

	w.handlePage(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/", nil))
	waitFor(t, 2*time.Second, "the wake to reach ZAD", func() bool { return srv.wakes.Load() == 1 })
	// The sweeper reverted the stuck wake; the app never came back.
	w.wakeDoneAt.Store(time.Now().Add(-awakeWithoutAppGrace - time.Second).UnixNano())
	srv.sleepState.Store("awake")

	waitFor(t, 2*time.Second, "the waker to report the failed wake", func() bool {
		return w.currentState() == "error"
	})
	if readyCode(t, w) != http.StatusOK {
		t.Fatal("the waker still serves the traffic of a deployment whose app is down")
	}
}
