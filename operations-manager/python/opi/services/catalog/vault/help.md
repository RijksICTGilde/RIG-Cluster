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

Op de projectpagina staat een knop naar je project-vault. Je logt in met hetzelfde account als in ZAD. Je ziet alleen het pad van je eigen project.

## Je applicatie laten lezen

Per deployment zeg je welke sleutels de pods als bestand lezen. Doen op de projectpagina met "Sleutels uit de vault".

Vink daarna de vault aan bij de componenten die die sleutels nodig hebben. Standaard staat hij uit, dus een component dat er niets mee doet, kan er ook niet bij.

Elke sleutel wordt een apart bestand onder `/run/secrets/`, alleen-lezen, in het geheugen. `STRIPE_KEY` wordt `/run/secrets/STRIPE_KEY`. Dat is hetzelfde pad als Docker en Compose voor secrets gebruiken, dus een applicatie die het lokaal zo leest, hoeft niets te veranderen. De map staat ook in de omgevingsvariabele `VAULT_SECRETS_DIR`.

Een sleutelnaam schrijf je als een omgevingsvariabele in hoofdletters: `STRIPE_KEY`, `TLS_CERT`. Een waarde met meerdere regels, zoals een certificaat, kan gewoon: het is een bestand. Wijs het aan met bijvoorbeeld `SSL_CERT_FILE=/run/secrets/TLS_CERT`.

Wijzig je een waarde in de vault, dan leest je applicatie hem pas na een herstart of een nieuwe uitrol: de pod haalt de sleutels één keer op, bij het starten.

Zet de waarde in een veld `value`: dat is de afspraak. Andere velden mag je ernaast zetten, maar ontbreekt `value`, dan weet het platform niet wat het bestand moet worden en meldt de pod dat.

Een sleutel die je in ZAD opgeeft, staat meteen klaar in de vault, met een veld `zad-nog-in-te-vullen` in plaats van een waarde. Je hoeft dus geen pad te typen: open hem en zet je waarde in een veld `value`.

Pods halen de sleutels zelf op bij het starten. Is de vault even niet bereikbaar, dan wacht de pod en probeert het opnieuw; hij gaat niet stuk, en de vorige versie van je applicatie blijft draaien. Staat een sleutel niet in de vault, of mag de pod hem niet lezen, dan meldt de pod dat met de naam van de sleutel en start hij niet: zet de sleutel dus eerst in de vault.

## Wat wordt er ingesteld?

Je project krijgt een eigen pad in de vault, en elke rol een eigen set rechten. Noem je sleutels op een deployment, dan krijgen de aangevinkte componenten een init-container die ze ophaalt.

Verwijder je het project, eerst export naar de back-upbestemming, daarna wissen. De export gebeurt niet vanzelf; vraag een beheerder als je het eerder weg wilt.
