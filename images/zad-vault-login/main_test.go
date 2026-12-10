package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// openBaoStub stands in for OpenBao: it answers one login and records the token it got.
func openBaoStub(t *testing.T, status int) (*httptest.Server, *string) {
	t.Helper()
	received := ""
	stub := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body := map[string]string{}
		_ = json.NewDecoder(r.Body).Decode(&body)
		received = body["jwt"]
		if status != http.StatusOK {
			w.WriteHeader(status)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"auth":{"client_token":"hvs.verzonnen","policies":["default","zad-project-p1-ops"],
			"renewable":true,"entity_id":"ent-1","lease_duration":36000}}`))
	}))
	t.Cleanup(stub.Close)
	return stub, &received
}

func newServer(t *testing.T, address string) *server {
	t.Helper()
	t.Setenv("OPENBAO_ADDR", address)
	t.Setenv("ZAD_URL", "https://zad.example")
	cfg, err := loadConfig()
	if err != nil {
		t.Fatalf("configuratie: %v", err)
	}
	return &server{cfg: cfg, page: mustPage(), fail: mustFail()}
}

func get(srv *server, target string, headers map[string]string) *httptest.ResponseRecorder {
	request := httptest.NewRequest(http.MethodGet, target, nil)
	for name, value := range headers {
		request.Header.Set(name, value)
	}
	recorder := httptest.NewRecorder()
	srv.ServeHTTP(recorder, request)
	return recorder
}

const authorized = "Bearer eyJhbGciOiJSUzI1NiJ9.id-token.sig"

// storedTokenOf pulls the entry the page plants back out of it: the page writes a JSON
// string into localStorage, so the test reads it the way the UI of OpenBao does.
func storedTokenOf(t *testing.T, body string) storedToken {
	t.Helper()
	_, after, found := strings.Cut(body, "localStorage.setItem(")
	if !found {
		t.Fatalf("de pagina plant geen token\n%s", body)
	}
	arguments, _, _ := strings.Cut(after, ");")
	_, value, _ := strings.Cut(arguments, ", ")
	outer := ""
	if err := json.Unmarshal([]byte(value), &outer); err != nil {
		t.Fatalf("de waarde is geen json-string: %v (%s)", err, value)
	}
	parsed := storedToken{}
	if err := json.Unmarshal([]byte(outer), &parsed); err != nil {
		t.Fatalf("de waarde bevat geen token: %v (%s)", err, outer)
	}
	return parsed
}

func storageKeyOf(t *testing.T, body string) string {
	t.Helper()
	_, after, _ := strings.Cut(body, "localStorage.setItem(")
	key, _, _ := strings.Cut(after, ", ")
	unquoted := ""
	if err := json.Unmarshal([]byte(key), &unquoted); err != nil {
		t.Fatalf("de sleutel is geen json-string: %v (%s)", err, key)
	}
	return unquoted
}

func TestTheStorageOfAnEarlierLoginIsClearedBeforeTheTokenIsPlanted(t *testing.T) {
	stub, _ := openBaoStub(t, http.StatusOK)
	srv := newServer(t, stub.URL)

	body := get(srv, "/zad/vault/p1", map[string]string{"Authorization": authorized}).Body.String()

	plant := strings.Index(body, "localStorage.setItem(")
	for _, clear := range []string{"localStorage.clear();", "sessionStorage.clear();"} {
		at := strings.Index(body, clear)
		if at < 0 || at > plant {
			t.Errorf("%s staat niet voor het planten van het token", clear)
		}
	}
}

func TestLoginPlantsTheTokenAndGoesToTheProjectNamespace(t *testing.T) {
	stub, received := openBaoStub(t, http.StatusOK)
	srv := newServer(t, stub.URL)

	recorder := get(srv, "/zad/vault/p1", map[string]string{"Authorization": authorized})

	if recorder.Code != http.StatusOK {
		t.Fatalf("status %d, body %s", recorder.Code, recorder.Body.String())
	}
	if *received != "eyJhbGciOiJSUzI1NiJ9.id-token.sig" {
		t.Errorf("OpenBao kreeg niet het id-token van de wall: %q", *received)
	}
	body := recorder.Body.String()
	if key := storageKeyOf(t, body); key != "vault-oidc\u2603"+"1" {
		t.Errorf("de sleutel in localStorage is %q", key)
	}
	stored := storedTokenOf(t, body)
	if stored.UserRootNamespace != "zad/p1" {
		t.Errorf("userRootNamespace is %q", stored.UserRootNamespace)
	}
	if stored.Token != "hvs.verzonnen" {
		t.Errorf("het geplante token is %q", stored.Token)
	}
	if stored.TTL != 36000 || stored.TokenExpirationEpoch == 0 {
		t.Errorf("ttl %d en tokenExpirationEpoch %d", stored.TTL, stored.TokenExpirationEpoch)
	}
	if stored.Backend["type"] != "oidc" {
		t.Errorf("backend is %v", stored.Backend)
	}
	if !strings.Contains(body, `location.replace("/ui/vault/secrets/kv/list?namespace=zad%2Fp1")`) {
		t.Errorf("de pagina stuurt niet door naar de namespace van het project\n%s", body)
	}
	if recorder.Header().Get("Location") != "" {
		t.Error("de inlogstap stuurt door met een Location-header; het token hoort in de body")
	}
}

func TestLoginRefusesWithoutTheHeaderOfTheWall(t *testing.T) {
	stub, _ := openBaoStub(t, http.StatusOK)
	srv := newServer(t, stub.URL)

	recorder := get(srv, "/zad/vault/p1", nil)

	if recorder.Code != http.StatusUnauthorized {
		t.Fatalf("status %d, verwacht 401", recorder.Code)
	}
	if strings.Contains(recorder.Body.String(), "hvs.") {
		t.Error("een bezoeker zonder aanmelding kreeg wel een token")
	}
}

func TestLoginRefusesAProjectThatIsNotAProjectName(t *testing.T) {
	stub, _ := openBaoStub(t, http.StatusOK)
	srv := newServer(t, stub.URL)

	for _, target := range []string{
		"/zad/vault/",
		"/zad/vault/Hoofdletters",
		"/zad/vault/p1/er-achter",
		"/zad/vault/" + strings.Repeat("p", 21),
		"/zad/vault/https:%2F%2Fevil.example",
	} {
		if code := get(srv, target, map[string]string{"Authorization": authorized}).Code; code != http.StatusBadRequest {
			t.Errorf("%s gaf %d, verwacht 400", target, code)
		}
	}
}

func TestReauthTakesTheProjectOutOfTheNamespaceAndNothingElse(t *testing.T) {
	stub, _ := openBaoStub(t, http.StatusOK)
	srv := newServer(t, stub.URL)

	recorder := get(srv, "/ui/vault/auth?namespace=zad/p1&with=oidc", map[string]string{"Authorization": authorized})
	if recorder.Code != http.StatusOK {
		t.Fatalf("status %d, body %s", recorder.Code, recorder.Body.String())
	}
	if stored := storedTokenOf(t, recorder.Body.String()); stored.UserRootNamespace != "zad/p1" {
		t.Errorf("userRootNamespace is %q", stored.UserRootNamespace)
	}

	for _, target := range []string{
		"/ui/vault/auth?namespace=https://evil.example",
		"/ui/vault/auth?namespace=root",
		"/ui/vault/auth?namespace=zad/p1/sub",
		"/ui/vault/auth?redirect=https://evil.example",
		"/ui/vault/auth",
	} {
		if code := get(srv, target, map[string]string{"Authorization": authorized}).Code; code != http.StatusBadRequest {
			t.Errorf("%s gaf %d, verwacht 400", target, code)
		}
	}
}

func TestLoginRefusesWhenOpenBaoRefuses(t *testing.T) {
	stub, _ := openBaoStub(t, http.StatusBadRequest)
	srv := newServer(t, stub.URL)

	recorder := get(srv, "/zad/vault/p1", map[string]string{"Authorization": authorized})

	if recorder.Code != http.StatusForbidden {
		t.Fatalf("status %d, verwacht 403", recorder.Code)
	}
}

func TestEveryAnswerCarriesTheSecurityHeaders(t *testing.T) {
	stub, _ := openBaoStub(t, http.StatusOK)
	srv := newServer(t, stub.URL)

	for _, target := range []string{"/zad/vault/p1", "/zad/vault/"} {
		header := get(srv, target, map[string]string{"Authorization": authorized}).Header()
		if header.Get("Cache-Control") != "no-store" {
			t.Errorf("%s: Cache-Control is %q", target, header.Get("Cache-Control"))
		}
		if header.Get("X-Content-Type-Options") != "nosniff" {
			t.Errorf("%s: nosniff ontbreekt", target)
		}
		if header.Get("Referrer-Policy") != "no-referrer" {
			t.Errorf("%s: Referrer-Policy is %q", target, header.Get("Referrer-Policy"))
		}
		if !strings.HasPrefix(header.Get("Content-Security-Policy"), "default-src 'none'") {
			t.Errorf("%s: CSP is %q", target, header.Get("Content-Security-Policy"))
		}
		if !strings.HasSuffix(header.Get("Content-Security-Policy"), "; frame-ancestors 'none'") {
			t.Errorf("%s: frame-ancestors ontbreekt in %q", target, header.Get("Content-Security-Policy"))
		}
		if header.Get("X-Frame-Options") != "DENY" {
			t.Errorf("%s: X-Frame-Options is %q", target, header.Get("X-Frame-Options"))
		}
	}
}

func TestTheLoginPathWithoutItsSlashGetsTheExplanation(t *testing.T) {
	stub, _ := openBaoStub(t, http.StatusOK)
	srv := newServer(t, stub.URL)
	request := httptest.NewRequest(http.MethodGet, "/zad/vault", nil)
	request.Header.Set("Authorization", authorized)
	recorder := httptest.NewRecorder()

	srv.routes().ServeHTTP(recorder, request)

	if recorder.Code != http.StatusBadRequest {
		t.Fatalf("status is %d, verwacht de uitlegpagina met 400", recorder.Code)
	}
	if !strings.Contains(recorder.Body.String(), "We weten niet welke vault je wilt openen") {
		t.Error("de uitlegpagina ontbreekt")
	}
}

func TestTheScriptRunsOnlyUnderTheNonceOfItsOwnAnswer(t *testing.T) {
	stub, _ := openBaoStub(t, http.StatusOK)
	srv := newServer(t, stub.URL)

	first := get(srv, "/zad/vault/p1", map[string]string{"Authorization": authorized})
	second := get(srv, "/zad/vault/p1", map[string]string{"Authorization": authorized})

	nonce := nonceOf(t, first.Header().Get("Content-Security-Policy"))
	if !strings.Contains(first.Body.String(), `nonce="`+nonce+`"`) {
		t.Error("het script draagt de nonce van de CSP niet")
	}
	if nonce == nonceOf(t, second.Header().Get("Content-Security-Policy")) {
		t.Error("twee antwoorden kregen dezelfde nonce")
	}
}

func nonceOf(t *testing.T, csp string) string {
	t.Helper()
	_, after, found := strings.Cut(csp, "'nonce-")
	if !found {
		t.Fatalf("geen nonce in %q", csp)
	}
	nonce, _, _ := strings.Cut(after, "'")
	return nonce
}

func TestOnlyAGetOpensTheVault(t *testing.T) {
	stub, _ := openBaoStub(t, http.StatusOK)
	srv := newServer(t, stub.URL)

	request := httptest.NewRequest(http.MethodPost, "/zad/vault/p1", nil)
	request.Header.Set("Authorization", authorized)
	recorder := httptest.NewRecorder()
	srv.ServeHTTP(recorder, request)

	if recorder.Code != http.StatusMethodNotAllowed {
		t.Fatalf("status %d, verwacht 405", recorder.Code)
	}
}

func TestConfigurationNeedsTheAddressOfOpenBao(t *testing.T) {
	t.Setenv("OPENBAO_ADDR", "")
	if _, err := loadConfig(); err == nil {
		t.Fatal("een lege OPENBAO_ADDR werd geaccepteerd")
	}
}

func TestConfigurationFallsBackWhenAnOptionalVariableIsAbsent(t *testing.T) {
	t.Setenv("OPENBAO_ADDR", "https://openbao.example:8200")
	cfg, err := loadConfig()
	if err != nil {
		t.Fatalf("configuratie: %v", err)
	}
	if cfg.authMount != "oidc" || cfg.role != "zad-wall" || cfg.kvMount != "kv" || cfg.parent != "zad" || cfg.port != 8080 {
		t.Errorf("de standaardwaarden zijn niet aangehouden: %+v", cfg)
	}
}

func TestConfigurationTakesEveryOverrideFromTheEnvironment(t *testing.T) {
	t.Setenv("OPENBAO_ADDR", "https://openbao.example:8200")
	t.Setenv("OPENBAO_AUTH_MOUNT", "jwt-other")
	t.Setenv("OPENBAO_ROLE", "other-role")
	t.Setenv("OPENBAO_KV_MOUNT", "secrets")
	t.Setenv("OPENBAO_NAMESPACE_PARENT", "other-parent")
	t.Setenv("PORT", "9090")

	cfg, err := loadConfig()
	if err != nil {
		t.Fatalf("configuratie: %v", err)
	}
	if cfg.authMount != "jwt-other" || cfg.role != "other-role" || cfg.kvMount != "secrets" ||
		cfg.parent != "other-parent" || cfg.port != 9090 {
		t.Errorf("de omgevingsvariabelen zijn niet overgenomen: %+v", cfg)
	}
}

func TestConfigurationIgnoresAnInvalidPort(t *testing.T) {
	t.Setenv("OPENBAO_ADDR", "https://openbao.example:8200")
	t.Setenv("PORT", "niet-een-getal")

	cfg, err := loadConfig()
	if err != nil {
		t.Fatalf("configuratie: %v", err)
	}
	if cfg.port != 8080 {
		t.Errorf("een ongeldige PORT werd toch aangenomen: %d", cfg.port)
	}
}
