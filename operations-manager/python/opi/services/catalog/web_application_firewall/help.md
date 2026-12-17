# Web Application Firewall

Zet een filter voor je component. Elk verzoek van buiten gaat eerst door nginx met ModSecurity en de OWASP Core Rule Set (CRS), en komt pas bij je applicatie als het door die regels heen komt. Je applicatie hoeft er zelf niets voor te doen.

## Wanneer gebruik je dit?

- Je component staat op internet en krijgt daar scans en aanvalspogingen op
- Je wilt dat pogingen om `.env`, `.git/config`, SQL-injectie of cross-site scripting te misbruiken worden geweerd voordat ze je applicatie raken
- Je wilt een bezoeker die honderden verzoeken per seconde doet afremmen

## Wat wordt er ingesteld?

Je pod krijgt een extra container die vooraan staat. Staat er ook een authorization wall op dit component, dan komt de firewall daarvoor: een aanvalsverzoek wordt geweerd voordat het bij het inloggen is.

Drie instellingen, per component:

- **Modus.** `block` (standaard) antwoordt op een treffer met een 403. `detect` logt de treffer en laat het verzoek door. Weigert de firewall legitiem verkeer, zet dan het regelnummer uit de log bij de uitgezette regels, of zet tijdelijk `detect` aan om eerst te zien wat er op je eigen verkeer valt.
- **Uitgezette regels.** Regelnummers die voor dit component niet gelden, gescheiden door komma's of spaties. Elke treffer noemt zijn nummer in de log, dus een false positive los je op door dat nummer hier te zetten. Alleen nummers in de CRS-reeks (900000 tot en met 999999) en de verzoeklimieten van het image (200000 tot en met 200099). De blokkeringsregels (zoals 949110) kun je niet uitzetten; zet de regel uit die de treffer gaf.
- **Verzoeken per seconde.** Hoeveel verzoeken een bezoeker per seconde mag doen, geteld per IP-adres. Kies 0 (geen begrenzing), 20 (standaard), 50 of 100. Verkeer van andere componenten en de controles van Kubernetes tellen niet mee: die komen niet via de router binnen.

## Waar je op moet letten

- **`tls: passthrough` kan niet.** De firewall moet het verzoek kunnen lezen. Het standaardcertificaat of een eigen certificaat (`provided`) werkt wel.
- **De poort van je component verschuift.** Andere componenten bereiken dit component op de poort die de portal laat zien. De rechten tussen componenten gaan vanzelf mee.
- **Geblokkeerde verzoeken staan in de log van de container `web-application-firewall`.**
