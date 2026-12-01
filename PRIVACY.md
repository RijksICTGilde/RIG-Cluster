# Privacy

Als je ZAD gebruikt, leggen we gegevens vast, waaronder een aantal persoonsgegevens. Op deze pagina staat welke persoonsgegevens dat zijn, waarom we ze vastleggen en hoe lang we ze bewaren.

Dat doen we omdat de Algemene verordening gegevensbescherming (AVG) het vraagt. De AVG is de Europese wet die regelt hoe organisaties met persoonsgegevens omgaan. Een van de regels is dat je moet kunnen weten wat er over je wordt vastgelegd. Meer over de AVG lees je bij de [Autoriteit Persoonsgegevens](https://www.autoriteitpersoonsgegevens.nl/themas/basis-avg/avg-algemeen).

## Wat we vastleggen

| Wat | Waarom | Hoe lang |
|---|---|---|
| Je e-mailadres, naam en organisatie, uit SSO Rijk | Om je te laten inloggen en je rechten te bepalen | Zolang je een account hebt |
| Bij een lokaal account in Keycloak, zonder SSO Rijk: je e-mailadres, naam, wachtwoord (als hash, niet het wachtwoord zelf) en je OTP-sleutel | Om je te laten inloggen | Zolang je een account hebt |
| Wanneer je inlogt en uitlogt | Beveiliging | 90 dagen |
| Wat je in ZAD wijzigt, en wat je probeert te doen maar niet mag (audit log), met je e-mailadres en IP-adres | Verantwoording en beveiliging | Na 90 dagen halen we je e-mailadres en IP-adres weg. Na 1 jaar verwijderen we de hele regel |
| Je sessie | Zodat je ingelogd blijft | Maximaal 12 uur |
| Welke taken je hebt gestart | Overzicht en foutzoeken | 90 dagen |
| Logregels met je e-mailadres en IP-adres | Beheer en foutzoeken | Een half jaar, bij ODCN |
| Je e-mailadres en rol in een project, en wie een wijziging aan een project deed | Projecten staan in Git: daar is terug te zien wie wat heeft veranderd | Permanent, in de Git-historie |
| Back-ups van de platformdatabase, met daarin je account | Herstel na een storing | Tot 6 maanden terug te zetten, na uiterlijk 13 maanden verwijderd |

## Met wie we je gegevens delen

We verkopen je gegevens niet en delen ze met niemand buiten het ZAD-team, behalve in deze twee gevallen:

- **Misbruik.** Gebruik je ZAD op een manier die het platform, andere gebruikers of hun applicaties schaadt, dan kunnen we de gegevens die daarvoor nodig zijn delen met je eigen organisatie en met wie het incident moet afhandelen.
- **Wettelijke verplichting.** Moeten we volgens de wet gegevens verstrekken, bijvoorbeeld aan de politie of de Autoriteit Persoonsgegevens, dan doen we dat. We geven dan niet meer dan gevraagd wordt.

ZAD draait bij ODCN en je logt in via SSO Rijk. Zij verwerken gegevens in onze opdracht, zoals de logregels hierboven, en gebruiken die niet voor iets anders. Binnen ZAD zien de andere leden van een project je e-mailadres en je rol in dat project.

## Cookies

ZAD gebruikt alleen cookies die nodig zijn om het portaal te laten werken. We gebruiken geen tracking of analytics.

| Cookie | Waarvoor | Hoe lang |
|---|---|---|
| `session` | Houdt je ingelogd. De cookie bevat alleen een nummer; je gegevens staan bij ons | 8 uur |
| `csrf_token` | Beschermt formulieren tegen misbruik vanaf een andere website | Tot je je browser sluit |
| `zad_scheme` | Onthoudt je keuze voor een lichte of donkere weergave. Alleen als je die keuze maakt | 1 jaar |
| Cookies van de inlogpagina (Keycloak) | Om in te loggen via SSO Rijk | Maximaal 12 uur |

Gebruikt je applicatie de inlogmuur van ZAD, dan zet ZAD op het domein van je applicatie ook een cookie om bezoekers ingelogd te houden. Die cookie is maximaal 10 uur geldig.

## Bouw je zelf een applicatie op ZAD?

Je bent zelf verantwoordelijk voor de persoonsgegevens in je applicatie, en voor een goede invulling van de AVG: grondslag, bewaartermijnen, beveiliging, de rechten van betrokkenen en het melden van datalekken. Overleg daarover met de privacy officer of FG van je eigen organisatie.

Dat geldt ook voor de accounts in de Keycloak-realm van je project, zoals accounts die via een uitnodiging zijn aangemaakt. ZAD bewaart ze voor je, maar het project bepaalt wie een account krijgt en wanneer het weg moet.

Heb je voor je deployment back-ups ingesteld, dan bewaart ZAD die automatisch tot 12 maanden. Back-ups die je zelf met de hand maakt, blijven staan tot je ze verwijdert. Moet je gegevens eerder wissen, houd daar dan rekening mee in je back-up schema, verwijder handmatige back-ups zelf, of neem contact met ons op.

## Vragen

Heb je vragen over je gegevens, wil je ze inzien of wil je dat we ze verwijderen? Mail naar [robbert.uittenbroek@rijksoverheid.nl](mailto:robbert.uittenbroek@rijksoverheid.nl).
