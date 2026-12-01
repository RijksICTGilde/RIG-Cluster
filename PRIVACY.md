# Privacy

Als je ZAD gebruikt, leggen we een aantal persoonsgegevens over je vast. Op deze pagina staat welke, waarom, en hoe lang we ze bewaren.

## Wat we vastleggen

| Wat | Waarom | Hoe lang |
|---|---|---|
| Je e-mailadres, naam en organisatie, uit SSO Rijk | Om je te laten inloggen en je rechten te bepalen | Zolang je een account hebt |
| Wanneer je inlogt en uitlogt | Beveiliging | 90 dagen |
| Wat je in ZAD doet (audit log): wat je wijzigt, en wat je probeert te doen maar niet mag. Met je e-mailadres en IP-adres | Verantwoording en beveiliging | 90 dagen |
| Dezelfde regels uit het audit log, zonder je e-mailadres en IP-adres | Verantwoording | 1 jaar, daarna verwijderd |
| Je sessie | Zodat je ingelogd blijft | Maximaal 12 uur |
| Welke taken je hebt gestart | Overzicht en foutzoeken | 90 dagen |
| Logregels met je e-mailadres en IP-adres | Beheer en foutzoeken | Een half jaar, bij ODCN |
| Je e-mailadres en rol in een project, en wie een wijziging aan een project deed | Projecten staan in Git: daar is terug te zien wie wat heeft veranderd | Permanent, in de Git-historie |
| Back-ups van de platformdatabase, met daarin je account | Herstel na een storing | Tot 6 maanden terug te zetten, na uiterlijk 13 maanden verwijderd |

## Cookies

ZAD gebruikt alleen cookies die nodig zijn om het portaal te laten werken. We gebruiken geen tracking of analytics.

| Cookie | Waarvoor | Hoe lang |
|---|---|---|
| `session` | Houdt je ingelogd. Het cookie bevat alleen een nummer; je gegevens staan bij ons | 8 uur |
| `csrf_token` | Beschermt formulieren tegen misbruik vanaf een andere website | Tot je je browser sluit |
| `zad_scheme` | Onthoudt je keuze voor een lichte of donkere weergave. Alleen als je die keuze maakt | 1 jaar |
| Cookies van de inlogpagina (Keycloak) | Om in te loggen via SSO Rijk | Maximaal 12 uur |

Gebruikt je applicatie de inlogmuur van ZAD, dan zet ZAD op het domein van je applicatie ook een cookie om bezoekers ingelogd te houden. Dat cookie is maximaal 10 uur geldig.

## Bouw je zelf een applicatie op ZAD?

Dan ben je zelf verantwoordelijk voor de persoonsgegevens in je applicatie, en voor een goede invulling van de AVG: grondslag, bewaartermijnen, beveiliging, de rechten van betrokkenen en het melden van datalekken. Overleg daarover met de privacy officer of FG van je eigen organisatie.

Heb je voor je deployment back-ups ingesteld, dan bewaart ZAD die automatisch tot 12 maanden. Back-ups die je zelf met de hand maakt, blijven staan tot je ze verwijdert. Moet je gegevens eerder wissen, houd daar dan rekening mee in je back-upschema, verwijder handmatige back-ups zelf, of neem contact met ons op.

## Vragen

Wil je weten welke gegevens we van je hebben, of wil je ze laten verwijderen? Mail naar [robbert.uittenbroek@rijksoverheid.nl](mailto:robbert.uittenbroek@rijksoverheid.nl).