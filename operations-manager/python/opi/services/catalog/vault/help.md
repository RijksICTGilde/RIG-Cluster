# Vault

Een kluis voor je project, waarin je team externe API-keys en andere secrets bewaart. Je beheert ze in de vault-webpagina; ZAD regelt alleen wie erbij mag. Dit is geen vervanging van omgevingsvariabelen; die blijven precies hetzelfde.

## Wanneer gebruik je dit?

- Je hebt een API-key die je team nodig heeft
- Je wilt een wachtwoord uit chat en spreadsheets halen
- Je applicatie leest een secret dat niet in een omgevingsvariabele thuishoort

## Wie mag wat

De vault volgt de rollen van je project.

- **Viewer**: ziet sleutelnamen, niet de waarden
- **Ontwikkelaar** en **ops**: lezen en schrijven waarden
- **Admin**: ziet namen, geen waarden. Gebruikersbeheer doe je in ZAD
- **Service accounts**: geen toegang

Wie uit het projectbestand gaat, verliest de toegang na een uur (zo lang duurt een sessie).

## Zo kom je erbij

Op de projectpagina staat de knop "Vault openen". Je logt in met hetzelfde account als in ZAD, en daarna sta je meteen in de kluis van je project: geen inlogscherm, geen keuze en geen pad om te typen. Je ziet alleen je eigen project. Een werkdag lang hoef je niet opnieuw in te loggen.

## Je applicatie laten lezen

In je projectmap staan twee soorten secrets, allebei door het platform klaargezet:

- **alle-deployments**: de sleutels die elke deployment krijgt
- **de naam van een deployment** (bijvoorbeeld `productie`): de sleutels die alleen die deployment krijgt

Open een secret, voeg een regel toe (`API_KEY` met de waarde erachter) en sla op. Je hoeft geen pad te typen, en je geeft in ZAD niets op. Staat dezelfde sleutel in beide secrets, dan wint die van de deployment.

Vink de vault aan bij de componenten die de sleutels nodig hebben. Standaard staat hij uit, dus een component dat er niets mee doet, kan er ook niet bij.

Elke sleutel wordt een apart bestand onder `/run/secrets/`, alleen-lezen, in het geheugen. `STRIPE_KEY` wordt `/run/secrets/STRIPE_KEY`. Dat is hetzelfde pad als Docker en Compose voor secrets gebruiken, dus een applicatie die het lokaal zo leest, hoeft niets te veranderen. De map staat ook in de omgevingsvariabele `VAULT_SECRETS_DIR`.

Een sleutelnaam schrijf je als een omgevingsvariabele in hoofdletters: `STRIPE_KEY`, `TLS_CERT`. Een naam met een spatie of een schuine streep kan geen bestandsnaam zijn; die slaat de pod over en meldt dat in zijn log. Een waarde met meerdere regels, zoals een certificaat, kan gewoon: het is een bestand. Wijs het aan met bijvoorbeeld `SSL_CERT_FILE=/run/secrets/TLS_CERT`.

Wijzig je een waarde in de vault, dan leest je applicatie hem pas na een herstart of een nieuwe uitrol: de pod haalt de sleutels één keer op, bij het starten.

Pods halen de sleutels zelf op bij het starten. Is de vault even niet bereikbaar, dan wacht de pod en probeert het opnieuw; hij gaat niet stuk, en de vorige versie van je applicatie blijft draaien. Een secret dat nog niet bestaat levert simpelweg geen sleutels op.

## Wat wordt er ingesteld?

Je project krijgt een eigen kluis in de vault met de twee soorten secrets erin, en elke rol een eigen set rechten. De aangevinkte componenten krijgen een init-container die de sleutels ophaalt. Een pod leest alleen `alle-deployments` en het secret van zijn eigen deployment, en niets van een andere deployment.

Verwijder je het project, eerst export naar de back-upbestemming, daarna wissen. De export gebeurt niet vanzelf; vraag een beheerder als je het eerder weg wilt.
