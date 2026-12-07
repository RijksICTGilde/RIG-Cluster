package main

import (
	"crypto/sha256"
	"embed"
	"encoding/hex"
	"io/fs"
	"mime"
	"net/http"
	"strings"
)

// assetFS holds the NLDD design system files the two pages load. The Node stage of the Dockerfile fills web/assets; only a placeholder is committed, so
// the "all:" prefix is what makes the pattern match in a checkout without that stage --
// without it `go build` and `go test` need Node.
//
//go:embed all:web/assets
var assetFS embed.FS

//go:embed templates/*.html
var templateFS embed.FS

// assetPrefix is the route the pages reference. It carries assetVersion, so the files can
// be cached forever: a new build serves them under a new path.
const assetPrefix = "/__zad/assets/"

var (
	assets fs.FS
	// assetVersion is a content hash and not the NLDD version, so the version itself
	// lives only in web/package.json.
	assetVersion string
)

func init() {
	sub, err := fs.Sub(assetFS, "web/assets")
	if err != nil {
		panic(err)
	}
	assets = sub
	assetVersion = fingerprint(sub)
	// Go's built-in table has no woff2 and distroless carries no /etc/mime.types, so
	// without this a font is served as application/octet-stream and the browser drops it.
	if err := mime.AddExtensionType(".woff2", "font/woff2"); err != nil {
		panic(err)
	}
}

// fingerprint hashes every embedded asset, name and content, in the fixed lexical order
// fs.WalkDir uses.
func fingerprint(fsys fs.FS) string {
	h := sha256.New()
	_ = fs.WalkDir(fsys, ".", func(p string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		content, readErr := fs.ReadFile(fsys, p)
		if readErr != nil {
			return readErr
		}
		_, _ = h.Write([]byte(p))
		_, _ = h.Write(content)
		return nil
	})
	return hex.EncodeToString(h.Sum(nil))[:12]
}

// assetURL is the absolute base the pages prefix every asset with. Absolute, because the
// waker answers every path of the host and so the page can be served from any depth.
func assetURL() string {
	return assetPrefix + assetVersion
}

// handleAsset serves one embedded NLDD file. A request whose version segment is not the
// running one gets a 404 rather than a file from another build, which is what makes the
// immutable cache header safe. It is no visit and wakes nothing: a browser fetches these
// while the page is already being shown.
func handleAsset(rw http.ResponseWriter, r *http.Request) {
	version, name, ok := strings.Cut(strings.TrimPrefix(r.URL.Path, assetPrefix), "/")
	if !ok || version != assetVersion || name == "" {
		http.NotFound(rw, r)
		return
	}
	info, err := fs.Stat(assets, name)
	if err != nil || info.IsDir() {
		http.NotFound(rw, r)
		return
	}
	rw.Header().Set("Cache-Control", "public, max-age=31536000, immutable")
	rw.Header().Set("X-Content-Type-Options", "nosniff")
	http.ServeFileFS(rw, r, assets, name)
}
