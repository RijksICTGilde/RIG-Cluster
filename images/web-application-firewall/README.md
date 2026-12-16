# web-application-firewall: ons OWASP CRS-image

`ghcr.io/minbzk/base-images/web-application-firewall:<WAF_VERSION>-zad-<CalVer>` is `owasp/modsecurity-crs` (variant nginx-alpine): nginx, ModSecurity v3 en de OWASP Core Rule Set. De sidecar van de service `web-application-firewall` draait dit image en stelt alles in met env vars. Bron: `github.com/coreruleset/modsecurity-crs-docker`.

Het image staat in ons eigen register, zodat het door de Trivy-scan gaat en een build niet van Docker Hub afhangt. Op ODCN herschrijft de admission `ghcr.io` naar `rcr.rijksapps.nl/ghcr-rig`.

## Wat er anders is dan upstream

Geen enkele waarde uit een verzoek komt in een log: geen wachtwoord, token, koekje of querystring. Wel de namen: het regelnummer, de melding, de naam van het veld en het pad. Zo blijft een false positive thuis te brengen en werkt `disabled-rules`. Upstream schrijft die waarden op drie plekken, en elke plek heeft een eigen ingreep:

| Waar upstream een waarde schrijft | Wat wij doen |
|---|---|
| libmodsecurity: `(Value: …)` in de melding van elke treffer, en de URI met querystring in de auditlog | `patches/0001-no-request-values-in-logs.patch`, op libmodsecurity 3.0.17 uit de gesigneerde release-tarball. Alleen die library wordt gebouwd; nginx, de connector en de CRS blijven die van upstream |
| CRS-regels: `logdata` (`Matched Data: … found within ARGS:password: <waarde>`) en twee `msg`-teksten | herschreven naar `%{MATCHED_VAR_NAME}`. Een guard in de build faalt op elke macro in een `logdata` of `msg` die een waarde kan bevatten, en een tweede als de herschrijving een regel buiten zijn logtekst raakt: een `setvar` met `%{MATCHED_VAR}` rekent met de waarde, niet met de naam |
| nginx: de request line in de accesslog, en in elke regel van de error log vanaf niveau `error` | een accesslog-formaat met `$request_method $uri $server_protocol` en zonder referer, en `LOGLEVEL=crit` |

De prijs van `LOGLEVEL=crit`: fouten naar de upstream (een app die niet antwoordt, een timeout) staan niet meer in de error log. Ze staan wel als 502 of 504 in de accesslog. nginx heeft geen instelling om de request line uit de error log te laten.

Wat er wel blijft staan: het pad van het verzoek. Een token in het pad (`/reset/<token>`) staat dus in de accesslog, net als in de log van de router.

Daarnaast merkt de applicatie niet dat de WAF er is. Upstream pikt paden in, luistert op een tweede poort en verandert headers; dat halen we er in de build uit, met een guard per punt:

| Upstream | Wij |
|---|---|
| `/healthz`, `/metrics/nginx` en `/50x.html` zijn van nginx | geen location naast `location /` |
| een TLS-server op `SSL_PORT` (8443) | weg, TLS stopt bij de router |
| `Host` als `$host` (kleine letters, zonder poort) | `$http_host` |
| `X-Forwarded-For` met de peer erachter, en een eigen `X-Real-IP` | beide ongewijzigd door |
| `X-Forwarded-Proto` en `-Port` uit env | ongewijzigd door |
| `Proxy` weggehaald | ongewijzigd door (CRS-regel 920450 blokkeert hem in `block`, dat is een regel en geen proxygedrag) |
| headers met een underscore weggegooid, 400 boven 8 kB aan headers | doorgelaten, buffers van 64 kB |
| `Server: nginx`, CORS-headers erbij en op elke 403 `Content-Type: text/html` | de headers van de applicatie |

Wat bij een sidecar hoort en dus blijft: de applicatie ziet `127.0.0.1` als peer, ModSecurity leest de body voordat het verzoek doorgaat, en in `block` antwoordt een treffer met een 403. Die 403 is platte tekst met een referentie, `$request_id`, die ook de `unique_id` van de auditregel is: een bezoeker die geblokkeerd wordt, kan de referentie melden. De pagina is een named location (`@zad_forbidden`), dus hij neemt geen pad van de applicatie, en een 403 van de applicatie zelf komt ongewijzigd door.

De mappen die de entrypoint en ModSecurity beschrijven zijn schrijfbaar voor groep 0, zoals OpenShift een willekeurige uid in groep 0 start. Een initcontainer die ze kopieert is niet nodig. Daar hoort `/tmp/modsecurity` bij: ModSecurity zet een geüpload bestand in `/tmp/modsecurity/upload`, en zonder schrijfrecht faalt elke multipart-upload met een bestand op een 400.

## Geheugen en limieten

| Upstream | Wij |
|---|---|
| libmodsecurity leest een body die nginx op schijf zette in zijn geheel in het geheugen, en kapt hem pas daarna af op `SecRequestBodyLimit` | `patches/0002-request-body-from-file-in-chunks.patch`: lezen in blokken van 64 kB tot de limiet. Een upload kost daarmee geheugen naar de limiet, niet naar zijn grootte |
| een multipart-body boven `SecRequestBodyLimit` krijgt met `ProcessPartial` een 400 (regel 200002), want de afgekapte body mist zijn laatste boundary | `multipart-over-limit.conf` zet vóór 200002 regel 200090, die 200002 tot en met 200004 uitzet als de body over de limiet ging en de parsefout van multipart komt. Zo'n body gaat ongeïnspecteerd door |
| één server: de rate limit en `limit_conn` van nginx draaien in een latere fase dan ModSecurity, dus pas nadat de body binnen is en CRS heeft gedraaid | een voorste server op `PORT` met `modsecurity off`, die `includes/zad-front-limits.conf` insluit en via `unix:/tmp/zad-waf.sock` doorgeeft aan de server met ModSecurity. Het image levert dat bestand leeg; de sidecar mount er zijn limieten op. Beide sockets hebben een vaste `rcvbuf` van 256 kB, anders groeit de kernel de buffer per upload tot enkele MB en telt dat mee in de geheugenlimiet |

`task test-web-application-firewall` bouwt het image en draait het in `detect` en `block`, onder uid 1001 in groep 0, voor een echo-app (`smoke-echo.py`):

- **Log** (`smoke-requests.sh`): een marker in een formulierveld, een JSON-veld, een multipart-veld, een cookie, `Authorization`, een eigen header, de referer en de querystring, plus kapotte JSON en XML. Faalt als de marker in een logregel staat, of als er geen treffer met regelnummer en veldnaam meer in de log komt.
- **Transparant** (`smoke-transparency.sh`): elk verzoek uit de tabel gaat rechtstreeks en via de WAF naar de app. Faalt als de app iets anders ontvangt, de client iets anders terugkrijgt, de WAF op meer dan zijn eigen poort luistert, of een aanval in `block` geen 403 met platte tekst en een referentie krijgt die als `unique_id` in de log staat.
- **Alleen wat telt in de log**: de twee conf-bestanden uit `operations-manager/python/manifests/waf/` gaan met `docker cp` de container in, op de paden waar de sidecar ze mount. Faalt als tien verzoeken die geen treffer hebben een logregel geven, of als een aanval niet precies een auditregel met `949110` geeft.
- **Bodies en limieten**: de body-instellingen, de rate limit en de geheugen- en CPU-limiet van de sidecar. Faalt als een bestand in multipart niet bij de app komt, een XSS in een multipart-veld geen 403 krijgt, JSON boven 128 kB geen 400, een multipart van 64 MB niet doorkomt, als van dertig gelijktijdige uploads van één IP er niet precies twintig doorgaan en tien een 429 krijgen, of als van honderd aanvallen van één IP CRS er meer ziet dan de burst toelaat.

`task publish-web-application-firewall` draait die toets eerst.

## Een nieuwe versie

1. Kies een tag met datum, nooit `nginx-alpine` of `4-nginx-alpine`: die schuiven mee. Haal de digest van de manifest list op:

   ```bash
   TAG=4.31.0-nginx-alpine-202611300311
   docker buildx imagetools inspect "owasp/modsecurity-crs:${TAG}" | sed -n 's/^Digest: *//p'
   ```

2. Zet `WAF_VERSION` en `WAF_DIGEST` in `Dockerfile` op die waarden.
3. Kijk welke libmodsecurity upstream meelevert (`ls /usr/local/modsecurity/lib/` in het image). Is dat een andere versie, zet dan `LIBMODSECURITY_VERSION` en `LIBMODSECURITY_SHA256` op die versie, toets de handtekening van de tarball (`.asc` bij de release, sleutel `0B2BA1924065B44691202A2AD286E022149F0F6E`, OWASP ModSecurity), en kijk of de patch nog past. De build faalt als nginx een andere library laadt dan de onze, dus een vergeten stap valt op.
4. Commit, en draai `task publish-web-application-firewall`. De tag is `<WAF_VERSION>-zad-<CalVer>`, met de CalVer van `scripts/calver-tag.sh` (datum, tijd en commit); met niet-gecommitte wijzigingen in deze map weigert de task. Hij draait de rooktest, bouwt voor amd64 en arm64 en pusht naar GHCR, met `--provenance=false --sbom=false`. Upstream heeft wel een attestation-manifest (`unknown/unknown`), en die vorm geeft 500 via het proxypad `ghcr-rig` (Quay PROJQUAY-10068); onze build laat hem weg.
5. Zet het package in GHCR op **public** als het nieuw is, anders kan een cluster hem niet anoniem ophalen.
6. Toets wat je gepusht hebt. De manifest list noemt linux/amd64 en linux/arm64 en verder niets. Toets de anonieme toegang apart, want ingelogd zegt niets:

   ```bash
   TAG=<de tag uit de uitvoer van de publish>
   docker buildx imagetools inspect ghcr.io/minbzk/base-images/web-application-firewall:${TAG}

   TOKEN=$(curl -s "https://ghcr.io/token?scope=repository:minbzk/base-images/web-application-firewall:pull&service=ghcr.io" | jq -r .token)
   curl -sI -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer ${TOKEN}" \
     -H "Accept: application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json" \
     "https://ghcr.io/v2/minbzk/base-images/web-application-firewall/manifests/${TAG}"
   ```

   Die laatste moet 200 geven. Een private package geeft 401.
7. Zet daarna pas de tag en digest van het gepubliceerde image in het sidecar-template.
8. Genereer de momentopname van de CRS-regelnummers opnieuw met `task waf-crs-rule-ids` en commit hem. Hij draagt de beschermde reeksen van `disabled-rules`, en zijn toets blijft rood zolang de CRS-versie in de momentopname niet die van `WAF_VERSION` is.

Let bij een nieuwe CRS-versie op de standaardwaarden die de sidecar overschrijft (toegestane methoden, de limieten van de body, timeouts): die staan bij de sidecar van de service. Een nieuwe CRS-versie kan regels toevoegen die in `detect` eerst te zien moeten zijn.
