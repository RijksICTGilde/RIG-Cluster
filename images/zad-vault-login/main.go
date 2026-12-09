// Command zad-vault-login is the login step in front of the vault UI of a ZAD project.
//
// It sits behind the authorization wall of the vault on the same host. The wall has already
// authenticated the visitor against Keycloak and passes the id token it got in the
// Authorization header; this step exchanges that token with OpenBao for a vault token,
// server side, and answers one page that puts that token where the UI of OpenBao keeps it
// and then goes to the namespace of the project. So a member never sees a login screen of
// OpenBao, never picks an auth method and never types a namespace.
//
// It validates nothing about the token itself: OpenBao does that, against the issuer and
// the audience of the wall's own client. What it does guard is the destination, which is
// always built from a fixed shape plus a project name that matched the pattern, never taken
// from the request.
package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"html/template"
	"log"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// loginPath is where a member arrives from the button on their project page in ZAD, with
// the project as the segment after it. The ingress of the vault routes this prefix here.
const loginPath = "/zad/vault/"

// reauthPath is where the UI of OpenBao sends a member whose token expired, when they press
// "Reauthenticate". Routing it here is what makes that one click enough: the UI handles the
// expiry itself in the browser and asks the server nothing until then (measured on OpenBao
// 2.7.2, RC-562 B3).
const reauthPath = "/ui/vault/auth"

// tokenSeparator is the snowman the UI of OpenBao puts between the backend and the cluster
// id in the name of its localStorage entry, and clusterID is the id it hardcodes
// (ui/app/services/auth.js, ui/app/routes/vault.js). The shape of that entry is internal to
// the UI, so it is measured again on every version of OpenBao; see docs/operations/openbao.md.
const tokenSeparator = "☃"
const clusterID = "1"

// displayName is what the UI shows as the name of the session. The login response of OpenBao
// carries no display name, and the one thing a member would recognise here is the platform.
const displayName = "ZAD"

// projectPattern is what a ZAD project is called: opi/utils/patterns.py PROJECT_NAME, with
// the length limit of validate_project_name. The namespace and the destination are built
// from a name that matched this, so neither can be steered from a request.
var projectPattern = regexp.MustCompile(`^[a-z][a-z0-9-]{0,19}$`)

const upstreamTimeout = 10 * time.Second

// config is the runtime configuration, all from the Deployment's environment.
type config struct {
	address   string // the in-cluster API address of OpenBao
	authMount string // the auth mount the id token is exchanged on
	role      string // the role on that mount
	kvMount   string // the kv engine inside a project's namespace
	parent    string // the namespace every project's namespace sits under
	zadURL    string // the portal, for a visitor who arrived without a project
	port      int
}

func loadConfig() (config, error) {
	cfg := config{
		address:   os.Getenv("OPENBAO_ADDR"),
		authMount: envOr("OPENBAO_AUTH_MOUNT", "oidc"),
		role:      envOr("OPENBAO_ROLE", "zad-wall"),
		kvMount:   envOr("OPENBAO_KV_MOUNT", "kv"),
		parent:    envOr("OPENBAO_NAMESPACE_PARENT", "zad"),
		zadURL:    os.Getenv("ZAD_URL"),
		port:      8080,
	}
	if cfg.address == "" {
		return cfg, fmt.Errorf("OPENBAO_ADDR is niet gezet")
	}
	if v, err := strconv.Atoi(os.Getenv("PORT")); err == nil && v > 0 {
		cfg.port = v
	}
	return cfg, nil
}

func envOr(name, fallback string) string {
	if value := os.Getenv(name); value != "" {
		return value
	}
	return fallback
}

// authResponse is the part of OpenBao's login answer the UI needs.
type authResponse struct {
	Auth struct {
		ClientToken   string   `json:"client_token"`
		Policies      []string `json:"policies"`
		Renewable     bool     `json:"renewable"`
		EntityID      string   `json:"entity_id"`
		LeaseDuration int      `json:"lease_duration"`
	} `json:"auth"`
}

// storedToken is the shape the auth service of the UI writes per login
// (ui/app/services/auth.js persistAuthData).
type storedToken struct {
	UserRootNamespace    string         `json:"userRootNamespace"`
	DisplayName          string         `json:"displayName"`
	Backend              map[string]any `json:"backend"`
	Token                string         `json:"token"`
	Policies             []string       `json:"policies"`
	Renewable            bool           `json:"renewable"`
	EntityID             string         `json:"entity_id"`
	TTL                  int            `json:"ttl"`
	TokenExpirationEpoch int64          `json:"tokenExpirationEpoch"`
}

type server struct {
	cfg  config
	page *template.Template
	fail *template.Template
}

// pageHTML plants the token and goes on. It clears the storage of the UI first: a token left
// by an earlier login would otherwise win over the new one. Everything it inserts is
// JSON-encoded by the template, and the only script that may run is this one: the CSP names
// its nonce.
const pageHTML = `<!doctype html>
<html lang="nl">
<head><meta charset="utf-8"><title>Vault openen</title></head>
<body><p>Een moment, we openen de vault van je project.</p>
<script nonce="{{ .Nonce }}">
localStorage.clear();
sessionStorage.clear();
localStorage.setItem({{ .Key }}, {{ .Data }});
location.replace({{ .Target }});
</script>
</body>
</html>
`

// failHTML is what a visitor sees when there is nothing to open: no project in the address,
// or OpenBao refusing the exchange.
const failHTML = `<!doctype html>
<html lang="nl">
<head><meta charset="utf-8"><title>Vault niet geopend</title></head>
<body>
<h1>{{ .Title }}</h1>
<p>{{ .Message }}</p>
{{ if .ZadURL }}<p><a href="{{ .ZadURL }}">Ga naar ZAD</a> en open de vault via de knop op de pagina van je project.</p>{{ end }}
</body>
</html>
`

func main() {
	cfg, err := loadConfig()
	if err != nil {
		log.Fatalf("zad-vault-login: %v", err)
	}
	srv := &server{cfg: cfg, page: mustPage(), fail: mustFail()}
	addr := fmt.Sprintf(":%d", cfg.port)
	log.Printf("zad-vault-login luistert op %s", addr)
	server := &http.Server{Addr: addr, Handler: srv.routes(), ReadHeaderTimeout: 10 * time.Second}
	log.Fatal(server.ListenAndServe())
}

// routes also takes the login path without its trailing slash, so a member who drops it
// gets the explanation instead of a redirect or a 404.
func (s *server) routes() *http.ServeMux {
	mux := http.NewServeMux()
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
	mux.Handle(loginPath, s)
	mux.Handle(strings.TrimSuffix(loginPath, "/"), s)
	mux.Handle(reauthPath, s)
	return mux
}

func (s *server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	// Only method and path, never the query and never a header: a log line of this service
	// must not be able to carry a token. Quoted, so a line break in the path cannot forge a
	// log line of its own.
	log.Printf("%s %q", r.Method, r.URL.Path)
	if r.Method != http.MethodGet {
		s.refuse(w, http.StatusMethodNotAllowed, "Deze pagina werkt alleen met een gewone link",
			"Open de vault via de knop op de pagina van je project in ZAD.")
		return
	}

	project := s.project(r)
	if project == "" {
		s.refuse(w, http.StatusBadRequest, "We weten niet welke vault je wilt openen",
			"In het adres staat geen project, of de naam past niet bij een project van ZAD.")
		return
	}

	idToken := bearer(r.Header.Get("Authorization"))
	if idToken == "" {
		s.refuse(w, http.StatusUnauthorized, "Je bent niet ingelogd",
			"Het inloggen is onderweg verloren gegaan. Probeer het opnieuw.")
		return
	}

	auth, err := s.exchange(r.Context(), idToken)
	if err != nil {
		log.Printf("inwisselen van het token is niet gelukt: %v", err)
		s.refuse(w, http.StatusForbidden, "De vault liet je niet binnen",
			"Je bent wel ingelogd, maar de vault wil je aanmelding niet aannemen. Probeer het opnieuw, "+
				"en vraag bij herhaling de beheerder om in de log van de vault te kijken.")
		return
	}

	s.serveLogin(w, project, auth)
}

// project is the project whose vault to open: the segment after the login path, or the one
// in the namespace the UI asks to come back to. Taken apart rather than trusted, because
// both come straight from the browser.
func (s *server) project(r *http.Request) string {
	name := ""
	if strings.HasPrefix(r.URL.Path, loginPath) {
		name = strings.TrimPrefix(r.URL.Path, loginPath)
	} else {
		namespace := strings.Trim(r.URL.Query().Get("namespace"), "/")
		if prefix := s.cfg.parent + "/"; strings.HasPrefix(namespace, prefix) {
			name = strings.TrimPrefix(namespace, prefix)
		}
	}
	if !projectPattern.MatchString(name) {
		return ""
	}
	return name
}

func bearer(header string) string {
	const prefix = "Bearer "
	if !strings.HasPrefix(header, prefix) {
		return ""
	}
	return strings.TrimSpace(strings.TrimPrefix(header, prefix))
}

// exchange hands the id token to OpenBao and returns the vault token it answers. Server
// side, so no token is ever in a URL.
func (s *server) exchange(ctx context.Context, idToken string) (*authResponse, error) {
	body, err := json.Marshal(map[string]string{"role": s.cfg.role, "jwt": idToken})
	if err != nil {
		return nil, err
	}
	target := fmt.Sprintf("%s/v1/auth/%s/login", strings.TrimRight(s.cfg.address, "/"),
		url.PathEscape(s.cfg.authMount))
	ctx, cancel := context.WithTimeout(ctx, upstreamTimeout)
	defer cancel()
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, target, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	request.Header.Set("Content-Type", "application/json")
	response, err := http.DefaultClient.Do(request)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("OpenBao antwoordde %d op de inlog", response.StatusCode)
	}
	parsed := &authResponse{}
	if err := json.NewDecoder(response.Body).Decode(parsed); err != nil {
		return nil, err
	}
	if parsed.Auth.ClientToken == "" {
		return nil, fmt.Errorf("OpenBao gaf geen token terug")
	}
	return parsed, nil
}

func (s *server) serveLogin(w http.ResponseWriter, project string, auth *authResponse) {
	namespace := s.cfg.parent + "/" + project
	stored := storedToken{
		UserRootNamespace: namespace,
		DisplayName:       displayName,
		Backend:           s.backend(),
		Token:             auth.Auth.ClientToken,
		Policies:          auth.Auth.Policies,
		Renewable:         auth.Auth.Renewable,
		EntityID:          auth.Auth.EntityID,
		TTL:               auth.Auth.LeaseDuration,
		TokenExpirationEpoch: time.Now().Add(
			time.Duration(auth.Auth.LeaseDuration) * time.Second).UnixMilli(),
	}
	if stored.Policies == nil {
		stored.Policies = []string{}
	}
	data, err := json.Marshal(stored)
	if err != nil {
		s.refuse(w, http.StatusInternalServerError, "De vault kon niet geopend worden",
			"Probeer het opnieuw.")
		return
	}

	nonce := make([]byte, 16)
	if _, err := rand.Read(nonce); err != nil {
		s.refuse(w, http.StatusInternalServerError, "De vault kon niet geopend worden",
			"Probeer het opnieuw.")
		return
	}
	// URL-safe and unpadded, so the value in the header and the value in the attribute are
	// the same bytes: html/template escapes a "+" in an attribute to an entity.
	encoded := base64.RawURLEncoding.EncodeToString(nonce)

	page := &bytes.Buffer{}
	if err := s.page.Execute(page, map[string]any{
		"Nonce":  encoded,
		"Key":    s.storageKey(),
		"Data":   string(data),
		"Target": s.target(namespace),
	}); err != nil {
		s.refuse(w, http.StatusInternalServerError, "De vault kon niet geopend worden",
			"Probeer het opnieuw.")
		return
	}
	s.secureHeaders(w, "default-src 'none'; script-src 'nonce-"+encoded+"'")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(page.Bytes())
}

// backend is the entry the UI keeps alongside the token, out of its own list of auth
// methods (ui/app/utils/supported-auth-backends.js).
func (s *server) backend() map[string]any {
	return map[string]any{
		"type":            "oidc",
		"typeDisplay":     "OIDC",
		"description":     "Authenticate using JWT or OIDC provider.",
		"tokenPath":       "client_token",
		"displayNamePath": "display_name",
		"formAttributes":  []string{"role", "jwt"},
	}
}

func (s *server) storageKey() string {
	return "vault-" + s.cfg.authMount + tokenSeparator + clusterID
}

// target is where the browser goes next: a fixed shape with the namespace of the project in
// it, so nothing a request carries can send a member somewhere else.
func (s *server) target(namespace string) string {
	query := url.Values{"namespace": []string{namespace}}
	return fmt.Sprintf("/ui/vault/secrets/%s/list?%s", url.PathEscape(s.cfg.kvMount), query.Encode())
}

func (s *server) refuse(w http.ResponseWriter, status int, title, message string) {
	page := &bytes.Buffer{}
	if err := s.fail.Execute(page, map[string]any{
		"Title": title, "Message": message, "ZadURL": s.cfg.zadURL,
	}); err != nil {
		http.Error(w, title, status)
		return
	}
	s.secureHeaders(w, "default-src 'none'")
	w.WriteHeader(status)
	_, _ = w.Write(page.Bytes())
}

// secureHeaders are on every answer: the page carries a token, so it must not be stored, not
// be sniffed into another type, not leak its URL, not load anything of its own and not be
// framed.
func (s *server) secureHeaders(w http.ResponseWriter, csp string) {
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Content-Security-Policy", csp+"; frame-ancestors 'none'")
	w.Header().Set("X-Frame-Options", "DENY")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Referrer-Policy", "no-referrer")
}

// mustPage and mustFail compile the two templates. Named so main and the tests build the
// same server.
func mustPage() *template.Template { return template.Must(template.New("page").Parse(pageHTML)) }

func mustFail() *template.Template { return template.Must(template.New("fail").Parse(failHTML)) }
