# Hoge beschikbaarheid

Draai een component in meer dan een instantie, verdeeld over de nodes van het cluster. Gaat er dan een node onderhoud in, dan blijft de andere instantie je applicatie bedienen en merkt een bezoeker er niets van. Je zet het per deployment aan, dus meestal alleen op je productie-deployment.

## Wanneer gebruik je dit?

- Je applicatie moet ook tijdens clusteronderhoud bereikbaar blijven
- Een onderbreking van een paar minuten is voor jouw gebruikers niet acceptabel
- Je wilt dat een uitrol van een nieuwe versie geen gaatje geeft

Met een instantie is er bij onderhoud aan een node altijd een moment zonder applicatie: de vervangende pod start pas nadat de oude weg is, en duurt het ophalen van je image lang, dan duurt dat moment net zo lang.

## Wat moet je applicatie kunnen?

Twee instanties betekent dat je applicatie twee keer naast elkaar draait, op dezelfde database en dezelfde opslag. Dat vraagt drie dingen van je applicatie:

- **Geen sessies alleen in het geheugen.** Een bezoeker kan bij elk verzoek op de andere instantie landen. Zet sessies in een database of in Redis.
- **Geen interne planner die maar een keer mag lopen.** Een taak die elk uur start, loopt met twee instanties twee keer. Gebruik een slot in de database, of haal de taak uit de applicatie.
- **Geen staat op de schijf van de pod.** Wat de ene instantie wegschrijft, ziet de andere niet.

Een component met **permanente opslag** kan hier niet aan meedoen: een volume op dit platform hangt aan een pod en kan niet aan twee pods tegelijk. Zo'n component blijft op een instantie, ook met de schakelaar aan, en de kaart **Instanties** op de deploymentpagina zegt dat erbij. Zet je bij dat component zelf 2 neer, dan wordt het opslaan geweigerd met een melding die beide kanten noemt.

## Wat wordt er ingesteld?

Je zet in **Deployment bewerken** de schakelaar **Hoge beschikbaarheid** aan. Elk component van die deployment dat het kan draait dan twee instanties. Wil je een component anders, zet dan bij dat component **Aantal instanties** op 1 of 2: leeg volgt de schakelaar, een waarde wint. Op 2 gebeurt er dit:

- de deployment draait twee pods in plaats van een;
- de pods worden over verschillende nodes verdeeld, zodat onderhoud aan een node er maar een raakt;
- bij een uitrol komt er eerst een pod bij en gaat er pas daarna een weg, dus er draaien altijd minstens twee;
- er komt een PodDisruptionBudget, zodat het cluster er bij onderhoud maar een tegelijk weghaalt.

**Let op het geheugen en de CPU.** Twee instanties kosten twee keer de requests en limits van het component, inclusief zijn sidecars (de firewall, de inlogmuur). Tijdens een uitrol komt daar tijdelijk nog een pod bij. Past dat niet binnen het quotum van je tenant, dan blijft de eerste instantie draaien en meldt ZAD dat het quotum vol is.
