# Bijdragen aan ZAD

Bijdragen zijn welkom. ZAD is open source onder de EUPL-1.2 en verwelkomt ideeën, bug reports en verbeteringen.

## Begin met een issue

Open eerst een [issue](https://github.com/RijksICTGilde/RIG-Cluster/issues), ook voor een
bug. Maak pas een pull request als we in dat issue hebben afgesproken dat de wijziging past:
dan weet je dat je werk ergens naartoe gaat. Een PR verwijst naar zijn issue.

Het team werkt zelf ook met issues als kaartjes op het ZAD-projectbord, dus je issue komt in
dezelfde lijst terecht als ons eigen werk.

**Een kwetsbaarheid meld je niet in een issue.** Daarvoor staat de weg in
[SECURITY.md](SECURITY.md): per e-mail of vertrouwelijk via GitHub.

## De afspraken in deze repo

- [CLAUDE.md](CLAUDE.md) is de korte versie: code is Engels, prose is Nederlands met Engelse
  vaktermen, en de woordenlijst daarin zegt welke term we gebruiken. Uitleg blijft minimaal:
  commentaar zegt kort wat iets doet, de afweging hoort in het commitbericht of op de PR.
  Geen em dashes, nergens.
- [docs/development/README.md](docs/development/README.md) is het startpunt voor werken in de
  code: per subsysteem het contract en de stappen.
- [docs/development/coding-rules.md](docs/development/coding-rules.md) beschrijft de gates en
  hun ratchet-baselines. Een baseline kan alleen krimpen, dus bestaande overtredingen blijven
  staan en een nieuwe wordt geweigerd. Loop je daartegenaan, pas dan je eigen regels aan in
  plaats van de baseline.

## Lokaal toetsen

Vanuit `operations-manager/python`:

```bash
uv sync --all-groups
uv run ruff check . --fix
uv run ruff format .
task typecheck          # pyright, in batches
task test-changed       # de toetsen die bij jouw wijziging horen
```

Draai niet blind de hele suite: [docs/development/toetsen.md](docs/development/toetsen.md)
legt de lagen uit en wanneer welke laag aan de beurt is.

Een volledige sandbox (`task sandbox:setup`, zie
[docs/getting-started.md](docs/getting-started.md)) vraagt een AGE-sleutel van het team om de
TLS-certificaten te ontsleutelen, dus die kun je van buiten het team niet opzetten. Het team
toetst je bijdrage op zijn eigen sandbox.

## Juridisch

Door bij te dragen verklaar je dat je de rechten hebt op wat je inlevert, en dat je bijdrage
onder de licentie van dit project geleverd mag worden: de [EUPL-1.2](LICENSE).

## Gedragscode

Op dit project en iedereen die eraan meedoet is de [gedragscode](CODE_OF_CONDUCT.md) van
toepassing.
