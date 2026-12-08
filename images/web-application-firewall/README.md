# web-application-firewall: onze spiegel van het OWASP CRS-image

`ghcr.io/minbzk/base-images/web-application-firewall:<WAF_VERSION>` is `owasp/modsecurity-crs` (variant nginx-alpine) zonder wijzigingen: nginx, ModSecurity v3 en de OWASP Core Rule Set. De sidecar van de service `web-application-firewall` draait dit image en stelt alles in met env vars. Bron: `github.com/coreruleset/modsecurity-crs-docker`.

Het image staat in ons eigen register, zodat het door de Trivy-scan gaat en een build niet van Docker Hub afhangt. Op ODCN herschrijft de admission `ghcr.io` naar `rcr.rijksapps.nl/ghcr-rig`.

## De spiegel vullen bij een nieuwe versie

1. Kies een tag met datum, nooit `nginx-alpine` of `4-nginx-alpine`: die schuiven mee. Haal de digest van de manifest list op:

   ```bash
   TAG=4.31.0-nginx-alpine-202611300311
   docker buildx imagetools inspect "owasp/modsecurity-crs:${TAG}" | sed -n 's/^Digest: *//p'
   ```

2. Zet `WAF_VERSION` en `WAF_DIGEST` in `Dockerfile` op die waarden.
3. `task publish-web-application-firewall`. Dat bouwt voor amd64 en arm64 en pusht naar GHCR, met `--provenance=false --sbom=false`. Upstream heeft wel een attestation-manifest (`unknown/unknown`), en die vorm geeft 500 via het proxypad `ghcr-rig` (Quay PROJQUAY-10068); onze build laat hem weg. De tag volgt uit `ARG WAF_VERSION`.
4. Zet het package in GHCR op **public** als het nieuw is, anders kan een cluster hem niet anoniem ophalen.
5. Toets wat je gepusht hebt. De manifest list noemt linux/amd64 en linux/arm64 en verder niets. Toets de anonieme toegang apart, want ingelogd zegt niets:

   ```bash
   docker buildx imagetools inspect ghcr.io/minbzk/base-images/web-application-firewall:${TAG}

   TOKEN=$(curl -s "https://ghcr.io/token?scope=repository:minbzk/base-images/web-application-firewall:pull&service=ghcr.io" | jq -r .token)
   curl -sI -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer ${TOKEN}" \
     -H "Accept: application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json" \
     "https://ghcr.io/v2/minbzk/base-images/web-application-firewall/manifests/${TAG}"
   ```

   Die laatste moet 200 geven. Een private package geeft 401.
6. Zet daarna pas de tag en digest van het gepubliceerde image in het sidecar-template.

Let bij een nieuwe CRS-versie op de standaardwaarden die de sidecar overschrijft (toegestane methoden, de limieten van de body, timeouts): die staan bij de sidecar van de service. Een nieuwe CRS-versie kan regels toevoegen die in `detect` eerst te zien moeten zijn.
