# Web Application Firewall

## Wat het is

De service `web-application-firewall` zet een sidecar voor een component: nginx met ModSecurity v3 en de OWASP Core Rule Set (CRS). Die sidecar weert bekende aanvallen en scans voordat ze bij de applicatie komen, en begrenst het aantal verzoeken per client-IP. De applicatie hoeft er zelf niets voor te doen, met een voorbehoud: leest ze het clientadres uit, dan is de rechtse waarde in `X-Forwarded-For` dat niet meer, en of `X-Real-IP` het wel is hangt aan de router voor de firewall (zie Waar je op moet letten).

De service staat per component aan of uit, en is per component in te stellen: een false positive is een eigenschap van één applicatie, niet van een project.

## Waarom een sidecar en niet een WAF in de gateway

Op productie komt het verkeer binnen via de OpenShift-router van ODCN (HAProxy), en daar sturen wij alleen annotaties aan. De gateway-route (Envoy Gateway) draait alleen op de sandbox. Een sidecar is daarmee nu de enige plek op productie waar wij dit zelf in de hand hebben. Komt er later een WAF in de gateway, dan gebruikt die dezelfde CRS-regels en kan de sidecar per component weg.

## Hoe het werkt

Zonder deze service wijst de Service van een component naar de applicatiepoort. Met de firewall wijst hij naar de sidecar, en de sidecar stuurt door naar wat er achter hem zit:

```
router → Service:8095 → nginx + CRS → localhost:<app-poort> → app
```

Met ook een [authorization wall](authorization-wall.md) staat de firewall vooraan, want een scan moet geweigerd worden voordat hij bij het inloggen is:

```
router → Service:8095 → nginx + CRS → localhost:4180 → oauth2-proxy → localhost:<app-poort> → app
```

### De keten van voorliggende sidecars

Elke service die de pod afschermt, declareert een `front_port`: de auth wall 4180, de firewall 8095. `apply_manifest_contributions` (`opi/manager/project/manifests/contributions.py`) loopt de contributies af in `manifest_order` en doet bij elke `front_port` twee dingen: de `service_port` die hij aantreft wordt de upstream van die sidecar (in `sidecar_upstreams`), en `service_port` verschuift naar de front port. Wie de hoogste `manifest_order` heeft, staat dus vooraan, en elke sidecar wijst naar de sidecar vóór hem. De sjablonen lezen hun upstream uit `sidecar_upstreams[<sidecar-naam>]`.

Alles wat `service_port` al gebruikte volgt daarmee mee: de Service, de Ingress, de HTTPRoute en de waker van de slaapstand. De poort waarop een ander component dit component bereikt komt uit `component_fronting_services` in de registry, zodat één regel bepaalt wat de portal toont en wat er wordt gerenderd.

De volgorde in het projectbestand doet niet mee: de keten komt uit `manifest_order`, niet uit de volgorde waarin de services genoteerd staan.

## Gebruik

```yaml
components:
  - name: frontend
    ports:
      inbound: [8080]
    services:
      - publish-on-web
      - web-application-firewall:
          config:
            mode: block
            disabled-rules: [920440]
            rate-limit: 50
```

| Veld | Standaard | Wat het doet |
|---|---|---|
| `mode` | `block` | `block` antwoordt met een 403, `detect` logt een treffer en laat het verzoek door |
| `disabled-rules` | leeg | CRS-regelnummers die voor dit component niet gelden; de uitweg uit een false positive. Gescheiden door komma's, spaties of iets anders: elk getal telt, dubbele vallen weg. In de API mag het ook een string per nummer of één string zijn; opgeslagen wordt altijd een lijst gehele getallen |
| `rate-limit` | 20 | verzoeken per seconde per client-IP, 0 tot en met 100; `0` zet de begrenzing uit. Het formulier biedt 0, 20, 50 en 100; een andere waarde uit de API blijft daar gekozen staan |

De firewall weert vanaf het begin. Weigert hij legitiem verkeer, lees dan de treffer in de log van de container `web-application-firewall` en zet het regelnummer in `disabled-rules`. Wie eerst wil zien wat er op het eigen verkeer valt, zet tijdelijk `detect` aan.

`disabled-rules` neemt alleen gehele getallen in de CRS-reeks (900000 tot en met 999999) en de reeks van de verzoeklimieten van het image (200000 tot en met 200099). Die grens is de reden dat het veld geen vrije tekst is: de nummers worden als `SecRuleRemoveById` in de ConfigMap gerenderd, en zonder grens zou het veld een weg zijn om willekeurige ModSecurity-configuratie in de pod te krijgen.

## Wat er in de auditlog komt

De auditlog van ModSecurity gaat als JSON naar stdout, en is dus in Loki te zoeken. `MODSEC_AUDIT_LOG_PARTS` staat op `AHZ`: het tijdstip, het adres van de vorige hop, de methode, het pad en de statuscode (A), en de regels die vielen met hun nummer (H). De standaard van het image is `ABIJDEFHZ`, en die zet met deel B de request headers in de log en met deel F de response headers, dus het sessiekoekje, de Authorization-header en `Set-Cookie`. Dat is wat [logniveau-en-redactie.md](logniveau-en-redactie.md) (BIO2 8.15.02 en 5.34) wil voorkomen, en beide delen zijn daarom uitgezet. Deel F weegt zwaarder dan het lijkt: elke false positive op legitiem verkeer van een ingelogde gebruiker zou het sessiekoekje van die gebruiker wegschrijven, met de authorization wall erachter ook het `_oauth2_proxy`-koekje. De request body valt onder deel C, en dat staat in geen van beide reeksen; deel I (een beknopte variant daarvan) staat wel in de standaard, maar ModSecurity v3 schrijft het niet. Wat deel H wel houdt, is het regelnummer, de melding van de regel en de naam van het veld waarop hij viel; zonder dat is een false positive niet thuis te brengen. De waarde van dat veld komt er niet in, zie hieronder. De werkwijze uit Gebruik hangt daaraan: het regelnummer dat je in `disabled-rules` zet, staat in deel H, en het verzoek waar het op viel in deel A. Het adres in deel A is het peer-adres, dus de router of de ingress-pod; het adres van de bezoeker staat in de accesslog-regel ernaast, die op `$http_x_forwarded_for` eindigt en naar dezelfde stdout gaat.

### Geen waarde uit een verzoek in de log

Geen enkele waarde uit een verzoek komt in een log: geen wachtwoord, token, koekje, header of querystring. Een record van een treffer noemt het regelnummer, de melding van de regel en de naam van het veld, bijvoorbeeld `"ruleId": "942100"` met `"data": "ARGS:password"`. Daarmee blijft een false positive thuis te brengen en blijft `disabled-rules` bruikbaar, want dat veld heeft het regelnummer nodig.

Upstream doet dit niet: libmodsecurity zet de eerste 100 tekens van de geraakte waarde in de melding van elke treffer, en de CRS-regels zetten die waarde nog een keer in hun `logdata`. Beide zijn met configuratie niet uit te zetten (`sanitiseArg` en `sanitiseMatched` worden door ModSecurity v3 geweigerd en de pod start dan niet; een eigen `logdata` via `SecRuleUpdateActionById` haalt de waarde niet weg). Daarom draait de sidecar ons eigen image, met een patch op libmodsecurity en met herschreven `logdata`-teksten. Wat dat per plek doet en hoe de build het afdwingt staat in [`images/web-application-firewall/README.md`](../images/web-application-firewall/README.md).

Twee gevolgen om te kennen:

- **`LOGLEVEL=crit`.** nginx zet de request line in elke regel van zijn error log, en dat is niet apart uit te zetten, dus die log staat op `crit`. Een fout naar de applicatie (geen antwoord, een timeout) staat daarmee niet meer in de error log, wel als 502 of 504 in de accesslog. Ook de opstartregels van nginx (versie, aantal geladen regels) staan er niet meer in; `nginx -t -g "error_log stderr notice;"` in de container laat ze alsnog zien.
- **Het pad blijft gelogd.** De accesslog noemt methode, pad en protocol, zonder querystring en zonder referer. Een token in het pad zelf (`/reset/<token>`) staat dus in de log, net als in de log van de router ervoor.

`MODSEC_AUDIT_LOG_RELEVANT_STATUS` staat op `^5`. De standaard van het image (`^(?:5|4(?!04))`) laat de auditlog ook vuren op elke 4xx behalve 404 van de applicatie zelf, dus zonder treffer en ook in `detect`: een gebruiker die zijn wachtwoord verkeerd typt zou dan een auditrecord opleveren. Een CRS-treffer wordt altijd gelogd, los van deze instelling, want de regels van CRS schrijven zelf naar de auditlog.

## Standaardwaarden: de firewall zit functionaliteit niet in de weg

Out of the box weert CRS een paar dingen die wij nodig hebben. De sidecar zet die standaarden daarom zelf, en dat staat in het sjabloon en niet in de configuratie van de gebruiker:

| Wat | Standaard in CRS of het image | Onze standaard |
|---|---|---|
| HTTP-methoden (regel 911100) | `GET HEAD POST OPTIONS` | ook `PUT PATCH DELETE` |
| Grootte van de request body (12,5 MB) | `Reject` | `ProcessPartial`: de eerste 12,5 MB wordt gelezen, de rest gaat door. Grootte weert nooit |
| Body zonder bestanden | 128 KB | 12,5 MB, gelijk aan de body-limiet |
| Aantal argumenten (regel 200007) | 1000, `deny 400` | 10000 |
| Response bodies inspecteren | aan | uit: kost CPU en latency, en de uitgaande regels zijn niet waarvoor dit er staat |
| Workers | één per core van de node | 1 |

Het paranoia level blijft 1. Het is bewust niet instelbaar: `disabled-rules` dekt de gevallen die er in de praktijk zijn, en een hoger niveau levert vooral meer false positives.

## Rate limiting

De sleutel is het **meest rechtse** adres in `X-Forwarded-For`, dus het adres dat de router er zelf bij zette. Het linkse kiest de client zelf en is dus geen identiteit. Een verzoek zonder die header krijgt een lege sleutel, en nginx telt een lege sleutel niet mee: verkeer van andere componenten en de probes van de kubelet blijven daarmee buiten de telling, want die komen niet via de router binnen.

De burst is 2,5 keer de limiet: zonder burst loopt een browser die een pagina met een handvol bestanden in één keer ophaalt al tegen de grens. Een overschrijding geeft een 429. In `detect` staat `limit_req_dry_run on`, dus dan wordt alleen gelogd.

## Guards

- **`tls: passthrough` kan niet.** De pod krijgt dan de versleutelde stroom en de sidecar heeft geen verzoek om te lezen. De combinatie wordt geweigerd in `validate_project`, dat op elke schrijfweg draait (wizard, modal-edit, API, projectbestand), dus ook bij publiceren naar het projectbestand. Met het standaardcertificaat of `provided` werkt het wel: daar maakt de router TLS open.
- **Geen botsing met een poort van een sidecar.** Een inbound poort die gelijk is aan 8095, of aan 4180 als de auth wall er ook op staat, wordt geweigerd: de Service publiceert elke inbound poort, en de applicatie zou dan de ingang van een sidecar overnemen.
- **`publish-on-web` is vereist.** Zonder route is er geen verkeer van buiten om te weren.

## Waar je op moet letten

- **`/healthz` is bezet.** De sidecar antwoordt zelf op dat pad, dus een `/healthz` van de applicatie is van buiten niet meer bereikbaar.
- **`X-Forwarded-For` krijgt een adres bij, `X-Real-IP` niet.** De sidecar is een proxy in de keten, dus hij voegt zijn eigen peer aan `X-Forwarded-For` toe. Dat is de router of de ingress-pod, en daarmee is de rechtse waarde in die header niet meer het adres van de client. Gemeten tegen het gepinde image: een verzoek met `X-Forwarded-For: 203.0.113.9` komt bij de applicatie aan als `X-Forwarded-For: 203.0.113.9, 172.17.0.1`. Die append staat hard in `includes/proxy_backend.conf` van het image en gaat alleen met een eigen include weg. Wat wel te sturen was, is `X-Real-IP`: het image zet die standaard ook op zijn eigen peer, en dat zou het adres van de client helemaal wegnemen voor een applicatie die hem daar leest, met een IP-allowlist die interne adressen vertrouwt als het ergste geval. `REAL_IP_PROXY_HEADER` staat daarom op `X-Waf-Peer-Ip`, zodat de `X-Real-IP` die binnenkomt heel blijft; het peer-adres van de sidecar staat onder die eigen naam.
- **Dat `X-Real-IP` het clientadres is, garandeert de sidecar niet.** Hij laat de header staan zoals hij binnenkomt, dus wie hem vult beslist wat er staat. Gemeten tegen het gepinde image: een verzoek met een door de client gekozen `X-Real-IP: 10.0.0.5` komt ongewijzigd bij de applicatie aan. Per routing-stand:
  - **sandbox, ingress-stand: vastgesteld.** In de gerenderde config van de ingress-nginx-pod staat `proxy_set_header X-Real-IP $remote_addr;` op elk server-blok, dus de waarde van de client wordt daar overschreven.
  - **sandbox, gateway-stand (Envoy Gateway): niet vastgesteld.** Envoy zet uit zichzelf geen `X-Real-IP`.
  - **productie, OpenShift-router: niet vastgesteld.** Van die router is in dit repo alleen vastgelegd wat hij met `X-Forwarded-For` doet (`forwardedHeaderPolicy: Append`, zie `opi/utils/client_ip.py`).

  Daarom raadt `help.md` een tenant aan om op de twee niet vastgestelde standen geen allowlist, eigen begrenzing of blokkade op `X-Real-IP` te bouwen: een allowlist die op een door de aanvaller gekozen header matcht, faalt naar open. Wordt de ODCN-router gemeten, dan kan die tekst in een regel definitief worden.
- **De sidecar buffert een upload in de pod.** Met `client_max_body_size 0` leest nginx de hele body in `/var/cache/nginx/client_temp` voordat hij hem doorstuurt, en ModSecurity houdt daar zijn eigen kopie: gemeten 128 MB voor een body van 80 MB. Het emptyDir daarvoor staat op `1Gi`, want een pod die over de grens van zijn emptyDir gaat wordt door de kubelet verdrongen. Dat is de bovengrens die "grootte weert nooit" in de praktijk heeft: ongeveer 600 MB per verzoek dat tegelijk loopt.
- **De CORS-headers van het image zijn uitgezet.** `includes/cors.conf` zet `Access-Control-Allow-Headers: *` op elke status en `Access-Control-Allow-Origin: *` op een 403, en overschrijft daarmee de eigen CORS-headers van de applicatie. Met `Allow-Credentials: true` is een letterlijke `*` in `Access-Control-Allow-Headers` volgens de spec geen wildcard, dus een applicatie met een smalle lijst kan erdoor stuklopen. `CORS_HEADER_ACCESS_CONTROL_ALLOW_HEADERS` en `CORS_HEADER_403_ALLOW_ORIGIN` staan daarom leeg, en een lege waarde haalt bij headers-more de header weg (gemeten).
- **`readOnlyRootFilesystem: false`** voor deze sidecar, anders dan bij de andere. De entrypoint van het image rendert zijn configuratie met envsubst naar `/etc/nginx`. De Kyverno-policy hiervoor staat op Audit, en de applicatiecontainer zelf heeft hetzelfde.
- **Een init-stap zet schrijfbare kopieen klaar.** Het image schrijft bij het opstarten naar `/etc/nginx`, `/etc/modsecurity.d` en `/opt/owasp-crs`, en die zijn van uid 101 (`nginx`). De pod draait onder een andere uid: 1001 op kind, een door de SCC toegekende uid op OpenShift. Zonder ingrijpen valt de container om op `Permission denied` (gemeten op de sandbox). `runAsUser: 101` op de container zou dat op kind oplossen maar op OpenShift door de admission geweigerd worden, dus `init-web-application-firewall.yaml.jinja` kopieert die drie mappen naar emptyDir-volumes, die de fsGroup van de pod krijgen, en zet de ConfigMap met de eigen regels er in dezelfde stap in. Een vierde emptyDir op `/var/cache/nginx` is er voor de tijdelijke bestanden van nginx zelf.
- **De sidecar leest zijn configuratie alleen bij het opstarten.** Een gewijzigde regel of limiet raakt alleen de ConfigMap, en dat vervangt de pod niet. Daarom staat er een env-var `ZAD_WAF_CONFIG_REVISION` op de container met een digest van die configuratie: verandert de configuratie, dan verandert de containerspec en rolt de pod.

## Het image

`ghcr.io/minbzk/base-images/web-application-firewall`, een spiegel van `owasp/modsecurity-crs:nginx-alpine` in ons eigen register, net als `images/mc`. De spiegel is niet alleen een kopie: hij bouwt libmodsecurity met een patch en herschrijft de `logdata` van de CRS-regels, zodat geen waarde uit een verzoek in een log komt (zie `images/web-application-firewall/README.md`, en de sectie over de auditlog hierboven). De Dockerfile in `images/web-application-firewall/` pint de upstream-tag plus digest en de versie van libmodsecurity, `task publish-web-application-firewall` publiceert hem multi-arch, en het image staat in de containerscan van `.github/workflows/security.yml`. Op ODCN herschrijft de admission `ghcr.io` naar `rcr.rijksapps.nl/ghcr-rig`.

Het sjabloon pint tag en digest: `4.31.0-nginx-alpine-202611300311-zad1@sha256:9887b76d...`. Beide sjablonen (de sidecar en de init-stap) pinnen hetzelfde image.

Drie uitzonderingen in `.trivyignore.yaml` horen bij dit image: CVE-2026-107494 en CVE-2026-124709 (openssl) en CVE-2026-140044 (busybox), alle in de alpine-laag van upstream. Ze staan er omdat de pin al op de nieuwste upstream-build staat en een apk-bump dus niet in dit repo zit, en omdat geen van de drie bereikbaar is in deze opstelling: de sidecar luistert alleen plain HTTP en de pod start geen busybox-httpd en geen `ssl_client`. Ze vervallen op 15 januari 2027; publiceert upstream voor die tijd een nieuwe build, dan is de spiegel opnieuw publiceren de echte oplossing.

## Afhankelijkheden

- `publish-on-web` (vereist)
- Het gespiegelde image in `ghcr.io/minbzk/base-images`

## Code

| Waar | Wat |
|---|---|
| `opi/services/catalog/web_application_firewall/` | de service, het config-model, de editables en de visualizers |
| `manifests/sidecar-web-application-firewall.yaml.jinja` | de container en de ConfigMap |
| `manifests/init-web-application-firewall.yaml.jinja` | de init-stap met de schrijfbare kopieen en de volumes |
| `opi/manager/project/manifests/contributions.py` | de keten van voorliggende sidecars |
| `opi/services/registry.py` | `component_fronting_services`, `fronting_service_ports` |
| `images/web-application-firewall/` | de spiegel van het upstream-image |
