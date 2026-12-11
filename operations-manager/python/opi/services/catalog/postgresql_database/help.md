# PostgreSQL Database

Een PostgreSQL-database voor je project. Standaard krijg je een eigen database op de gedeelde databaseserver van het platform, inclusief gebruiker, wachtwoord en backups. Je hoeft zelf niets te installeren of te beheren.

## Wanneer gebruik je dit?

- Je applicatie bewaart gegevens in een relationele database
- Je wilt geen database in je eigen container draaien
- Je wilt dat er backups van je gegevens gemaakt worden

## Gedeeld of een eigen cluster?

Bij het toevoegen kies je bij **Soort database** tussen **Gedeelde database** (een database op de gedeelde server van het platform, de standaard) en **Eigen databasecluster** (een eigen PostgreSQL-cluster in de namespace van je project). Kies een eigen cluster als je extensies, een eigen image of SUPERUSER-rechten nodig hebt, of gescheiden wilt staan van andere projecten; het kost dan wel quotum van je tenant. In alle andere gevallen is gedeeld eenvoudiger en zuiniger. Dat is hetzelfde resultaat als de aparte service **Namespace PostgreSQL Database**.

De keuze ligt vast zodra de database er staat: overstappen tussen gedeeld en een eigen cluster is een migratie, geen bewerking. Bij een eigen cluster kies je ook de opslag; die kun je later alleen verhogen. Een eigen cluster draait op dit platform met een instance.

## Welke PostgreSQL-versie?

Bij het toevoegen kies je de versie: **17** of **18**. Bij een gedeelde database bepaalt dat
op welke gedeelde server je database komt; bij een eigen cluster het image van dat cluster.
Een nieuwe database krijgt de nieuwste versie die je clusters aanbieden. Daarna ligt de keuze
vast: datamigratie vereist dump en restore. Noemt je projectbestand zelf een `image`, dan
wint dat image. Zie `features/postgresql-versie-kiezen.md`.

## Wat wordt er ingesteld?

Er worden een database, een gebruiker en een wachtwoord aangemaakt. Je component krijgt onder meer **DATABASE_SERVER_HOST**, **DATABASE_SERVER_PORT**, **DATABASE_SERVER_USER**, **DATABASE_PASSWORD** en **DATABASE_DB**. Er is ook een meelezende gebruiker (**DATABASE_SERVER_USER_RO**) voor rapportages of analyses.

Je kunt extra schema's binnen dezelfde database laten aanmaken. Bij het verwijderen van deze service wordt de database gemarkeerd voor uitgestelde verwijdering, zodat gegevens niet meteen weg zijn.

## Connectielimiet

De connectielimiet is het maximale aantal gelijktijdige verbindingen per databasegebruiker van een deployment, standaard 20. Je stelt hem in voor het hele project en kunt hem per deployment overschrijven. Heeft een deployment meerdere databases, dan delen die samen deze limiet. De meelezende gebruiker krijgt dezelfde waarde. Een hogere waarde gaat ten koste van de ruimte die andere projecten op de gedeelde databaseserver hebben, dus kies niet hoger dan je applicatie echt nodig heeft.
