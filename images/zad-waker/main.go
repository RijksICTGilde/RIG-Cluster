// Command zad-waker is the tiny pod that stands in for a sleeping ZAD deployment.
//
// When a deployment is in sleep-mode its app runs at replicas 0, so a separate,
// always-running pod must catch the request, show an "application is starting" page
// and ask ZAD to wake the deployment. This is that pod. It shares the app's Service
// and Ingress (same app label), so while the app has zero pods the waker is the only
// endpoint; once the app is back its readiness probe flips and it takes itself out of
// the EndpointSlice, and when the app sleeps again it flips back and takes over.
//
// Design goals: minimal footprint (100m CPU / 64Mi), non-root, no writable paths,
// single-flight wake (a hundred simultaneous visitors cause exactly one wake call per
// sleep cycle), and no questions asked on behalf of nobody (see idlePollInterval).
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"html/template"
	"log"
	"net/http"
	"os"
	"runtime/debug"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
)

// idlePollInterval is how often the waker asks ZAD for the status while nobody is
// waiting for the answer. It is deliberately not zero: a deployment can be woken from
// outside -- zadctl, the API, the portal -- with no browser anywhere near it, and the pod
// has to find that out by itself. Its /__zad/ready is inverted (200 while the app is NOT
// back), so a pod that stopped asking would keep answering 200 and stay in the
// EndpointSlice while the app runs: a wake page in front of a woken application.
//
// The fast cadence (ZAD_POLL_INTERVAL_SEC, 3s) is what someone who clicked "start" needs;
// it applies whenever there is such a someone. See waiting.
const idlePollInterval = 30 * time.Second

// defaultPort is the fallback when ZAD_PORT is absent or unusable.
//
// The waker has no Service of its own: it joins the application's Service by carrying the
// same app label, so it has to listen on whatever port that Service targets. That port is
// the application component's, and it is 8080 for some projects and not for others -- a
// waker on the wrong port is selected by the Service, passes its own probes, and answers
// nothing, which is exactly how this went unnoticed. OPI passes the right port in ZAD_PORT;
// this default only keeps an older OPI, which passes nothing, behaving as it did.
const defaultPort = 8080

// modeDisabled is the mode in front of a deployment that was switched off on purpose
// (ZAD's deployment-shutdown). The pod then serves one fixed page with HTTP 503 on every
// path, asks ZAD nothing and needs no wake token: there is no way back except somebody
// switching the deployment on again, so a wake call or a status poll would only offer a
// door that ZAD refuses to open.
const modeDisabled = "disabled"

// How long a failed wake waits before retry (60s, since ZAD repairs itself).
const errorRetryAfter = 60 * time.Second

// awakeWithoutAppGrace is how long ZAD may report a deployment awake while the app is not
// back before this pod calls its own wake failed. It covers the two moments where that
// combination is normal: between ZAD committing "awake" and the render that removes this
// pod, and an app still cold-starting after the sweeper reverted a stuck wake. Past it the
// wake never landed -- a waker only exists while the deployment is rendered asleep -- so
// the retry has to be re-armed or this pod waits forever.
const awakeWithoutAppGrace = 2 * time.Minute

// config is the waker's runtime configuration, all from the ConfigMap/Secret env.
type config struct {
	apiURL       string
	project      string
	deployment   string
	title        string
	description  string
	mode         string        // auto | confirm | manual
	pollInterval time.Duration // while someone is waiting
	idleInterval time.Duration // while nobody is
	token        string
	port         int // the HTTP port to listen on
}

func loadConfig() config {
	poll := 3
	if v, err := strconv.Atoi(os.Getenv("ZAD_POLL_INTERVAL_SEC")); err == nil && v > 0 {
		poll = v
	}
	port := defaultPort
	// A port outside 1-65535 is not a port. Falling back beats refusing to start: the
	// waker is what a visitor sees instead of an error page, so a bad value must not turn
	// the wait into a CrashLoopBackOff.
	if v, err := strconv.Atoi(strings.TrimSpace(os.Getenv("ZAD_PORT"))); err == nil && v > 0 && v <= 65535 {
		port = v
	}
	mode := strings.ToLower(strings.TrimSpace(os.Getenv("ZAD_WAKE_MODE")))
	switch mode {
	case "auto", "confirm", "manual", modeDisabled:
	default:
		mode = "auto"
	}
	return config{
		apiURL:       strings.TrimRight(os.Getenv("ZAD_API_URL"), "/"),
		project:      os.Getenv("ZAD_PROJECT"),
		deployment:   os.Getenv("ZAD_DEPLOYMENT"),
		title:        firstNonEmpty(os.Getenv("ZAD_APP_TITLE"), os.Getenv("ZAD_DEPLOYMENT")),
		description:  os.Getenv("ZAD_APP_DESCRIPTION"),
		mode:         mode,
		pollInterval: time.Duration(poll) * time.Second,
		idleInterval: idlePollInterval,
		token:        os.Getenv("ZAD_WAKE_TOKEN"),
		port:         port,
	}
}

// The two pages, with their NLDD assets embedded.
var (
	pageTemplate         = template.Must(template.ParseFS(templateFS, "templates/page.html"))
	disabledPageTemplate = template.Must(template.ParseFS(templateFS, "templates/disabled.html"))
)

func firstNonEmpty(values ...string) string {
	for _, v := range values {
		if v != "" {
			return v
		}
	}
	return ""
}

// waker holds the mutable state shared across handlers.
type waker struct {
	cfg           config
	client        *http.Client
	appReady      atomic.Bool  // true while the app is back; /__zad/ready answers 503, and flips back when the app sleeps again
	state         atomic.Value // "idle" | "waking" | "ready" | "error"
	started       time.Time
	lastVisitor   atomic.Int64  // UnixNano of the last request from someone who is waiting
	wakeRequested atomic.Bool   // Single-flight guard: true while this wake cycle runs
	wakeDoneAt    atomic.Int64  // UnixNano of a successful wake call; 0 if none yet
	wakeFailedAt  atomic.Int64  // UnixNano of a failed wake call
	nudge         chan struct{} // wakes the poller from its slow cadence at once
}

func newWaker(cfg config) *waker {
	w := &waker{
		cfg:     cfg,
		client:  &http.Client{Timeout: 10 * time.Second},
		started: time.Now(),
		nudge:   make(chan struct{}, 1),
	}
	w.state.Store("idle")
	return w
}

func (w *waker) currentState() string {
	if s, ok := w.state.Load().(string); ok {
		return s
	}
	return "idle"
}

// waiting reports whether anyone is waiting for the status answer right now.
//
// Three situations count, and nothing else does. A visitor whose browser is on the waker
// page polls /__zad/status every two seconds, so a recent request there (or on the page
// itself) means a human is looking at a spinner. And a wake this pod asked for is in
// progress, which means the app is cold-starting while traffic arrives, so the handover
// has to be noticed the moment it happens -- even if that visitor closed the tab. Once
// the app IS back the answer is no longer awaited here at all: the visitor has been
// handed over to the real app, so only the idle cadence remains for noticing the wake
// cycle is over and the app has gone back to sleep.
//
// A wake that FAILED is not in progress; it must not hold the fast cadence for the rest
// of the pod's life. The probes (/__zad/healthz, /__zad/ready) deliberately do not count:
// the kubelet hits those constantly, and treating them as visitors would mean the waker
// always considers someone to be waiting -- which is the situation this replaces.
func (w *waker) waiting() bool {
	if w.wakeRequested.Load() && !w.appReady.Load() && w.currentState() != "error" {
		return true
	}
	last := w.lastVisitor.Load()
	if last == 0 {
		return false
	}
	// Three fast intervals of tolerance: a browser polls every 2s, so a single dropped
	// request does not drop the waker back to its slow cadence mid-wait.
	return time.Since(time.Unix(0, last)) < 3*w.cfg.pollInterval
}

// nextInterval is the pause before the next status call: fast while someone waits.
func (w *waker) nextInterval() time.Duration {
	if w.waiting() {
		return w.cfg.pollInterval
	}
	return w.cfg.idleInterval
}

// noteVisitor records that someone is waiting for the answer.
//
// It nudges the poller only when it was NOT already in a waiting state. That matters: the
// page polls /__zad/status every two seconds, and nudging on each of those would make the
// waker ask ZAD faster than pollInterval. Nudging on the transition instead gives the
// arriving visitor an immediate check -- so nobody waits longer than before this change
// -- and leaves the rate to the ticker after that.
func (w *waker) noteVisitor() {
	wasWaiting := w.waiting()
	w.lastVisitor.Store(time.Now().UnixNano())
	if !wasWaiting {
		w.kick()
	}
}

// kick asks the poller to check now instead of sitting out the rest of its pause.
func (w *waker) kick() {
	select {
	case w.nudge <- struct{}{}:
	default:
	}
}

// wake asks ZAD to wake the deployment (single-flight: one call per wake cycle).
func (w *waker) wake() {
	if w.cfg.mode == "manual" {
		return
	}
	w.releaseFailedWake()
	if !w.wakeRequested.CompareAndSwap(false, true) {
		return
	}
	w.state.Store("waking")
	// A wake is now in progress, so the handover matters even if the visitor walks
	// away: poll at the fast cadence and check straight away.
	w.kick()
	url := fmt.Sprintf("%s/api/sleep-mode/%s/%s/wake", w.cfg.apiURL, w.cfg.project, w.cfg.deployment)
	var lastErr error
	for attempt := 1; attempt <= 3; attempt++ {
		req, err := http.NewRequest(http.MethodPost, url, nil)
		if err != nil {
			lastErr = err
			break
		}
		req.Header.Set("X-Wake-Token", w.cfg.token)
		resp, err := w.client.Do(req)
		if err == nil {
			resp.Body.Close()
			if resp.StatusCode < 300 {
				w.wakeDoneAt.Store(time.Now().UnixNano())
				log.Printf("wake requested for %s/%s (status %d)", w.cfg.project, w.cfg.deployment, resp.StatusCode)
				return
			}
			lastErr = fmt.Errorf("wake returned status %d", resp.StatusCode)
		} else {
			lastErr = err
		}
		time.Sleep(time.Duration(attempt) * 2 * time.Second)
	}
	log.Printf("wake failed for %s/%s: %v", w.cfg.project, w.cfg.deployment, lastErr)
	w.wakeFailedAt.Store(time.Now().UnixNano())
	w.state.Store("error")
}

// releaseWake clears the single-flight so the next visitor triggers a fresh wake call.
func (w *waker) releaseWake() {
	w.wakeDoneAt.Store(0)
	w.wakeFailedAt.Store(0)
	w.state.Store("idle")
	w.wakeRequested.Store(false)
}

// releaseFailedWake re-arms a wake that failed, once errorRetryAfter has passed. It runs
// on every page visit and at the start of wake, so the retry is driven by a visit or a
// click rather than a timer. The swap keeps two simultaneous visitors from both
// releasing, which would hand the single-flight back after one of them already took it.
func (w *waker) releaseFailedWake() {
	failed := w.wakeFailedAt.Load()
	if failed == 0 || time.Since(time.Unix(0, failed)) < errorRetryAfter {
		return
	}
	if !w.wakeFailedAt.CompareAndSwap(failed, 0) {
		return
	}
	log.Printf("retrying the failed wake for %s/%s", w.cfg.project, w.cfg.deployment)
	w.releaseWake()
}

// poll runs for the pod's lifetime, checking ZAD's status endpoint. As soon as the app
// is back the waker marks it ready, which makes /__zad/ready return 503 so Kubernetes
// removes the waker from the Service endpoints -- the app takes over with no gap. When
// the app goes back to sleep the waker steps back in: this pod may well survive its own
// sleep cycle (nothing guarantees the waker Deployment is replaced between two sleeps),
// and a pod that cannot step back in would answer 503 forever in front of a re-sleeping
// deployment -- no endpoints at all on the Service, and no way to wake it.
//
// It asks at two speeds. While someone is waiting for the answer it asks every
// pollInterval (3s), exactly as before: that person must not wait longer than they used
// to. While nobody is waiting it drops to idlePollInterval, because a sleeping deployment
// with zero visitors used to cost 1200 status calls per hour -- each one a kubectl call
// against the apiserver -- for an answer nobody read. The same idle cadence applies while
// the app is awake: the waiting party has moved to the real app.
//
// It never stops asking. That is the point of the slow cadence rather than a pause: a
// wake started from zadctl, the API or the portal has no browser behind it, and a sleep
// has no messenger at all -- the pod learns both only by asking.
func (w *waker) poll(ctx context.Context) {
	url := fmt.Sprintf("%s/api/sleep-mode/%s/%s/status", w.cfg.apiURL, w.cfg.project, w.cfg.deployment)
	timer := time.NewTimer(w.nextInterval())
	defer timer.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-w.nudge:
			// A visitor arrived while the waker was on its slow cadence. Check now
			// instead of sitting out the remaining pause.
			if !timer.Stop() {
				select {
				case <-timer.C:
				default:
				}
			}
		case <-timer.C:
		}
		w.checkStatus(ctx, url)
		timer.Reset(w.nextInterval())
	}
}

// checkStatus asks ZAD whether the app is back. Only a status fetched after a successful
// wake call matters: an earlier poll may carry stale data.
func (w *waker) checkStatus(ctx context.Context, url string) {
	askedAt := time.Now().UnixNano()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return
	}
	req.Header.Set("X-Wake-Token", w.cfg.token)
	resp, err := w.client.Do(req)
	if err != nil {
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return
	}
	var body struct {
		State      string `json:"state"`
		SleepState string `json:"sleep_state"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&body)
	switch body.State {
	case "ready":
		if !w.appReady.Swap(true) {
			log.Printf("app %s/%s is back; waker stepping out of traffic", w.cfg.project, w.cfg.deployment)
		}
		w.state.Store("ready")
	case "starting":
		// The app went back to sleep. Step in again: serve traffic, and release the
		// wake's single-flight so this sleep cycle's first visitor triggers a fresh call.
		if w.appReady.Swap(false) {
			w.releaseWake()
			log.Printf("app %s/%s went back to sleep; waker stepping into traffic", w.cfg.project, w.cfg.deployment)
			return
		}
		w.releaseExpiredWake(askedAt, body.SleepState)
		w.failStrandedWake(askedAt, body.SleepState)
	}
}

// releaseExpiredWake releases the wake when ZAD reports the deployment back to sleep,
// even though the app never became ready. Only a status asked after the wake succeeded matters.
func (w *waker) releaseExpiredWake(askedAt int64, sleepState string) {
	done := w.wakeDoneAt.Load()
	if sleepState != "sleeping" || done == 0 || askedAt <= done || !w.wakeRequested.Load() {
		return
	}
	log.Printf("wake for %s/%s is over without the app becoming ready; the next visitor wakes again",
		w.cfg.project, w.cfg.deployment)
	w.releaseWake()
}

// failStrandedWake fails a wake that ZAD accepted but never rendered: the deployment is
// awake while the app is not back and this pod is still serving its page. The failure is
// what re-arms the retry, so the next visit or click asks ZAD again (and that call makes
// ZAD re-render the deployment). Only a status asked after the wake succeeded counts, and
// only once per wake: the swap keeps later polls from pushing the retry away.
func (w *waker) failStrandedWake(askedAt int64, sleepState string) {
	done := w.wakeDoneAt.Load()
	if sleepState != "awake" || done == 0 || askedAt <= done || !w.wakeRequested.Load() {
		return
	}
	if time.Since(time.Unix(0, done)) < awakeWithoutAppGrace {
		return
	}
	if !w.wakeFailedAt.CompareAndSwap(0, time.Now().UnixNano()) {
		return
	}
	w.state.Store("error")
	log.Printf("wake for %s/%s never landed: ZAD reports the deployment awake while the app is not back; "+
		"reporting a failed wake so the next visit asks again", w.cfg.project, w.cfg.deployment)
}

func (w *waker) handleHealthz(rw http.ResponseWriter, _ *http.Request) {
	rw.WriteHeader(http.StatusOK)
	_, _ = rw.Write([]byte("ok"))
}

// handleReady is deliberately inverted: 200 while the app is NOT back (so the waker
// serves traffic), 503 once it is (so the waker leaves the EndpointSlice). The flip is
// not one way: when the app sleeps again this returns to 200 and the waker is back.
func (w *waker) handleReady(rw http.ResponseWriter, _ *http.Request) {
	if w.appReady.Load() {
		rw.WriteHeader(http.StatusServiceUnavailable)
		return
	}
	rw.WriteHeader(http.StatusOK)
}

// handleStatus is what the waker page polls every two seconds, so a request here is the
// signal that a human is sitting in front of a spinner and the fast cadence applies.
func (w *waker) handleStatus(rw http.ResponseWriter, _ *http.Request) {
	w.noteVisitor()
	rw.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(rw).Encode(map[string]any{
		"state":       w.currentState(),
		"title":       w.cfg.title,
		"description": w.cfg.description,
		"mode":        w.cfg.mode,
		"elapsed":     int(time.Since(w.started).Seconds()),
	})
}

func (w *waker) handleWake(rw http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		rw.Header().Set("Allow", http.MethodPost)
		http.Error(rw, "waking requires POST", http.StatusMethodNotAllowed)
		return
	}
	w.noteVisitor()
	if w.cfg.mode == "manual" {
		http.Error(rw, "waking is disabled in manual mode", http.StatusForbidden)
		return
	}
	w.wake()
	rw.WriteHeader(http.StatusAccepted)
}

func (w *waker) handleRobots(rw http.ResponseWriter, _ *http.Request) {
	rw.Header().Set("Content-Type", "text/plain")
	_, _ = rw.Write([]byte("User-agent: *\nDisallow: /\n"))
}

// handlePage serves the "application is starting" page for every other request. In
// auto mode a browser GET (not an asset, not a /__zad path) also triggers the wake.
func (w *waker) handlePage(rw http.ResponseWriter, r *http.Request) {
	if r.URL.Path != "/favicon.ico" && !strings.HasPrefix(r.URL.Path, "/__zad") {
		// Someone is at the door in every mode, including the ones that do not wake by
		// themselves: in confirm mode they are about to press the button, in manual mode
		// an admin may be waking it elsewhere right now.
		w.noteVisitor()
		// A visit is also what retries a wake that failed: in confirm mode the click
		// never comes while the error panel is the open one.
		w.releaseFailedWake()
		if w.cfg.mode == "auto" && r.Method == http.MethodGet {
			w.wake()
		}
	}
	rw.Header().Set("X-Robots-Tag", "noindex")
	rw.Header().Set("Content-Type", "text/html; charset=utf-8")
	rw.WriteHeader(http.StatusOK)
	_ = pageTemplate.Execute(rw, map[string]any{
		"Title":       w.cfg.title,
		"Description": w.cfg.description,
		"Mode":        w.cfg.mode,
		"Assets":      assetURL(),
		"State":       w.initialState(),
	})
}

// initialState is the panel the server renders open, so the page also reads without
// JavaScript: in auto mode the GET has just asked for the wake, so it is starting.
func (w *waker) initialState() string {
	if w.currentState() == "error" {
		return "error"
	}
	switch w.cfg.mode {
	case "confirm", "manual":
		return w.cfg.mode
	default:
		return "loading"
	}
}

// handleDisabledPage answers every path with the switched-off page and HTTP 503, so a
// visitor (and a monitor) sees that this deployment is off rather than broken.
func (w *waker) handleDisabledPage(rw http.ResponseWriter, _ *http.Request) {
	rw.Header().Set("X-Robots-Tag", "noindex")
	rw.Header().Set("Content-Type", "text/html; charset=utf-8")
	rw.WriteHeader(http.StatusServiceUnavailable)
	_ = disabledPageTemplate.Execute(rw, map[string]any{
		"Title":  w.cfg.title,
		"Reason": w.cfg.description,
		"Assets": assetURL(),
	})
}

func (w *waker) routes() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/__zad/healthz", w.handleHealthz)
	mux.HandleFunc("/__zad/ready", w.handleReady)
	// In every mode, the switched-off page carries the same stylesheet and script.
	mux.HandleFunc(assetPrefix, handleAsset)
	if w.cfg.mode == modeDisabled {
		// No status, no wake: the routes that talk to ZAD do not exist in this mode.
		mux.HandleFunc("/robots.txt", w.handleRobots)
		mux.HandleFunc("/", w.handleDisabledPage)
		return mux
	}
	mux.HandleFunc("/__zad/status", w.handleStatus)
	mux.HandleFunc("/__zad/wake", w.handleWake)
	mux.HandleFunc("/robots.txt", w.handleRobots)
	mux.HandleFunc("/", w.handlePage)
	return mux
}

func main() {
	// Size the Go runtime to the container, not the node, so the heap does not grow
	// needlessly in a 100m CPU / 64Mi pod.
	debug.SetGCPercent(50)
	debug.SetMemoryLimit(56 << 20)

	cfg := loadConfig()
	w := newWaker(cfg)

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	if cfg.mode != modeDisabled {
		go w.poll(ctx)
	}

	addr := fmt.Sprintf(":%d", cfg.port)
	log.Printf("zad-waker listening on %s (project=%s deployment=%s mode=%s)", addr, cfg.project, cfg.deployment, cfg.mode)
	server := &http.Server{Addr: addr, Handler: w.routes(), ReadHeaderTimeout: 5 * time.Second}
	if err := server.ListenAndServe(); err != nil {
		log.Fatalf("server error: %v", err)
	}
}
