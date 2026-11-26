# Deployment uitzetten

Een systeemdienst: deze staat altijd aan en is niet iets wat je aanvinkt. Elke deployment heeft de actie "Uitzetten" in zijn actiesblok.

## Wat doet het voor je?

- Zet een deployment bewust offline, bijvoorbeeld omdat er een security-probleem in zit
- Houdt hem offline: een nieuwe image, een heruitrol of een nieuwe uitrol zetten hem niet terug aan
- Legt de reden vast, met wie het deed en wanneer, zichtbaar op de deploymentpagina
- Laat bezoekers een pagina zien die zegt dat de applicatie uit staat, in plaats van een foutmelding van de router

## Wat gebeurt er precies?

Alle componenten van de deployment gaan naar nul replicas. Databases, opslag, secrets, Keycloak en het webadres blijven staan, dus aanzetten geeft je dezelfde applicatie met dezelfde gegevens terug.

Zolang de deployment uit staat start er ook geen job, en wekken uit de slaapstand lukt niet: er is maar één weg terug, en dat is de knop "Aanzetten". Die knop heeft dezelfde rechten als uitzetten: iedereen die deployments mag wijzigen, kan beide.
