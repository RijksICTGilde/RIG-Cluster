// Tests for the NLDD assets the two pages load (RC-549). They are embedded, so the image
// renders its pages without a CDN and without OPI; the tests that read a real file skip
// in a checkout where the Node stage of the Dockerfile has not run.
package main

import (
	"io/fs"
	"net/http"
	"net/http/httptest"
	"regexp"
	"strings"
	"testing"
)

// requireAssets skips when only the committed placeholder is embedded.
func requireAssets(t *testing.T) {
	t.Helper()
	if _, err := fs.Stat(assets, "nldd.min.js"); err != nil {
		t.Skip("no NLDD assets embedded; run the Node stage of the Dockerfile")
	}
}

func get(t *testing.T, w *waker, path string) *httptest.ResponseRecorder {
	t.Helper()
	rec := httptest.NewRecorder()
	w.routes().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
	return rec
}

// TestAssetsAreServedInEveryMode: the switched-off page carries the same stylesheet and
// script as the wake page, so the route has to exist in disabled mode too.
func TestAssetsAreServedInEveryMode(t *testing.T) {
	requireAssets(t)
	for _, mode := range []string{"auto", "confirm", "manual", modeDisabled} {
		t.Run(mode, func(t *testing.T) {
			w := newWaker(config{title: "web", mode: mode})
			for path, wantType := range map[string]string{
				"nldd.min.js":                      "text/javascript",
				"css/global.css":                   "text/css",
				"fonts/RijksSansWeb-Regular.woff2": "font/woff2",
				"favicon.svg":                      "image/svg+xml",
			} {
				rec := get(t, w, assetURL()+"/"+path)
				if rec.Code != http.StatusOK {
					t.Fatalf("%s should be served, got %d", path, rec.Code)
				}
				if got := rec.Header().Get("Content-Type"); !strings.HasPrefix(got, wantType) {
					t.Fatalf("%s should be %s, got %q", path, wantType, got)
				}
				if got := rec.Header().Get("Cache-Control"); got != "public, max-age=31536000, immutable" {
					t.Fatalf("%s should be cacheable forever, got %q", path, got)
				}
				if got := rec.Header().Get("X-Content-Type-Options"); got != "nosniff" {
					t.Fatalf("%s should be nosniff, got %q", path, got)
				}
			}
		})
	}
}

// TestAnAssetIsNotAVisitAndWakesNothing: a browser fetches these while the page is
// already in front of it. Counting them as a visitor would hold the fast cadence, and
// waking on them would wake in confirm mode without anyone pressing the button.
func TestAnAssetIsNotAVisitAndWakesNothing(t *testing.T) {
	requireAssets(t)
	srv := newStatusServer()
	t.Cleanup(srv.Close)
	w := newWaker(config{apiURL: srv.URL, project: "demo", deployment: "web", mode: "auto"})

	if rec := get(t, w, assetURL()+"/css/global.css"); rec.Code != http.StatusOK {
		t.Fatalf("the stylesheet should be served, got %d", rec.Code)
	}

	if w.waiting() {
		t.Fatal("an asset request is not someone waiting for the status answer")
	}
	if got := srv.wakes.Load(); got != 0 {
		t.Fatalf("an asset request must not wake the deployment, got %d calls", got)
	}
}

// TestAStaleAssetVersionIs404: the version segment is what makes the immutable cache
// header safe. A URL from another build must not get a file from this one.
func TestAStaleAssetVersionIs404(t *testing.T) {
	requireAssets(t)
	w := newWaker(config{mode: "auto"})

	for _, path := range []string{
		assetPrefix + "deadbeef0000/css/global.css",
		assetPrefix + "css/global.css",
		assetPrefix,
		assetURL() + "/css",
	} {
		if rec := get(t, w, path); rec.Code != http.StatusNotFound {
			t.Fatalf("%s should be 404, got %d", path, rec.Code)
		}
	}
}

// TestTheVersionTracksTheContent: the path segment is a content hash, so a new NLDD
// release serves its files under a new URL without a version written down anywhere.
func TestTheVersionTracksTheContent(t *testing.T) {
	if assetVersion == "" {
		t.Fatal("the asset version must never be empty, or the route has no segment")
	}
	if got := fingerprint(assets); got != assetVersion {
		t.Fatalf("the fingerprint should be stable, got %q and %q", got, assetVersion)
	}
}

// TestThePagesLoadNlddFromTheirOwnHost pins what makes the image self-contained: both
// pages reference the embedded bundle, by an absolute path because the waker answers
// every path of the host and the page can be served from any depth.
func TestThePagesLoadNlddFromTheirOwnHost(t *testing.T) {
	srv := newStatusServer()
	t.Cleanup(srv.Close)
	for _, mode := range []string{"auto", "confirm", "manual", modeDisabled} {
		t.Run(mode, func(t *testing.T) {
			w := newWaker(config{apiURL: srv.URL, project: "demo", deployment: "web", title: "web", mode: mode})
			body := get(t, w, "/").Body.String()

			for _, want := range []string{
				`<html lang="nl">`,
				`href="` + assetURL() + `/css/global.css"`,
				`src="` + assetURL() + `/nldd.min.js"`,
				`<nldd-shell`,
			} {
				if !strings.Contains(body, want) {
					t.Fatalf("the %s page should contain %q, got %q", mode, want, body)
				}
			}
			if strings.Contains(body, "nldd-top-navigation-bar") {
				t.Fatalf("the %s page stands in for someone else's app and carries no ZAD navigation", mode)
			}
		})
	}
}

// TestThePageOpensOnTheStateOfItsMode: the server renders the right panel open, which is
// what makes the page readable without JavaScript. In auto mode the GET has just asked
// for the wake, so that panel is the starting one.
func TestThePageOpensOnTheStateOfItsMode(t *testing.T) {
	srv := newStatusServer()
	t.Cleanup(srv.Close)
	for mode, want := range map[string]string{"auto": "loading", "confirm": "confirm", "manual": "manual"} {
		t.Run(mode, func(t *testing.T) {
			w := newWaker(config{apiURL: srv.URL, project: "demo", deployment: "web", title: "web", mode: mode})
			body := get(t, w, "/").Body.String()

			if !strings.Contains(body, `<nldd-container id="toestand" role="status"`) {
				t.Fatalf("the state swap must happen in a live region, got %q", body)
			}
			if open := openPanel(t, body); open != want {
				t.Fatalf("the %s page should open on the %s panel, got %s", mode, want, open)
			}
		})
	}
}

var panelTag = regexp.MustCompile(`(?s)<nldd-container id="([a-z]+)" data-titel=.*?>`)

// openPanel is the one panel of the page that does not carry hidden.
func openPanel(t *testing.T, body string) string {
	t.Helper()
	var open []string
	for _, match := range panelTag.FindAllStringSubmatch(body, -1) {
		if !strings.Contains(match[0], "hidden") {
			open = append(open, match[1])
		}
	}
	if len(open) != 1 {
		t.Fatalf("exactly one panel should be open, got %v", open)
	}
	return open[0]
}

// TestTheErrorPanelOpensAfterAFailedWake: a visitor who arrives while OPI is unreachable
// sees the failure rather than a spinner that will never finish.
func TestTheErrorPanelOpensAfterAFailedWake(t *testing.T) {
	w := newWaker(config{title: "web", mode: "confirm"})
	w.state.Store("error")

	body := get(t, w, "/").Body.String()

	if !strings.Contains(body, "<title>Opstarten mislukt</title>") {
		t.Fatalf("the tab should name the failure, got %q", body)
	}
	if open := openPanel(t, body); open != "error" {
		t.Fatalf("the error panel should be the open one, got %s", open)
	}
}

// TestTheTitleNamesTheState: the tab is what someone with several tabs open reads.
func TestTheTitleNamesTheState(t *testing.T) {
	srv := newStatusServer()
	t.Cleanup(srv.Close)
	for mode, want := range map[string]string{
		"auto":       "<title>web wordt gestart</title>",
		"confirm":    "<title>web staat in slaapstand</title>",
		modeDisabled: "<title>web is uitgeschakeld</title>",
	} {
		t.Run(mode, func(t *testing.T) {
			w := newWaker(config{apiURL: srv.URL, project: "demo", deployment: "web", title: "web", mode: mode})
			if body := get(t, w, "/").Body.String(); !strings.Contains(body, want) {
				t.Fatalf("the %s page should carry %q, got %q", mode, want, body)
			}
		})
	}
}

// TestAutoModeRefreshesItselfWithoutJavaScript: the GET is what wakes in this mode, so a
// visitor without JavaScript needs the page to come back by itself.
func TestAutoModeRefreshesItselfWithoutJavaScript(t *testing.T) {
	srv := newStatusServer()
	t.Cleanup(srv.Close)
	w := newWaker(config{apiURL: srv.URL, project: "demo", deployment: "web", title: "web", mode: "auto"})

	if body := get(t, w, "/").Body.String(); !strings.Contains(body, `<noscript><meta http-equiv="refresh" content="10"></noscript>`) {
		t.Fatalf("auto mode should refresh itself without JavaScript, got %q", body)
	}
}
