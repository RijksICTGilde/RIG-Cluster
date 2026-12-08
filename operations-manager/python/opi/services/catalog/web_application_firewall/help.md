# Web Application Firewall

Zet een filter voor je component. Elk verzoek van buiten gaat eerst door nginx met ModSecurity en de OWASP Core Rule Set (CRS), en komt pas bij je applicatie als het door die regels heen komt. Je applicatie hoeft er zelf niets voor te doen.

## Wanneer gebruik je dit?

- Je component staat op internet en krijgt daar scans en aanvalspogingen op
- Je wilt dat pogingen om `.env`, `.git/config`, SQL-injectie of cross-site scripting te misbruiken worden geweerd voordat ze je applicatie raken
- Je wilt een bezoeker die honderden verzoeken per seconde doet afremmen

## Wat wordt er ingesteld?

Je pod krijgt een extra container die vooraan staat. Staat er ook een authorization wall op dit component, dan komt de firewall daarvoor: een aanvalsverzoek wordt geweerd voordat het bij het inloggen is.

Drie instellingen, per component:

- **Modus.** `detect` (standaard) logt een treffer en laat het verzoek door. `block` antwoordt met een 403. Begin altijd in `detect`, kijk in de log of je eigen verkeer treffers oplevert, en zet daarna `block` aan.
- **Uitgezette regels.** Regelnummers die voor dit component niet gelden. Elke treffer noemt zijn nummer in de log, dus een false positive los je op door dat nummer hier te zetten. Alleen nummers in de CRS-reeks (900000 tot en met 999999) en de verzoeklimieten van het image (200000 tot en met 200099).
- **Verzoeken per seconde.** Hoeveel verzoeken een bezoeker per seconde mag doen, geteld per IP-adres. Standaard 20, `0` zet het uit. Verkeer van andere componenten en de controles van Kubernetes tellen niet mee: die komen niet via de router binnen.

## Waar je op moet letten

- **`/healthz` is bezet.** De sidecar antwoordt zelf op dat pad, dus een `/healthz` van je eigen applicatie is van buiten niet meer bereikbaar. Gebruik een ander pad.
- **`tls: passthrough` kan niet.** Dan krijgt de pod de versleutelde stroom en is er geen verzoek om te lezen. Met het standaardcertificaat of een eigen certificaat (`provided`) werkt het wel.
- **De poort van je component verschuift.** Een ander component bereikt dit component op de poort die de portal laat zien, niet meer op je eigen inbound-poort. Dat gaat automatisch mee in de rechten tussen componenten.
- **Bouw geen allowlist op `X-Real-IP`.** De firewall laat die header staan zoals hij binnenkomt, dus een bezoeker kan hem zelf meesturen. Dat de router hem overschrijft is alleen vastgesteld voor de ingress-stand van de sandbox, niet voor de gateway-stand en niet voor productie. Gebruik hem dus niet voor een allowlist, een eigen begrenzing of een blokkade voordat dat voor jouw route gemeten is. De rechtse waarde in `X-Forwarded-For` is het adres van de firewall zelf, en dus ook niet dat van de bezoeker.
- **Valt een regel op een veld met een geheim, dan staat dat geheim in de log.** Een treffer noemt de hele waarde van het geraakte veld, met de naam erbij, ook in `detect` waar de inlog gewoon slaagt. Behandel de containerlog van dit component daarom als gegevens met dezelfde gevoeligheid als wat je formulieren ontvangen, draai een wachtwoord of sleutel die je erin tegenkomt, en zet een regel die dit op legitiem verkeer oplevert in `disabled-rules`, met de prijs erbij dat hij op dit component dan ook niets meer weert. Redactie per veld kan de firewall niet.
- **De treffers staan in de log** van de container `web-application-firewall`, als JSON, en zijn dus in Loki te zoeken. Zie `features/web-application-firewall.md` voor wat er in die log staat en wat je eraan kunt doen.
