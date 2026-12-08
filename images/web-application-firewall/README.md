# web-application-firewall: ons OWASP CRS-image, zonder verzoekwaarden in de log

`ghcr.io/minbzk/base-images/web-application-firewall:<WAF_VERSION>-zad<ZAD_REVISION>` is `owasp/modsecurity-crs` (variant nginx-alpine): nginx, ModSecurity v3 en de OWASP Core Rule Set. De sidecar van de service `web-application-firewall` draait dit image en stelt alles in met env vars. Bron: `github.com/coreruleset/modsecurity-crs-docker`.

Het image staat in ons eigen register, zodat het door de Trivy-scan gaat en een build niet van Docker Hub afhangt. Op ODCN herschrijft de admission `ghcr.io` naar `rcr.rijksapps.nl/ghcr-rig`.

## Wat er anders is dan upstream

Geen enkele waarde uit een verzoek komt in een log: geen wachtwoord, token, koekje of querystring. Wel de namen: het regelnummer, de melding, de naam van het veld en het pad. Zo blijft een false positive thuis te brengen en werkt `disabled-rules`. Upstream schrijft die waarden op drie plekken, en elke plek heeft een eigen ingreep:

| Waar upstream een waarde schrijft | Wat wij doen |
|---|---|
| libmodsecurity: `(Value: …)` in de melding van elke treffer, en de URI met querystring in de auditlog | `patches/0001-no-request-values-in-logs.patch`, op libmodsecurity 3.0.17 uit de gesigneerde release-tarball. Alleen die library wordt gebouwd; nginx, de connector en de CRS blijven die van upstream |
| CRS-regels: `logdata` (`Matched Data: … found within ARGS:password: <waarde>`) en twee `msg`-teksten | herschreven naar `%{MATCHED_VAR_NAME}`. Een guard in de build faalt op elke macro in een `logdata` of `msg` die een waarde kan bevatten |
| nginx: de request line in de accesslog, en in elke regel van de error log vanaf niveau `error` | een accesslog-formaat met `$request_method $uri $server_protocol` en zonder referer, en `LOGLEVEL=crit` |

De prijs van `LOGLEVEL=crit`: fouten naar de upstream (een app die niet antwoordt, een timeout) staan niet meer in de error log. Ze staan wel als 502 of 504 in de accesslog. nginx heeft geen instelling om de request line uit de error log te laten.

Wat er wel blijft staan: het pad van het verzoek. Een token in het pad (`/reset/<token>`) staat dus in de accesslog, net als in de log van de router.

`task test-web-application-firewall` bouwt het image en toetst het in `detect` en `block`. Een marker gaat in een formulierveld, een JSON-veld, een multipart-veld, een cookie, `Authorization`, een eigen header, de referer en de querystring, plus kapotte JSON en XML. De task faalt als de marker in een logregel staat, en ook als er geen treffer met regelnummer en veldnaam meer in de log komt. `task publish-web-application-firewall` draait die toets eerst.

## Een nieuwe versie

1. Kies een tag met datum, nooit `nginx-alpine` of `4-nginx-alpine`: die schuiven mee. Haal de digest van de manifest list op:

   ```bash
   TAG=4.31.0-nginx-alpine-202611300311
   docker buildx imagetools inspect "owasp/modsecurity-crs:${TAG}" | sed -n 's/^Digest: *//p'
   ```

2. Zet `WAF_VERSION` en `WAF_DIGEST` in `Dockerfile` op die waarden, en `ZAD_REVISION` terug op `1`. Een wijziging aan de patch of de guards op dezelfde upstream hoogt alleen `ZAD_REVISION` op.
3. Kijk welke libmodsecurity upstream meelevert (`ls /usr/local/modsecurity/lib/` in het image). Is dat een andere versie, zet dan `LIBMODSECURITY_VERSION` en `LIBMODSECURITY_SHA256` op die versie, toets de handtekening van de tarball (`.asc` bij de release, sleutel `0B2BA1924065B44691202A2AD286E022149F0F6E`, OWASP ModSecurity), en kijk of de patch nog past. De build faalt als nginx een andere library laadt dan de onze, dus een vergeten stap valt op.
4. `task publish-web-application-firewall`. Dat draait de rooktest, bouwt voor amd64 en arm64 en pusht naar GHCR, met `--provenance=false --sbom=false`. Upstream heeft wel een attestation-manifest (`unknown/unknown`), en die vorm geeft 500 via het proxypad `ghcr-rig` (Quay PROJQUAY-10068); onze build laat hem weg.
5. Zet het package in GHCR op **public** als het nieuw is, anders kan een cluster hem niet anoniem ophalen.
6. Toets wat je gepusht hebt. De manifest list noemt linux/amd64 en linux/arm64 en verder niets. Toets de anonieme toegang apart, want ingelogd zegt niets:

   ```bash
   TAG=4.31.0-nginx-alpine-202611300311-zad1
   docker buildx imagetools inspect ghcr.io/minbzk/base-images/web-application-firewall:${TAG}

   TOKEN=$(curl -s "https://ghcr.io/token?scope=repository:minbzk/base-images/web-application-firewall:pull&service=ghcr.io" | jq -r .token)
   curl -sI -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer ${TOKEN}" \
     -H "Accept: application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json" \
     "https://ghcr.io/v2/minbzk/base-images/web-application-firewall/manifests/${TAG}"
   ```

   Die laatste moet 200 geven. Een private package geeft 401.
7. Zet daarna pas de tag en digest van het gepubliceerde image in het sidecar-template en het init-template.

Let bij een nieuwe CRS-versie op de standaardwaarden die de sidecar overschrijft (toegestane methoden, de limieten van de body, timeouts): die staan bij de sidecar van de service. Een nieuwe CRS-versie kan regels toevoegen die in `detect` eerst te zien moeten zijn.
