# De mailketen van Keycloak

Keycloak verstuurt post: bevestigingsmail voor een e-mailadres, "wachtwoord vergeten", de
berichten die bij het koppelen van een SSO-account horen, en de code en link van de
storingsstand (`features/sso-rijk-uitwijk.md`, met eigen sjablonen onder
`images/keycloak-zad/theme/nl-design-system/email/`). Dit document beschrijft hoe die
post het platform verlaat, waarom er in **geen enkele realm een wachtwoord of een bestemming
staat**, wat een projectbeheerder daarmee wel en niet kan, en wat er bij een rotatie gebeurt.

Voor de post die ZAD zelf verstuurt (uitnodigingen, meldingen) en voor de mailrelay als
dienst voor projecten: `features/send-email.md`.

## De opzet

```
Keycloak rendert het bericht (sjablonen en thema blijven van Keycloak)
   |
onze verzender  ->  negeert de smtpServer van de realm, verbindt met de relay
   |               op gegevens uit de omgeving van de POD
mailrelay (Stalwart)  ->  zet de From: vast, herschrijft de envelope, telt het budget
   |
upstream (sandbox: de Mailpit-sink)
```

Het middelste blok is het verschil met een standaard Keycloak. Normaal draagt **elke realm**
zijn eigen `smtpServer`-map met host, gebruiker en wachtwoord; Keycloak heeft geen
serverbrede SMTP-instelling. Op dit platform is die map vervangen door een eigen
`EmailSenderProvider` (`images/keycloak-zad/extensions/relay-email-sender/`) die de relay, de
inloggegevens en het afzenderadres uit de **omgeving van de pod** leest en de map van de
realm volledig negeert.

## Waarom er geen wachtwoord in een realm staat

Dit is de kern, en het is een gemeten en niet een bedachte reden.

Een projectbeheerder heeft `manage-realm` op zijn eigen realm en kan daarmee in de
beheerconsole de `smtpServer` bewerken. Zet hij `host` op een luisteraar die hij zelf
beheert, dan verstuurt Keycloak de volgende bevestigingsmail daarheen - **inclusief de
AUTH-uitwisseling**, dus inclusief het wachtwoord dat in die map staat. Bij een gedeeld
platformaccount is dat het wachtwoord waarmee al het verkeer van heel Keycloak vertrekt.

Een verwijzing in plaats van een wachtwoord (`${vault.smtp-password}`) helpt niet: Keycloak
lost die pas op bij het VERSTUREN, dus de luisteraar krijgt de opgeloste waarde. Dat is
gemeten, met de aanval erbij, in `docs/rc158-emailsender-spi-meting.md`:

```
!!! AUTH LOGIN WACHTWOORD (b64): SEVULUdFSEVJTS1WQU4tSEVULVBMQVRGT1JN -> 'HET-GEHEIM-VAN-HET-PLATFORM'
```

Met de eigen verzender aan, dezelfde realm en dezelfde luisteraar, bevat de volledige log van
die luisteraar één regel: zijn eigen startregel.

De verdediging is dus niet "de projectbeheerder mag dat veld niet bewerken" maar **"dat veld
leidt nergens heen"**. Dat scheelt een hele klasse: elke rolgrendel die het schrijven van
realminstellingen weghoudt bij één drager van `manage-realm`, laat de volgende drager staan
- een groep, een samengestelde rol, een service-account, een uitnodiging. Die weg is vier
reviewrondes lang geprobeerd (RC-156) en steeds opnieuw omzeild.

`manage-realm` blijft daarom gewoon bij de projectbeheerder.

## Wat een projectbeheerder wel en niet kan

| Kan hij | Uitkomst |
|---|---|
| De `smtpServer` van zijn realm bewerken | Ja, maar het doet niets: de verzender leest die map niet. OPI veegt de verbindingsvelden er bij de volgende verwerking weer af. |
| De post naar een eigen luisteraar sturen | **Nee.** De bestemming staat in de omgeving van de pod. |
| Het relaywachtwoord lezen | **Nee.** Het staat in geen enkele realm, en ook niet in een vault die een realm kan aanwijzen. |
| Op **Test connection** klikken | Ja, en die knop **liegt** - zie hieronder. |
| `Reply-To:` op zijn realm zetten | Ja. Dat is het enige veld in die map dat echt van de realm is: de relay raakt `Reply-To:` niet aan, en de reconcile laat het staan. |

### De knop "Test connection" is misleidend

In de beheerconsole van een realm zit een knop **Test connection** bij de mailinstellingen
(`POST /admin/realms/{realm}/testSMTPConnection`). Gemeten in RC-158: die knop komt bij onze
verzender terecht, die de opgegeven configuratie net zo goed negeert, en antwoordt **HTTP
204**. De knop meldt dus SUCCES terwijl het testbericht via de relay ging en de opgegeven
host niets kreeg.

Dat is **geen gat** - er lekt niets en er gaat niets naar de opgegeven host - maar het liegt
tegen een tenantbeheerder die aan het uitzoeken is waarom zijn instellingen niets doen.

**De knop is niet verborgen, en dat is een keuze.** Hij zit in de beheerconsole van Keycloak
zelf; hem weghalen vraagt een eigen thema-override op de admin console, en dat is een tweede
stuk maatwerk tegen een console die bij elke upgrade verandert - meer risico dan de
verwarring waard is. Wat er in plaats daarvan is: deze regel, en het feit dat de hele
`smtpServer` van een realm bij elke verwerking wordt teruggezet naar één veld, zodat er weinig
te testen overblijft.

## Waarom er tóch één veld op elke realm staat

Elke door OPI beheerde realm krijgt een `smtpServer` met **precies één sleutel**:

```json
{"from": "noreply-rijksapp@rijksoverheid.nl"}
```

Geen host, geen gebruiker, geen wachtwoord.

Er is precies één plek waar Keycloak beslist vóórdat de verzender in beeld komt:
`IdpEmailVerificationAuthenticator` toetst `realm.getSmtpConfig().isEmpty()` en slaat zichzelf
dan over. Dat is de stap **"Verify existing account by Email"** in de
first-broker-login-flow: de stap die loopt als een gebrokerde gebruiker een e-mailadres
meebrengt dat al bij een lokaal account hoort. De grendel is `isEmpty()` en niet "is deze
configuratie bruikbaar", dus één sleutel is genoeg en de inhoud doet er niet toe (gemeten).

Op **26.8.1 is die grendel ongewijzigd**: `IdpEmailVerificationAuthenticator` toetst daar nog
steeds `realm.getSmtpConfig().isEmpty()` (gelezen in de bron van 26.8.1, RC-412). Die ene
sleutel blijft dus doen wat hij deed, en er verandert niets aan wat OPI op een realm schrijft.

Het is daarom de ene sleutel die **geen bestemming noemt**. Dat is niet cosmetisch:

> **Het faalt dicht, zolang geen enkele realm een `host` draagt.** Zou de eigen verzender ooit
> stil terugvallen op die van Keycloak - een upgrade is de realistische weg - dan kan die
> zonder host niets bezorgen. Hij faalt met `Please provide a valid address`, een zichtbare
> 500 en een `SEND_VERIFY_EMAIL_ERROR`, en er gaat niets uit. Met een host zou hij daarheen
> bezorgen.

Wat een tenant er alsnog in zet (`host`, `port`, `user`, `password`, `auth`, `ssl`,
`starttls`) wordt bij de volgende verwerking weggeveegd. **Dat is driftherstel en geen
verdediging** - de verdediging is dat de verzender de map niet leest. Een tenant kan die
velden een seconde later terugzetten, en het leidt nog steeds nergens heen.

Op een cluster **zonder** mailrelay wordt dit veld niet geschreven. Daar werkt de post toch
niet, en het weglaten doet iets nuttigs: dan slaat die ene authenticator zichzelf weer over
en krijgt een gebrokerde gebruiker het scherm "authenticate to link your account" in plaats
van een mislukte verzending.

## De startvlag, en waarom de jar in de image zit

De verzender wordt aangewezen met een startvlag op de Keycloak-pod:

```
--spi-email-sender-provider=zad-relay
```

Zonder die vlag verstuurt de standaardprovider, en die leest de `smtpServer` van de realm.
De vlag is dus wat een stille terugval onmogelijk maakt.

**Twee eigenschappen van die vlag, allebei gemeten:**

1. `--spi-emailSender-provider=` (camelCase) wordt **STIL genegeerd**. Keycloak start gewoon
   door, geeft geen waarschuwing, en de standaardprovider verstuurt. Er is geen enkel signaal
   op het cluster. De vorm is daarom aan twee kanten gepind: aan de Java-kant uit
   `EmailSenderSpi.getName()`, en aan de OPI-kant met een toets die het manifest naast de
   Java-bron legt (`tests/test_keycloak_relay_email_sender.py`).
2. Een provider-id dat **niet bestaat** laat Keycloak **weigeren** het image te bouwen:
   `kc.sh build` geeft exit 1 met "Failed to find provider ... for emailSender".

Die weigering geldt bij het bouwen, niet bij het starten: de pod start sinds RC-212 met
`--optimized` en komt op een provider-id dat niet bestaat gewoon op (gemeten). De canarie uit
RC-158 staat daarom in `images/keycloak-zad/Dockerfile` en zingt voor de uitrol. De jar zelf
zit in de image die de pod draait, gebouwd uit de bron in deze repo. Zie
`features/keycloak-eigen-image.md`.

**Bron en jar horen bij elkaar**, en dat gaat nu vanzelf: de imagebouw bouwt de jar uit de
bron ernaast, dus er is geen gebouwd artefact meer dat ervan kan afwijken.

## STARTTLS: platte AUTH binnen het cluster, en dat is een besluit

De submission-listener van de relay biedt **geen STARTTLS** aan (met `EHLO` nagemeten in
RC-158), dus de verbinding tussen Keycloak en de relay is platte AUTH binnen het cluster.

Dat is precies wat elk project vandaag ook doet met zijn `SMTP_HOST`/`SMTP_PORT`, dus het is
geen nieuwe blootstelling. In de provider staat STARTTLS **aan** als standaard; het uitzetten
is een letterlijke regel in het manifest, zodat de keuze zichtbaar is en niet stil.

Wat er níet is gedaan: `TRUST_ALL` laten staan "omdat er toch geen TLS is". Zo'n knop hangt
aan een omgevingsvariabele en reist mee naar een cluster waar TLS wel iets betekent.

**Vervolgpunt:** STARTTLS aanzetten op die listener helpt alle tenants tegelijk en is een
eigen taak. Zie `plans/mail-vervolgpunten.md`.

## Het account en het geheim

Er is **één account voor heel Keycloak**: `zad-keycloak`, naast `zad-platform` waarmee ZAD
zelf verstuurt. Twee accounts en niet één, want de twee versturen verschillende post - ZAD
schrijft aan de mensen van een project, Keycloak schrijft inlogpost aan wie er inlogt - en
met één account is een bounce op het ene niet te onderscheiden van een bounce op het andere.

Het wachtwoord komt uit de **bootstrap**, niet uit OPI. De regel die de twee gevallen uit
elkaar houdt:

> Een geheim dat een **derde partij** nodig heeft voordat OPI iets gedaan heeft, komt uit de
> bootstrap; een geheim dat **alleen OPI** gebruikt, genereert OPI zelf.

`zad-platform` wordt door niemand anders gelezen, dus OPI maakt dat wachtwoord zelf. Keycloak
kent OPI niet en hoort niet op OPI te wachten, dus dat wachtwoord moet kunnen bestaan zonder
dat OPI ooit gedraaid heeft.

De keten:

| Stap | Waar |
|---|---|
| 1. De generatie zet een willekeurig wachtwoord in het Secret | `infrastructure/bootstrap/infrastructure/secrets/templates/keycloak-mail-secret.yaml` |
| 2. De Keycloak-pod leest het als `ZAD_MAIL_RELAY_PASSWORD` | `secretKeyRef` in `.../keycloak/controller/base/deployment.yaml`, `optional: true` |
| 3. OPI leest hetzelfde Secret en zorgt dat de relay het account draagt | `MailManager.ensure_keycloak_account()`, fase 3b van het opstarten |
| 4. Het account krijgt zijn `From:` (het kale adres plus de weergavenaam) in het gegenereerde sieve-script | `MAIL_SENDER_ADDRESS_PREFIX` in `opi/connectors/mail.py` |

**`optional: true` op stap 2 is een afweging.** Zonder die vlag start Keycloak niet zolang het
Secret er niet is, en dan blokkeert een mailgeheim de hele identiteitsvoorziening van het
cluster. Mét de vlag start hij, logt de provider `geen bruikbare relayconfiguratie in de
omgeving`, en faalt elke verzending luid.

### Het afzenderadres

`noreply-rijksapp@<domein>`: het **kale basisadres** van het cluster, zonder eigen lokaal deel
en zonder plusdeel. Dat is het adres dat we overal willen, dus vertrekt inlogpost er ook onder,
en niet onder een eigen `noreply-inloggen@...` zoals tot RC-175. Het **domein** is dat van het
cluster en is niet instelbaar: envelope en `From:` moeten in één domein blijven of DMARC valt
om, want wij ondertekenen niet met DKIM.

Een plusdeel kan hier sowieso niet: `zad-keycloak` verstuurt voor alle realms tegelijk, dus er
is geen project om te noemen. Dat is precies de beperking die deze opzet zou beëindigen als er
ooit branding per realm gewenst is.

**Wat we hiermee opgeven, bewust.** `zad-platform` en `zad-keycloak` versturen nu onder
hetzelfde adres en verschillen alleen in weergavenaam, dus een bounce is niet meer te herleiden
tot inlogpost in plaats van portalpost. Dat is vandaag theoretisch - er is nog geen
bounce-postbus, een openstaand punt in `plans/mail-vervolgpunten.md` - en het is de prijs voor
één herkenbaar afzenderadres.

Dit adres staat op **drie plekken** die hetzelfde moeten noemen: de afzender die OPI voor
`zad-keycloak` op de relay zet (`MailManager.ensure_keycloak_account`), de
`ZAD_MAIL_RELAY_FROM` in de Keycloak-deployment, en de `smtpServer.from` die OPI op elke realm
schrijft. Beweegt er één niet mee, dan vertrekt post onder een ander adres dan een realm
claimt, en dat ziet niemand: de relay stelt de `From:` zelf vast en de realm liegt alleen in
zijn eigen configuratie. Daarom ligt het vast in een toets
(`test_de_drie_plekken_noemen_hetzelfde_afzenderadres`) en niet in zorgvuldigheid.

### De weergavenaam

`Gebruikerstoegang ZAD Applicaties` (RC-628). De naam in de `From:` beantwoordt de vraag **van
wie** een bericht komt; het onderwerp beantwoordt waar het over gaat. Deze naam herkennen
gebruikers van de inlogplek, en daarin staat geen domein: ons is `rijksapp.nl` en `rijksapps.nl`
is van ODC-Noord, dus een naam die naar het tweede verwijst leest als een andere afzender. Nu het
adres samenvalt met dat van de portal, is deze naam ook het enige dat inlogpost nog van portalpost
onderscheidt.

De naam staat op EEN plek, de default van `MAIL_KEYCLOAK_FROM_NAME` in `opi/core/config.py`. Geen
override per cluster: sandbox, staging en productie horen dezelfde afzender te tonen, en een
override is een tweede bron die kan afwijken. Een bestaand cluster krijgt de naam vanzelf bij de
eerste start van een nieuwe OPI, want `ensure_keycloak_account` draait bij elke start en
`set_sender` schrijft alleen bij een verschil.

Afgewezen, met de reden:

- **`Rijksapps`** - de naam tot RC-628. Leest als `rijksapps.nl`, het domein van ODC-Noord, en
  dus als een andere afzender dan wij.
- **`Keycloak`** - onze productnaam. Zegt een ontvanger niets en lekt onnodig welke techniek
  eronder ligt.
- **`Toegangsbeheer`** - beschrijft wat wij doen, in beheerdersjargon, niet wat de ontvanger
  herkent.

En de beperking die elke naamkeuze stuurt: dit is één account voor alle realms, dus de naam kan
nooit een project noemen. Zou dat ooit moeten, dan eindigt daarmee de eenaccountopzet.

### Rotatie: de volgorde, en wat er tussendoor faalt

Het geheim staat op één plek in git en wordt door twee partijen gelezen die het op
verschillende momenten oppikken.

1. **Het geheim verandert in git** en ArgoCD zet het in het cluster.
2. **OPI** zet het op de relay bij zijn volgende verwerking (of meteen bij een herstart).
3. **Keycloak** ziet het pas bij een **HERSTART**: het is een omgevingsvariabele, geen mount,
   dus de kubelet ververst hier niets.

Tussen 2 en 3 draagt de relay het nieuwe wachtwoord terwijl Keycloak nog het oude aanbiedt:
**inlogpost faalt op authenticatie** (535 bij de relay), er komt geen bevestigingsmail aan, en
Keycloak logt `SEND_VERIFY_EMAIL_ERROR`. Het inloggen zelf blijft werken.

**De volgorde die dat venster het kleinst maakt:**

```bash
# 1. het nieuwe geheim staat in het cluster (ArgoCD heeft gesynct)
# 2. OPI opnieuw laten starten, zodat de relay het nieuwe wachtwoord krijgt
kubectl -n rig-prd-operations rollout restart deployment/operations-manager
kubectl -n rig-prd-operations rollout status deployment/operations-manager
# 3. daarna pas Keycloak, zodat hij het nieuwe wachtwoord meteen goed aanbiedt
kubectl -n rig-system rollout restart deployment/keycloak
```

Andersom (eerst Keycloak) is het venster juist zo lang als het duurt voordat OPI weer draait.

## De taal: Nederlands, met Engels ernaast

Tot RC-175 kwam er **Engelse standaardtekst** uit Keycloak, ongeacht welk thema er geladen
was. De reden is prozaisch: internationalisatie stond nergens aan. De drie velden die dat
bepalen kwamen in de hele codebase niet voor, en zonder die velden rendert Keycloak zijn
ingebouwde Engelse berichten.

Elke blauwdruk zet ze nu:

```yaml
internationalizationEnabled: true
supportedLocales: ["nl", "en"]
defaultLocale: "nl"
```

Ze gaan mee in `_BLUEPRINT_REALM_FIELDS`, dus ze landen op de aanmaakweg **en** bij elke
verwerking - anders zou geen enkele bestaande realm ze ooit krijgen. De glob-toets die eist
dat elke blauwdruk elk gelezen realmveld noemt, leest diezelfde lijst, dus een nieuwe
blauwdruk die de taalvelden vergeet is rood in plaats van stil Engels.

Drie dingen om te weten:

- **Dit raakt meer dan de post.** Het **inlogscherm** van deze realms wordt er ook Nederlands
  van. Dat is gewenst, maar het is een zichtbare wijziging voor bestaande gebruikers en hoort
  geen verrassing te zijn.
- **De Nederlandse vertaling van Keycloak is onvolledig** - op het moment van schrijven 406
  regels tegen 534 Engelse - dus een enkele zin valt terug op het Engels. Dat is geen defect
  van ons. `en` blijft naast `nl` in `supportedLocales` staan, zodat een gebruiker kan
  omschakelen.
- **Een taal is pas beschikbaar als login-, account- EN emailthema hem ondersteunen.** Voor
  `nl` is dat het geval: Keycloak levert `messages_nl.properties` mee in zijn base/email-thema.

**`emailTheme`: `nl-design-system` op `rig-platform`, `keycloak` op een projectrealm.** Sinds
RC-496 heeft `nl-design-system` een mailthema, met precies een mail erin: de magic link van de
storingsstand (`features/sso-rijk-uitwijk.md`). Keycloak zoekt dat sjabloon in het mailthema van
de realm, dus `rig-platform` moet ernaar wijzen. Het thema erft van `base`, dus de mails van
Keycloak zelf houden hun teksten; het standaardthema `keycloak` voegt daar ook niets aan toe dan
zijn eigen themabeschrijving. Een projectrealm verstuurt die mail niet en blijft op `keycloak`.

Eigen mailsjablonen voor de rest van de post zijn nog steeds een eigen taak, met een echte
ontwerpvraag eronder - zie `plans/mail-vervolgpunten.md`. Met het MinBZK-thema dat er tot RC-424
stond kwam er kale Engelse tekst uit (waargenomen).

### Wanneer het landt

De relay krijgt de nieuwe afzender wanneer OPI zijn afzendertabel wegschrijft, dus bij een
start. Een realm krijgt de taalvelden en de nieuwe `smtpServer.from` bij zijn eerstvolgende
verwerking. Die twee lopen dus niet gelijk op, en in dat venster kan een realm een
`smtpServer.from` claimen die de relay nog niet kent. Dat is onschuldig - de relay bepaalt de
`From:` zelf en negeert de `smtpServer` van een realm volledig - maar wie de twee naast elkaar
leest ziet er anders een fout in.

## `verifyEmail`: wie wordt geraakt

`verifyEmail: true` staat op de blauwdrukken `sso-support` en `algoritmeregister`. Het veld
regelt of iemand die zijn adres WIJZIGT dat nieuwe adres moet bevestigen.

**Het regelt sinds RC-191 niet meer wie er bij AANMAAK moet bevestigen.** Dat besluit ligt in
`create_user()` en is voor elke realm gelijk: wie een e-mailadres meekrijgt komt binnen met
`emailVerified: false` en de required action `VERIFY_EMAIL`, ongeacht wat de blauwdruk zegt.

De reden dat het daar weg moest, is dat de blauwdruk er niet over gaat. Een `sso-only`-project
kreeg `verifyEmail: false` maar kan via `get_invite_auth_methods()` wel lokale invite-accounts
aanmaken, en op een cluster zonder mailrelay haalde de grendel hieronder het veld stil weg. In
beide gevallen kwam een uitgenodigde vooraf geverifieerd binnen zonder dat er ooit iets
bevestigd was.

**De blast radius:**

- **SSO-gebruikers niet.** Die komen via `trustEmail: True` op de identity providers al
  geverifieerd binnen.
- **Bestaande lokale gebruikers niet.** Die zijn bij aanmaak op geverifieerd gezet.
- **Wel geraakt:** elke nieuw aangemaakte gebruiker met een adres, en, via `verifyEmail`,
  iedereen die zijn adres wijzigt op een realm die verifieert.

**De uitzonderingen staan zichtbaar bij de aanroeper** en geven `skip_email_verification=True`
mee. Het zijn accounts van het platform zelf, met een adres dat geen postbus is:

- de realm-admins in de master-realm (`keycloak_manager.py`, `keycloak_setup.py`), met
  `{admin}@local.invalid` of `{username}@localhost`. Verificatie afdwingen zou elke
  projectbeheerder buiten zijn eigen realm sluiten.
- de sandbox-beheerder in de realm `operations-manager` (`setup_operations_realm`), met
  `admin@sandbox.rijksapp.dev`. Verificatie afdwingen zou hem op een verse sandbox bij de
  eerste login tegenhouden.

Dat het er precies deze zijn, meet
`tests/test_keycloak_master_admins_slaan_verificatie_over.py` als AST-sweep over alle
`create_user`-aanroepen in `opi/`.

Wat dat voor de uitnodigingsweg betekent staat in `features/invites.md`.

**Op een cluster zonder mailrelay betekent het ook: dat account komt er niet in.** Dat is de
prijs van de verhuizing en hij is bewust betaald. Clustertype
`local` is de vaste toestand zonder relay; `sandboxed-local` (Mailpit-sink) en productie
hebben er een. Wie een lokale invite-gebruiker moet binnenlaten op een cluster zonder post,
zet `emailVerified` met de hand in de beheerconsole.

**Ook met een relay kan dat account buiten blijven.** Een authorization wall weigert een
onbevestigd adres, dus zolang niemand de bevestiging aanklikt komt die gebruiker er niet in, en
op de `users:`-weg van een keycloak-template gaat er geen bevestigingsmail uit. Welke wegen
zo'n account aanmaken en hoe je het repareert: `docs/KNOWN-ISSUES.md`.

### De grendel: `verifyEmail` mag nooit voor de post uit lopen

Een realm die verifieert en niet kan mailen **sluit gebruikers die hun adres wijzigen buiten**:
die komen op `emailVerified: false` en wachten op een bericht dat niemand kan versturen.

OPI zet `verifyEmail` daarom alleen AAN als het **platform een relay heeft**
(`MAIL_RELAY_API_URL` gevuld). Heeft het die niet, dan blijft het veld uit, met een
waarschuwing in de log, en zet de eerstvolgende verwerking ná het instellen van de relay het
alsnog aan. **Uitzetten wordt nooit tegengehouden** - die richting haalt een blokkade juist
weg.

Dat is geen theoretische toestand: het is de vaste toestand van clustertype `local`, en het
was de toestand van **productie op 21 augustus 2026** tijdens de crashlus van de relay.

Wat de grendel **niet** doet: hij draait `verifyEmail` niet terug op een realm die al
verifieert wanneer de relay wegvalt. Dat zou bij elke storing heen en weer flapperen, en de
blauwdruk is de bron van waarheid over dat veld. Valt de relay langer uit, dan is het
zetten van `verifyEmail: false` in de blauwdruk de weg.

De maat is de RELAY en niet meer de `smtpServer` van de realm - die laatste zei daar ooit iets
over, maar draagt nu op elke realm hetzelfde minimale veld.

### Uitrol: eerst de Keycloak-pod, dan pas een projectverwerking

De grendel hierboven meet `MAIL_RELAY_API_URL`, en dat is de relay **zoals OPI hem ziet**. Die
variabele zegt niets over de vraag of de **Keycloak-pod** de nieuwe jar en de
`ZAD_MAIL_RELAY_*`-variabelen al draait. Dat zijn twee verschillende deployments in twee
verschillende namespaces die onafhankelijk van elkaar uitrollen.

Dat maakt een venster bij de eerste uitrol van deze taak. Op een cluster dat vandaag nog op
RC-156 staat, doet een verwerking in dat venster twee dingen tegelijk:

- `_apply_smtp_server` **veegt** de werkende `smtpServer` weg (`host`, `user` en het
  vaultwachtwoord uit RC-156), en
- `_apply_realm_fields` zet `verifyEmail` **aan**.

Draait de oude Keycloak-pod dan nog, dan is er op dat moment geen weg naar buiten: de oude
verzender heeft geen `host` meer en faalt met "Please provide a valid address"
(`SEND_VERIFY_EMAIL_ERROR`), terwijl de realm wel al verifieert.

**De volgorde die dat venster vermijdt:**

```bash
# 1. de manifesten staan in git en ArgoCD heeft gesynct
# 2. WACHT tot de Keycloak-pod met de nieuwe jar en de vlag echt draait
kubectl -n rig-system rollout status deployment/keycloak
kubectl -n rig-system get pods -l app=keycloak \
  -o jsonpath='{.items[*].spec.containers[0].args}' | tr ' ' '\n' | grep email-sender
# 3. pas daarna OPI met MAIL_RELAY_API_URL laten draaien / een projectverwerking laten lopen
```

Stap 2 is sterker dan hij lijkt: een provider-id dat Keycloak niet vindt laat de pod WEIGEREN
op te komen (gemeten als canarie in `docs/rc159-uitrolmeting.md`). Een pod die `Ready` is en
de vlag in zijn `args` draagt, heeft zijn verzender dus aantoonbaar geladen.

Wie de blast radius wil weten: **nieuwe lokale gebruikers** die in dat venster aangemaakt
worden krijgen geen bevestigingsmail. Ze staan op `emailVerified: false` met `VERIFY_EMAIL`,
net als buiten het venster, dus zodra de pod er is stuurt hun eerste login de mail alsnog.
Bestaande gebruikers en SSO-gebruikers merken er niets van.

Dit is een **uitrol**-volgorde en geen rotatie. De rotatievolgorde van het geheim staat
hierboven onder "Rotatie: de volgorde, en wat er tussendoor faalt".

## Het is een INTERNE SPI

Keycloak zegt dat zelf bij het opstarten:

```
KC-SERVICES0047: zad-relay (nl.minbzk.rig.keycloak.email.RelayEmailSenderProviderFactory)
  is implementing the internal SPI emailSender.
```

Een interne SPI mag zonder aankondiging veranderen. Bij de sprong naar 26.8.1 (RC-412) is dat
ook gebeurd, en wel aan de interface zelf:

- `EmailSenderProvider` heeft een verplichte `validate(Map<String, String> config)` gekregen.
  Keycloak roept die aan bij **elke** realm-create en -update die een `smtpServer` meestuurt
  (`SMTPUtil.checkSMTPConfiguration`). Onze verzender keurt alles goed, en dat is een
  beslissing: hij gebruikt geen enkel veld uit die map, en gooien zou elke realmwijziging van
  OPI laten falen op een configuratie die daarna toch genegeerd wordt.
- `EmailException(Exception)` bestaat niet meer; een `EmailException` draagt nu altijd een
  tekst, en die komt in de beheerconsole terecht. Daarom staat er geen host, adres of
  foutdetail in.
- Op de **standaardverzender** van 26.8.1 is `starttls` strenger: met STARTTLS aan in de
  realmconfig zet Keycloak ook `mail.smtp.starttls.required`, en dan weigert hij te versturen
  als de upgrade niet lukt. Ons pad raakt dat niet, want de verzender leest de realmconfig
  niet; `task test-keycloak-image` meet dat met `starttls: "true"` in de proefrealm.

De vier metingen uit `docs/rc158-emailsender-spi-meting.md` zijn sinds RC-412 een toets:
`operations-manager/python/tests/integration/test_keycloak_image_mail.py`, gedraaid door
`task test-keycloak-image` tegen twee SMTP-sinks op hetzelfde Docker-netwerk.

### De tegenproef, want een lege sink zegt niets

De toets bewijst dat de sink die de realm als `smtpServer.host` noemt leeg blijft. Dat is
alleen een bewijs als dezelfde opstelling met de standaardverzender ROOD wordt.
Draai die tegenproef met de hand, en verwacht dat de mailtoetsen dan ROOD worden:

```bash
# Dezelfde taak, maar met de standaardverzender. Zet tijdelijk deze args in de
# basisdeployment, draai `task test-keycloak-image`, en zet de regel daarna terug:
#   ["start", "--db=postgres", "--features=admin-api",
#    "--spi-theme-welcome-theme=nl-design-system", "--spi-email-sender--provider=default"]
```

Alleen de vlag uit de args halen is GEEN tegenproef: `kc.sh build` bakt `zad-relay` in de
image, dus zonder runtimevlag verstuurt nog steeds onze provider en blijft alles groen.
Daarom start de tegenproef zonder `--optimized`, zodat Keycloak opnieuw bouwt met
`default`. Gemeten op 26.8.1: `test_elke_provider_is_geregistreerd[emailSender-zad-relay]`
wordt rood, en het versturen faalt met een 500 omdat de standaardverzender met `starttls:
"true"` niet zonder TLS-upgrade verstuurt.

Zonder die tegenproef meet een lege sink net zo goed "er is helemaal niets verstuurd".

## Bounces verdwijnen stil

Mislukt een bezorging bij de upstream, dan weigert die ook het envelope-adres en gooit de
relay het bericht weg als dubbele bounce. **"Geen foutmelding" is dus geen bewijs van
aankomst**; kijk in de sink of in de postbus. Een bounce-postbus staat open in
`plans/mail-vervolgpunten.md`.

## Waar het staat

| Onderdeel | Pad |
|---|---|
| De verzender (Java) | `images/keycloak-zad/extensions/relay-email-sender/` |
| De jar in de pod | `images/keycloak-zad/`, gebouwd uit de bron hierboven |
| De vlag en de omgevingsvariabelen | `infrastructure/.../keycloak/controller/base/deployment.yaml` |
| Het geheim | `infrastructure/.../secrets/templates/keycloak-mail-secret.yaml` |
| Het account op de relay | `MailManager.ensure_keycloak_account()` |
| De minimale `smtpServer` en `verifyEmail` | `KeycloakYamlHandler._apply_realm_self_service()` |
| Elke nieuwe gebruiker met een adres bevestigt het (de platformbeheerders uitgezonderd) | `KeycloakConnector.create_user()` |
| De meting waaruit dit alles volgt | `docs/rc158-emailsender-spi-meting.md` |
| De vier metingen als toets | `operations-manager/python/tests/integration/test_keycloak_image_mail.py` |
