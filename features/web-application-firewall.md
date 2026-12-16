# Web Application Firewall

## Wat het is

De service `web-application-firewall` zet een sidecar voor een component: nginx met ModSecurity v3 en de OWASP Core Rule Set (CRS). Die sidecar weert bekende aanvallen en scans voordat ze bij de applicatie komen, en begrenst het aantal verzoeken per client-IP.

De firewall geeft het verzoek ongewijzigd door: geen eigen header, geen pad of poort die hij inpikt, geen header die hij verandert of weghaalt, en de bezoeker krijgt het antwoord van de applicatie. De applicatie ziet dus hetzelfde verzoek als zonder firewall, met twee uitzonderingen die bij een sidecar horen: het TCP-peeradres is `127.0.0.1`, en ModSecurity leest de body voordat het verzoek doorgaat, dus een upload komt pas aan als hij helemaal binnen is. In `block` antwoordt een treffer met een eigen 403: platte tekst met een referentie, die in de log van de container `web-application-firewall` als `unique_id` bij de treffer staat. Een bezoeker die geblokkeerd wordt, kan die referentie melden. Hoe het image dat afdwingt staat in [`images/web-application-firewall/README.md`](../images/web-application-firewall/README.md).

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

Binnen die reeks zijn vier blokken beschermd en worden ze geweigerd: 900000-901999 (`crs-setup.conf` en de initialisatie), 949000-949999 en 959000-959999 (de beslissing op de anomaly score, in- en uitgaand) en 980000-980999 (de correlatie in de log). Die regels herkennen geen aanval, ze voeren de blokkade uit of zetten de CRS op: wie 949110 uitzet, laat het component op `block` staan terwijl het niets meer weert. De uitweg uit een false positive is de regel die de treffer gaf, niet de regel die de score optelt. De reeksen staan in `config_model.py`; de momentopname `crs_rule_ids.json` naast dat bestand houdt per CRS-bestand bij welke nummers erin zitten, en toetst daarmee dat de reeksen precies de blokkaderegels van de gepinde CRS-versie dekken en geen enkele detectieregel. Een nieuwe CRS-versie vraagt `task waf-crs-rule-ids`.

## Wat er in de log komt

In de log van de container `web-application-firewall` staan twee soorten regels, en niets anders:

- **Een geblokkeerd verzoek**, als JSON-auditrecord van ModSecurity. In `detect` staat het record er ook, maar is het verzoek doorgelaten. Het noemt de regelnummers die meededen en de score die blokkeert (`949110`), de melding van elke regel, de naam van het veld en het pad. Dat geldt ook voor een blokkade door de verzoeklimieten van het image zelf, die met een 400 antwoorden: een body die niet te parsen is (`200002`) of te veel argumenten (`200007`).
- **Een verzoek dat de rate limit of de verbindingslimiet tegenhield**, als een regel in de accesslog met status 429. In `detect` staan de dry-runs aan en is de status die van de applicatie, maar de regel staat er ook.

Een treffer onder de drempel van de anomaly score staat er niet in, en een gewoon verzoek al helemaal niet. Dat scheelt: een `GET /healthz` van de kubelet raakt regel 920350 (een IP-adres als `Host`) en gaf voorheen een auditregel per probe. Twee instellingen zorgen daarvoor:

- `ACCESSLOG=/dev/null` zet de accesslog van het image uit, en `access-log-blocked-only.conf` zet er een terug die alleen schrijft als `$limit_req_status` op `REJECTED` staat.
- `log-only-blocked.conf` gaat als CRS-plugin mee en zet in fase 5 `ctl:auditEngine=Off` zodra geen van beide anomaly scores zijn drempel haalt en het image zelf niets heeft geweerd. Zonder die regel schrijft `RelevantOnly` een record bij elke CRS-treffer, ook onder de drempel. De verzoeklimieten van het image raken geen score, dus zetten ze zelf een markering: `SecRuleUpdateActionById` vervangt de weerende actie van een regel, en daarom noemt elke regel in dat bestand de `deny` die hij al had.

Beide bestanden staan in `operations-manager/python/manifests/waf/`, worden als ConfigMap-sleutel in het sjabloon ingesloten en zijn dezelfde bestanden die `task test-web-application-firewall` het image meegeeft.

Geen enkele waarde uit een verzoek komt in een log: geen wachtwoord, token, koekje, header of querystring. Het pad blijft wel gelogd, dus een token in het pad zelf (`/reset/<token>`) staat erin, net als in de log van de router ervoor.

Dat is genoeg om een false positive thuis te brengen, en het is wat `disabled-rules` nodig heeft. Upstream zet de geraakte waarde zelf wel in zijn melding en in de `logdata` van de CRS-regels; dat is met configuratie niet uit te zetten, en daarom draait de sidecar ons eigen image. Wat dat per plek doet en hoe de build het afdwingt staat in [`images/web-application-firewall/README.md`](../images/web-application-firewall/README.md).

`MODSEC_AUDIT_LOG_PARTS` staat op `AHZ` en niet op de `ABIJDEFHZ` van het image: deel B zet de request headers in de log en deel F de response headers, dus het sessiekoekje, de Authorization-header en `Set-Cookie`. Dat is wat [logniveau-en-redactie.md](logniveau-en-redactie.md) (BIO2 8.15.02 en 5.34) wil voorkomen. `MODSEC_AUDIT_LOG_RELEVANT_STATUS` zet de sidecar niet: onder de drempel staat de auditlog uit en daarboven wordt het record toch geschreven, dus de status beslist niets meer. Een 5xx van de applicatie is niet de zaak van de firewall.

`LOGLEVEL=crit` hoort bij het image: nginx zet de request line in elke regel van zijn error log en dat is niet apart uit te zetten. Een fout naar de applicatie (geen antwoord, een timeout) staat daarmee nergens in de log van deze container: de accesslog schrijft alleen bij een rate limit, en de auditlog staat uit zolang de firewall zelf niets weerde. De client ziet de 502 of 504, en of de applicatie draait staat in het portaal en in de log van haar eigen container.

## Standaardwaarden: de firewall zit functionaliteit niet in de weg

Out of the box weert CRS een paar dingen die wij nodig hebben. De sidecar zet die standaarden daarom zelf, en dat staat in het sjabloon en niet in de configuratie van de gebruiker:

| Wat | Standaard in CRS of het image | Onze standaard |
|---|---|---|
| HTTP-methoden (regel 911100) | `GET HEAD POST OPTIONS` | ook `PUT PATCH DELETE` |
| Geïnspecteerd deel van de request body | 12,5 MB, `Reject` | 1 MB, `ProcessPartial`: de eerste 1 MB wordt geïnspecteerd, de rest gaat door. ModSecurity houdt ongeveer tien keer dit deel in het geheugen, dus deze limiet bepaalt het geheugen per gelijktijdige upload |
| Multipart-body boven die limiet | 400 (regel 200002), want de afgekapte body mist zijn laatste boundary | doorgelaten zonder inspectie (regel 200090 in het image). Grootte weert nooit |
| Formulier, JSON of XML zonder bestanden | 128 KB, daarboven een 400 (regel 200002) | gelijk aan CRS |
| Content types (regel 920420) | formulier, multipart, XML, SOAP, JSON | ook `application/octet-stream` |
| Aantal argumenten (regel 200007) | 1000, `deny 400` | 10000 |
| Response bodies inspecteren | aan | uit: kost CPU en latency, en de uitgaande regels zijn niet waarvoor dit er staat |
| Workers | één per core van de node | 1 |
| Rate limit | voor elk verzoek na ModSecurity | in een eigen server vóór ModSecurity, zie [Rate limiting](#rate-limiting) |

Het paranoia level blijft 1. Het is bewust niet instelbaar: `disabled-rules` dekt de gevallen die er in de praktijk zijn, en een hoger niveau levert vooral meer false positives.

## Resources: de dienst declareert ze, de tuner stelt ze bij

De resources van de sidecar staan bij de dienst zelf (`SidecarSpec` in
`opi/services/catalog/web_application_firewall/__init__.py`): 64Mi request en 512Mi limit
geheugen, 50m request en 1 core limit CPU. De sidecar draait één worker, en die gebruikt
nooit meer dan één core. 512Mi past twintig gelijktijdige uploads van één IP, het maximum
van de verbindingslimiet bij de standaard rate limit. Dat is de default waarmee een verse sidecar
rendert, en meteen de ondergrens: de auto-tuner meet deze container apart en mag hem
verhogen of verlagen, maar nooit onder de gedeclareerde request. Een bijgestelde waarde
staat als `sidecar-resources` bij het component in het projectbestand, zie
`features/auto-resource-tuning.md`. Zet je `auto-tune-resources: false` op het component,
dan blijft ook de firewall op de gedeclareerde waarden staan.

## Rate limiting

De sleutel is het **meest rechtse** adres in `X-Forwarded-For`, dus het adres dat de router er zelf bij zette. Het linkse kiest de client zelf en is dus geen identiteit. Een verzoek zonder die header krijgt een lege sleutel, en nginx telt een lege sleutel niet mee: verkeer van andere componenten en de probes van de kubelet blijven daarmee buiten de telling, want die komen niet via de router binnen.

De burst is 2,5 keer de limiet: zonder burst loopt een browser die een pagina met een handvol bestanden in één keer ophaalt al tegen de grens. Naast de rate limit telt een verbindingslimiet (`limit_conn`) de verzoeken die per client-IP tegelijk lopen, met hetzelfde getal als de rate limit. Een overschrijding van een van beide geeft een 429 en een regel in de accesslog. In `detect` staan `limit_req_dry_run` en `limit_conn_dry_run` aan, dus dan gaat het verzoek door en blijft alleen die logregel over.

Beide limieten staan in een eigen nginx-server vóór ModSecurity. De ModSecurity-module leest de body en draait de CRS-regels in een eerdere fase van nginx dan de limieten. In één server kreeg een aanvalsflood dus nooit een 429, en een upload boven de verbindingslimiet werd pas geweigerd als hij helemaal binnen was. De voorste server luistert op de poort van de firewall en geeft door via een unix-socket. Wat hij weigert, kost geen CRS en geen uploadbuffer: gemeten kreeg een flood van 20.000 aanvallen van één IP op 19.969 na een 429, met ruim 36.000 verzoeken per seconde op iets meer dan een halve core. De zones en de accesslog staan op http-niveau in `rate-limit.conf`, de limieten zelf in `front-limits.conf`, die alleen de voorste server insluit; op http-niveau zouden ze ook in de server erachter tellen.

Tegen verkeer van veel IP-adressen tegelijk helpt dit niet: dat hoort aan de rand van het cluster.

## Guards

- **`tls: passthrough` kan niet.** De pod krijgt dan de versleutelde stroom en de sidecar heeft geen verzoek om te lezen. De combinatie wordt geweigerd in `validate_project`, dat op elke schrijfweg draait (wizard, modal-edit, API, projectbestand), dus ook bij publiceren naar het projectbestand. Met het standaardcertificaat of `provided` werkt het wel: daar maakt de router TLS open.
- **Geen botsing met een poort van een sidecar.** Een inbound poort die gelijk is aan 8095, of aan 4180 als de auth wall er ook op staat, wordt geweigerd: de Service publiceert elke inbound poort, en de applicatie zou dan de ingang van een sidecar overnemen.
- **`publish-on-web` is vereist.** Zonder route is er geen verkeer van buiten om te weren.

## Waar je op moet letten

- **De sidecar buffert een upload in de pod.** Met `client_max_body_size 0` leest nginx de hele body in `/var/cache/nginx/client_temp` voordat hij hem doorstuurt. Het emptyDir daarvoor staat op `1Gi`, want een pod die over de grens van zijn emptyDir gaat wordt door de kubelet verdrongen. Dat is de bovengrens die "grootte weert nooit" in de praktijk heeft: samen 1 GB aan uploads die tegelijk lopen.
- **De page cache van die buffer telt mee in het geheugen van de container.** De kernel geeft hem vrij zodra hij naar schijf is geschreven. Komen er sneller uploads binnen dan de schijf van de node wegschrijft, dan vult hij de geheugenlimiet en volgt een OOM. Op een drukke Docker-VM is dat gemeten; op een node vraagt het honderden MB per seconde aan uploads op één pod.
- **Een multipart-upload boven 1 MB wordt niet geïnspecteerd**, ook de velden vóór het bestand niet: libmodsecurity vult geen `ARGS` na een parsefout van multipart. Wie een aanval in een upload opvult tot boven 1 MB, komt langs de firewall. Dat is de keerzijde van "grootte weert nooit"; scanners doen het niet.
- **De header `Expect` bereikt CRS niet.** CRS weert hem (regel 920450) tegen Expect-based desync. De voorste server handelt `100-continue` zelf af en geeft de header niet door, en naar de applicatie gaat hij ook niet: nginx stuurt `Expect` nooit door.
- **`readOnlyRootFilesystem: false`** voor deze sidecar, anders dan bij de andere. De entrypoint van het image rendert zijn configuratie met envsubst naar `/etc/nginx`. De Kyverno-policy hiervoor staat op Audit, en de applicatiecontainer zelf heeft hetzelfde.
- **`runAsGroup: 0`** op deze sidecar, ook anders dan bij de andere. Het image geeft zijn eigen mappen groep 0 met de rechten van de eigenaar, en de pod draait op kind als `1001:1001`, dus zonder deze override stopt de entrypoint op `Permission denied` in `/etc/nginx` (gemeten op de sandbox). De uid blijft die van de pod en `runAsNonRoot` blijft `true`; op OpenShift is groep 0 daar al de standaard.
- **Geen initcontainer.** De mappen die de entrypoint beschrijft zijn in het image schrijfbaar voor groep 0, zoals OpenShift een willekeurige uid in groep 0 start, dus de container schrijft zelf. Zijn eigen configuratie komt met vier `subPath`-mounts uit de ConfigMap op een pad binnen een map van het image: de zones van de rate limit en de accesslog op `/etc/nginx/conf.d/zad-rate-limit.conf`, die `nginx.conf` insluit, de limieten op `/etc/nginx/includes/zad-front-limits.conf`, die de voorste server insluit, en de uitgezette regels plus de regel die de auditlog beperkt op `/opt/owasp-crs/plugins/zad-disabled-rules-after.conf` en `/opt/owasp-crs/plugins/zad-log-only-blocked-after.conf`, die de entrypoint als CRS-plugin aanzet. Het emptyDir op `/var/cache/nginx` blijft, want daar buffert nginx een upload.
- **De probes zijn `tcpSocket` op de firewallpoort.** `/healthz` is van de applicatie, en nginx bindt zijn poort pas als de configuratie met ModSecurity en de CRS geladen is, dus de open poort zegt hetzelfde.
- **De sidecar leest zijn configuratie alleen bij het opstarten.** Een gewijzigde regel of limiet raakt alleen de ConfigMap, en dat vervangt de pod niet. Daarom staat er een env-var `ZAD_WAF_CONFIG_REVISION` op de container met een digest van die configuratie: verandert de configuratie, dan verandert de containerspec en rolt de pod.

## Het image

`ghcr.io/minbzk/base-images/web-application-firewall`, een spiegel van `owasp/modsecurity-crs:nginx-alpine` in ons eigen register, net als `images/mc`. De spiegel is niet alleen een kopie: hij bouwt libmodsecurity met een patch en herschrijft de `logdata` van de CRS-regels, zodat geen waarde uit een verzoek in een log komt (zie `images/web-application-firewall/README.md`, en de sectie over de auditlog hierboven). De Dockerfile in `images/web-application-firewall/` pint de upstream-tag plus digest en de versie van libmodsecurity, `task publish-web-application-firewall` publiceert hem multi-arch, en het image staat in de containerscan van `.github/workflows/security.yml`. Op ODCN herschrijft de admission `ghcr.io` naar `rcr.rijksapps.nl/ghcr-rig`.

Het sjabloon pint tag en digest: `4.31.0-nginx-alpine-202611300311-zad-2026.12.09.2331-9c366167@sha256:47fc0fcc...`.

Drie uitzonderingen in `.trivyignore.yaml` horen bij dit image: CVE-2026-107494 en CVE-2026-124709 (openssl) en CVE-2026-140044 (busybox), alle in de alpine-laag van upstream. Ze staan er omdat de pin al op de nieuwste upstream-build staat en een apk-bump dus niet in dit repo zit, en omdat geen van de drie bereikbaar is in deze opstelling: de sidecar luistert alleen plain HTTP en de pod start geen busybox-httpd en geen `ssl_client`. Ze vervallen op 15 januari 2027; publiceert upstream voor die tijd een nieuwe build, dan is de spiegel opnieuw publiceren de echte oplossing.

## Afhankelijkheden

- `publish-on-web` (vereist)
- Het gespiegelde image in `ghcr.io/minbzk/base-images`

## Code

| Waar | Wat |
|---|---|
| `opi/services/catalog/web_application_firewall/` | de service, het config-model, de editables en de visualizers |
| `manifests/sidecar-web-application-firewall.yaml.jinja` | de container en de ConfigMap |
| `opi/manager/project/manifests/contributions.py` | de keten van voorliggende sidecars |
| `opi/services/registry.py` | `component_fronting_services`, `fronting_service_ports` |
| `images/web-application-firewall/` | de spiegel van het upstream-image |
