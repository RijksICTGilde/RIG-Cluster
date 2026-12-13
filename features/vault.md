# Vault per project (vault)

Een project zet de dienst `vault` aan en krijgt een eigen kluis in OpenBao: een plek waar
het team zelf secrets bewaart, terugvindt en met elkaar deelt. Externe API-keys,
wachtwoorden van andere partijen, waarden die nergens in een repository horen.

**ZAD regelt wie erbij mag en zet de secrets klaar, niet wat erin staat.** OPI schrijft de
policies, de identity groups, de entities en de login-roles, en maakt per project twee
soorten LEGE secrets aan. Het geeft nooit een waarde door aan iets anders. Een
uitzondering, en die staat verderop: het verwijderen van een project.

Dit is **geen vervanging van de omgevingsvariabelen** van een component. Die blijven
precies zoals ze waren; de vault staat ernaast.

Het beheer van het component zelf (zelf-initialisatie, seal, snapshots, de login van OPI)
staat in `docs/operations/openbao.md`.

**Waarom OpenBao en niet HashiCorp Vault.** HashiCorp heeft Vault in augustus 2023 van de
MPL 2.0 naar de Business Source License (BSL 1.1) gezet. Die is geen open source meer, en
verbiedt een product dat concurreert met de betaalde diensten van HashiCorp; elk project
een eigen vault als dienst aanbieden zit daar op zijn minst dichtbij. Dat past niet bij
"open, tenzij". OpenBao is de fork van Vault 1.14 onder de Linux Foundation, onder MPL 2.0,
met dezelfde API, dezelfde UI en een CLI die `bao` heet in plaats van `vault`. Clients en
SDK's voor Vault werken ertegen, dus een app die Vault verwacht merkt het verschil niet.
Daarom heet de dienst in ZAD gewoon "Vault".

## Twee wegen naar binnen, en ze zijn met opzet verschillend

### Mensen: de OpenBao-UI achter een Authorization Wall, met een inlogstap ervoor

Op de projectpagina staat de knop "Vault openen". Die gaat naar de **inlogstap**
(`/zad/vault/<project>`), en wie daarop klikt staat daarna in de vault van zijn project: hij
ziet `alle-deployments` en het secret van elke deployment, en hoeft geen inlogmethode te
kiezen, geen pad te typen en geen namespace op te geven. Heeft hij nog geen sessie, dan komt
Keycloak ertussen en niets anders.

Hoe dat werkt, van buiten naar binnen:

1. Voor OpenBao staat een wall (oauth2-proxy) als eigen Deployment. Elke gebruiker van het
   realm waar ZAD zelf op inlogt mag langs die wall; wat iemand ziet, bepalen de policies.
   De wall draagt `--skip-provider-button=true`, dus zonder sessie gaat de bezoeker meteen
   door naar Keycloak in plaats van naar een tussenscherm.
2. De wall stuurt het id-token van Keycloak als `Authorization: Bearer` naar zijn upstream.
   Een token dat een client zelf meestuurt komt er niet langs: de wall zet die header met
   `preserveRequestValue: false`, dus de waarde van de client wordt eerst weggegooid.
3. Drie soorten paden gaan bij de wall niet naar OpenBao maar naar de inlogstap
   (`images/zad-vault-login`): `/zad/vault/<project>`, `/ui/vault/auth` en de kale ingang.
   Die wisselt het id-token server-side bij OpenBao in op de jwt-rol van de wall, en antwoordt
   EEN pagina die het token neerzet waar de UI van OpenBao het bewaart en doorstuurt naar de
   namespace van het project. Het token staat dus alleen in de body van het antwoord aan de
   ingelogde bezoeker, nooit in een URL en nooit in een log.
   De kale ingang `/`, `/ui` en `/ui/` komt uit op `/zad/vault` zonder project, en dat geeft
   de uitlegpagina met de link naar ZAD in plaats van het inlogscherm van OpenBao (RC-580).
   Alles onder `/ui/` met iets erachter blijft naar OpenBao gaan, dus een lid dat al is
   ingelogd houdt zijn UI.
4. Die rol zit op **dezelfde** auth-mount als de interactieve OIDC-login, want de
   entity-alias van een lid hangt aan de accessor van die mount plus zijn e-mailadres. Zo
   dragen beide manieren van inloggen zijn groepspolicies, en is er geen tweede
   identity-opzet (gemeten op 2.7.2, 09-12-2026).

Het inlogscherm van OpenBao zelf komt hiermee niet meer in beeld. Dat is het hele punt: dat
scherm bood methodes die voor ZAD niet werken, en de enige andere manier om de UI een token
aan te reiken is een wrapped token in de URL (`?wrapped_token=`), wat een token in een
adresbalk en in een access-log betekent. Zie de meting in de PR van RC-557.

Inloggen gaat tegen **het realm waar ZAD zelf op inlogt**, hetzelfde account als waarmee
iemand in ZAD zit. Dat realm staat nergens als naam in de code of in een manifest: OPI leidt
het af uit zijn eigen `OIDC_DISCOVERY_URL` (vandaag het realm `operations-manager`), maakt
daar de twee clients aan, en schrijft de issuer in het Secret `openbao-wall-oidc`. Ontbreekt
die instelling, of noemt hij geen realm, dan weigert de verwerking van een vault-project met
die reden.

De inlogkaart en de foutpagina van de wall komen uit **hetzelfde sjabloon** als de
authorization wall van een project (`manifests/sidecar-authorization-wall.yaml.jinja`), maar
als gegenereerd bestand in de bootstrap (`wall-signin-configmap.yaml`), niet uit OPI. Zo
start de wall ook als OPI niet draait; `task render-vault-wall-signin` werkt het bestand bij
en een toets geeft rood bij een verschil. Zonder sessie zie je ze niet, want de wall stuurt
dan meteen door; na een fout of na het uitloggen wel.

Het Secret `openbao-wall-oidc` blijft wel van OPI: clients in Keycloak zijn het werk van OPI.
Dat is daarmee het enige dat de wall nog van OPI nodig heeft.

### Een werkdag binnen blijven

Het token van een mens krijgt de levensduur van het koekje van de wall (nu 10 uur,
`OPENBAO_HUMAN_TOKEN_TTL` naast `--cookie-expire`, met een toets die de twee aan elkaar
pint). Dat is geen luxe: de UI van OpenBao verlengt een token NIET na een paginalading
(gemeten op 2.7.2, RC-562 B4), dus een korter token zet een lid op een verlopen-banner
terwijl de wall hem gewoon doorlaat. Dat was precies de klacht die deze opzet weghaalt.

Verloopt het token toch, dan is de knop "Reauthenticate" van de UI genoeg: die navigeert
naar `/ui/vault/auth`, en dat pad gaat naar de inlogstap. Een inlogscherm komt er dus ook
dan niet aan te pas.

Een API of CLI van buiten het cluster is er niet. De ingress laat alleen de paden door die
de UI, de inlogstap en de wall nodig hebben.

### Een namespace per project

Elk project met de vault heeft zijn eigen **OpenBao-namespace**, `zad/<project>`, met daarin
zijn eigen KV-v2-mount `kv`. Dat is een echte grens en geen prefix: twee projecten wier naam
alleen in een scheidingsteken verschilt kunnen niet bij elkaar komen, een lege kluis bestaat
(de mount IS de map), en de UI opent meteen in het juiste project zonder dat iemand een
namespace typt. Namen van andere namespaces ziet een lid niet: het endpoint waar de
namespace-kiezer uit leest, filtert op de ACL van het token.

De **identity blijft in de root**: de entities, de groepen en de auth-mounts staan waar ze
stonden. Alleen de PADEN in de policies dragen `zad/<project>/` ervoor. Dat is niet een
keuze maar de enige vorm die werkt: de identity store van OpenBao is per namespace, dus een
groep IN een namespace kan geen entity uit de root als lid hebben (gemeten op 2.7.2,
RC-562 A3). Met de policy in de root houden OPI, de mensen en de pods allemaal hun ENE login.

De projecten hangen onder een ouder-namespace `zad/` en niet plat naast elkaar, omdat een
`+` in een policy-pad een wildcard is voor precies een segment. Alleen in die vorm dekt EEN
beheerpolicy van OPI alle projecten EN houdt hij `create` zonder `update` op de data; met
platte namen zou het enige dekkende pad `zad-*` zijn, en dat kan `kv/data` niet van
`sys/mounts` onderscheiden.

### Twee secrets per deployment, door OPI klaargezet

In de map van een project staan altijd, aangemaakt door OPI:

- `alle-deployments`: de key-values die elke deployment van het project krijgt;
- `<deployment>`: de key-values die alleen die ene deployment krijgt, één secret per
  deployment op dit cluster.

De gebruiker opent een secret, voegt een regel toe (`API_KEY` met de waarde erachter) en
slaat op. Geen pad typen, geen vaste veldnaam, en niets opgeven in ZAD. Staat dezelfde key
in beide secrets, dan wint die van de deployment.

De naam `alle-deployments` staat als constante in `opi/utils/naming.py`
(`SHARED_VAULT_SECRET_NAME`), op één plek, zodat hij te wijzigen is. Daar staat hij ook
omdat hij een **gereserveerde deploymentnaam** is: een deployment met die naam zou hetzelfde
pad opeisen, dus `RESERVED_DEPLOYMENT_NAMES` weigert hem, met dezelfde melding als
`project`.

OPI maakt die twee bij elke verwerking aan, **leeg** en met KV-v2 check-and-set op versie 0,
dus alleen als er nog niets staat. Een leeg secret (`data: {}`) wordt door OpenBao 2.7.2
aangenomen, is terug te lezen en staat in de lijst (gemeten 08-12-2026), dus er is geen
placeholder-veld nodig. Een lege MAP hoeft niet meer klaargezet te worden: de kv-mount in de
namespace van het project bestaat ook als er nog geen secret in staat, en de UI toont dan het
scherm met "Create secret".

Hier hoort `create` op `zad/+/kv/data/*` bij in de policy van OPI, en dat is `create` zonder
`update`. Dat is niet alleen netjes: een schrijfactie op een secret dat al bestaat is voor
OpenBao een UPDATE, dus de ACL weigert hem met een 403 (gemeten op 2.7.2, 08-12-2026). De
grens "OPI overschrijft nooit een waarde" wordt dus door de ACL afgedwongen, en de
check-and-set die OPI meestuurt is de tweede laag eronder.

Die policy wordt bij elke sync opnieuw toegepast door een eigen stap naast OpenBao, dus een
wijziging erin bereikt ook een cluster dat al geinitialiseerd was, zonder handwerk. Zie
`docs/operations/openbao.md`, "De instellingen bij elke sync".

### Pods: een init container die bestanden schrijft

Elk component dat de vault aanvinkt, krijgt een init container die:

1. inlogt met het projected service-account-token van de pod (audience uit de instellingen,
   standaard `openbao`), op de JWT-mount;
2. per secret opvraagt welke keys erin staan en elke key als bestand wegschrijft, eerst die
   van `alle-deployments` en daarna die van de eigen deployment, zodat een key die in beide
   staat de waarde van de deployment krijgt;
3. in een `emptyDir` met `medium: Memory`, dus in geheugen en nooit op een schijf;
4. waarna de applicatiecontainer die map **alleen-lezen** mount, op `/run/secrets`.

Geen sidecar per pod, geen waarden in een Kubernetes Secret, en geen waarde die door OPI
heen gaat.

Die `emptyDir` staat op `sizeLimit: 1Mi`, en dat is het plafond voor alles wat in de twee
secrets samen staat: daarboven zet de kubelet de pod eruit. Een grens op het AANTAL sleutels
is er niet.

**De namen komen uit `kv/subkeys`, niet uit de data.** Dat endpoint geeft de keys van een
secret met `null` als waarde, dus de init container kan de namen uitlezen zonder de waarden
door een parser te halen; daar hoort een eigen `read` op `kv/subkeys/...` bij in de
pod-policy. In het antwoord staat ook een metadata-blok met `"custom_metadata": null`, dus
alleen het blok `subkeys` wordt gelezen (gemeten op OpenBao 2.7.2, 08-12-2026, met de
rendering van het echte sjabloon tegen een echte OpenBao).

**Een keynaam moet een bestandsnaam kunnen zijn.** De gebruiker typt hem in de vault zelf,
dus de init container is de enige plek die hem kan weigeren: een naam met iets anders dan
letters, cijfers, `_`, `.` of `-`, of een naam die met `.` of `-` begint, wordt overgeslagen
met een regel in de log. Zo kan geen naam uit de map stappen of `kubernetes.io` raken.

### Een opgeslagen sleutel herstart de pods vanzelf

Een pod leest zijn sleutels bij het starten, dus een sleutel die daarna wordt opgeslagen zou
pas bij een volgende herstart aankomen. Daarom meldt OpenBao elke schrijfactie zelf: naast
het device dat naar de log schrijft staat een tweede audit device
(`audit "socket" "opi-events"` in `config.hcl`) dat zijn regels naar de
event-socket van OPI schrijft. OPI vertaalt zo'n regel en herstart wat hem raakt
(`features/inkomende-events.md`):

- een wijziging in `alle-deployments` raakt elke deployment van het project op dit cluster,
  en daarin alleen de componenten die de vault hebben aangevinkt;
- een wijziging in het secret van een deployment raakt alleen die deployment;
- meerdere wijzigingen kort achter elkaar worden samengevoegd tot EEN herstart, dus wie drie
  sleutels opslaat krijgt niet drie rollende uitrollen;
- een deployment met de markering `productie` blijft staan. Schrijven in de vault mag een
  developer op elke deployment, maar een productie-deployment herstarten is `ops` plus een
  step-up (`deployment.restart` in de rollenmatrix), en een automatische herstart zou die
  hogere actie aan de lagere rol geven. Op productie is de knop "Deployment herstarten" de weg.

Alleen het pad, de namespace en de operatie van een auditregel worden gebruikt. Een leesactie,
een mislukte schrijfactie en de schrijfacties van OPI zelf (dat zet de twee lege secrets klaar)
geven geen herstart. De handler staat in `opi/services/catalog/vault/events.py`.

**Een uitval van OPI blokkeert de vault niet.** OpenBao weigert een verzoek pas als GEEN
enkel audit device kan schrijven, en het stdout-device lukt altijd; een opslag kost dan
hooguit de `write_timeout` van het socket-device extra. Ook starten kan zonder OPI: het
socket-device staat op `skip_test`, zodat OpenBao bij het aanmaken geen proefregel naar OPI
stuurt (zonder die optie bleef de vault in standby tot OPI er was). Komt OPI terug, dan
verbindt het device bij de volgende regel vanzelf opnieuw. Wat in de tussentijd werd
opgeslagen, geeft geen herstart; de knop "Deployment herstarten" is wat je dan hebt.

De guard op die socket is een NetworkPolicy op OPI die alleen de pods van OpenBao toelaat: een
audit device heeft geen token om zich mee te legitimeren. Wie die poort bereikt, kan een
herstart laten gebeuren, nooit een schrijfactie.

### `/run/secrets`, net als bij Docker en Compose

`/run/secrets/<SLEUTEL>` is de plek waar Docker en Compose een secret neerzetten. Een
applicatie die lokaal met Compose-secrets draait, vindt zijn secrets in ZAD dus op precies
hetzelfde pad en hoeft niets te veranderen:

```yaml
# docker-compose.yaml, lokaal
services:
  app:
    secrets: [STRIPE_KEY]
secrets:
  STRIPE_KEY:
    file: ./stripe-key.txt
```

Daarnaast krijgt de applicatiecontainer **`VAULT_SECRETS_DIR=/run/secrets`**, zodat de map
ook uit de omgeving te lezen is en later kan verhuizen zonder dat een applicatie breekt. Die
variabele staat alleen bij een component dat de vault heeft aangevinkt. Het pad komt uit
één instelling (`OPENBAO_SECRETS_PATH`), en dat is ook wat de mount gebruikt.

Dat is de enige variabele die de dienst zet. `VAULT_ADDR`, `VAULT_TOKEN` en de andere namen
die een Vault- of OpenBao-client zelf leest, zet ZAD nooit: de applicatie praat niet met de
vault, ze leest bestanden.

Zet een component zelf een omgevingsvariabele met dezelfde naam, dan wint de dienst: de
variabelen van een dienst worden OVER die van het component heen gelegd
(`apply_manifest_contributions`). Dat is de bestaande regel voor elke dienst, en die is hier
niet veranderd.

**De map wordt als geheel gemount.** Tot RC-561 kreeg elke sleutel een eigen
`subPath`-mount, maar een `subPath` moet de naam noemen, en welke keys in de twee secrets
staan weet OPI niet: het leest de vault niet. Dus mount de applicatiecontainer de map zelf,
alleen-lezen.

Kubernetes zet het service-account-token van de pod op
`/var/run/secrets/kubernetes.io/serviceaccount`, en in de meeste images is `/var/run` een
symlink naar `/run`. Die mount is dus genest in onze mount, en de container runtime kan er
geen map voor aanmaken omdat onze mount alleen-lezen is: de pod kwam daardoor niet verder dan

```
error mounting ... to rootfs at "/var/run/secrets/kubernetes.io/serviceaccount":
create mountpoint ...: read-only file system
```

(gemeten op de sandbox, 08-12-2026, met het echte image van het proefproject). Daarom maakt
de init container `kubernetes.io/serviceaccount` in de map aan voordat de
applicatiecontainer start; die mount landt daar dan op, en het token is in de pod leesbaar
(ook gemeten). ZAD mount zelf nooit iets onder `/run/secrets/kubernetes.io`, en een key met de
naam `kubernetes.io` slaat de init container over.

**Een waarde met meerdere regels werkt gewoon**, want het is een bestand en geen
omgevingsvariabele. Een certificaat in de sleutel `TLS_CERT` wijs je zo aan:

```
SSL_CERT_FILE=/run/secrets/TLS_CERT
```

**Een gewijzigde waarde komt pas na een herstart in de pod.** De init container leest de
vault één keer, bij het starten. Verandert iemand een waarde in de vault, dan zien de
draaiende pods de oude waarde tot er een nieuwe uitrol of een herstart komt. "Project
verwerken" helpt daar niet bij: een verwerking rolt alleen uit als de manifests veranderen,
en een wijziging in de vault verandert ze niet. ZAD heeft daar nog geen knop voor; op een
sandbox gaat het met
`kubectl -n rig-<project> rollout restart deployment/<deployment>-<component>`.

**Wachten is normaal, falen is dat niet.** Is OpenBao even niet bereikbaar, of geeft het een
tijdelijke fout, dan wacht de init container met backoff en blijft hij draaien: de pod staat
op `Init:0/1` en niet in `CrashLoopBackOff`, en de draaiende versie van de applicatie merkt
er niets van. Alleen een definitief antwoord is een fout: geen recht, of een key waarvan de
waarde geen gewone tekenreeks is. Een secret dat nog niet bestaat is geen fout: dan zijn er
geen keys.

Daar hoort een generieke regel bij die met deze taak is toegevoegd: de opruimpas die een
kapot component uitzet (`/api/resources/{project}/sanitize`) telt een pod waarvan een init
container nog draait niet meer als reden om iets uit te zetten. Dat is dezelfde redenering
als bij een image die niet binnenkomt: uitzetten haalt juist de pod weg die het nog gaat
halen. Een init container in `CrashLoopBackOff` telt wel mee.

## Wie mag wat

De rechten volgen de bestaande rollen, op projectniveau:

| rol | project-vault |
|---|---|
| `viewer` | sleutelnamen en metadata, geen waarden |
| `developer` | lezen en schrijven |
| `ops` | lezen en schrijven (dekt `developer`) |
| `admin` | namen en metadata, geen waarden: admin is gebruikersbeheer, en dat gebeurt in ZAD |
| `developer-ci`, `ops-ci` | geen toegang |

**Er is geen tweede lijst.** De policies worden GEGENEREERD uit de grants op `vault.list`,
`vault.read` en `vault.write` in `opi/core/authz/rules.py`
(`opi/services/catalog/vault/policies.py`). De matrix op `/rollen` is dus ook voor de vault
de waarheid, en een gewijzigde grant verandert de policy bij de volgende verwerking.

De CI-rollen vallen eruit omdat elke grant `HUMAN_ONLY` draagt: een service account heeft
geen account in het realm waarmee mensen inloggen, en een policy voor een rol die er nooit
een kan hebben zou iets anders beweren.

Per rol staat er één policy (`zad-project-<project>-<rol>`) en één identity group met
dezelfde naam, gevuld met de entities van de mensen uit `users`. Een lid dat weggaat of een
andere rol krijgt, wordt bij de volgende verwerking bijgewerkt: de groepen worden VERVANGEN
door wat het projectbestand zegt, dus er blijft niets van een vorige ronde staan.

**Een teamwijziging komt niet meteen in de vault.** Het Team-modaal slaat alleen het
projectbestand op; de groepen volgen bij de eerstvolgende verwerking van het project, zoals
een verwerking die iemand zelf start met "Project verwerken" of een volgende wijziging die
wel verwerkt. Tot die ronde staat het nieuwe lid in `users` maar nog niet in zijn
identity group, en ziet het in de vault niets.

Dat is een bewuste grens en geen omissie. Verwerken is in de rollenmatrix
`project.refresh`: developer op een project zonder productie, ops met productie. Leden
beheren is `member.manage`, en dat is admin, een rol die het project leest en de toegang
regelt maar er niet op bouwt. Het teamformulier laten verwerken zou een admin een
projectbrede uitrol van productie geven die de matrix voor hem dichthoudt, en daarmee ook
het vrijgeven van een met `rollout=false` opgespaarde wijziging van iemand anders. Een op
leden begrensde verwerking onder `member.manage` zou dat oplossen, maar dat is een
ontwerpbesluit over de matrix en een tweede schrijfweg naast de verwerking.

De koppeling tussen een mens en zijn entity loopt over het **e-mailadres**. In het realm van
ZAD is dat adres de gebruikersnaam (de blauwdruk zet `${CLAIM.email}` als username), dus het
is uniek, en het is ook wat de wall gebruikt.

Een entity hoort bij een **persoon**, niet bij een project: `zad-<e-mailadres>`, en zit in
de groep van elk project waar dat lid in zit. Dat moet ook zo: een alias-naam is uniek per
auth-mount, dus een tweede entity met een alias op hetzelfde adres neemt die alias over en
laat de eerste zonder alias achter (gemeten op OpenBao 2.7.2). Een lid in twee projecten zag
dan in de vault van het andere project niets, zonder foutmelding. Bij het verwijderen van een
project gaan daarom de groepen en de policies weg, maar blijft de entity staan: die draagt
zelf geen policy.

Omdat die naam een padsegment bij OpenBao wordt, ligt de vorm van het adres vast in
`EMAIL_PATTERN` (het schema en het formulier gebruiken dezelfde constante): geen `/`, geen
`..`, geen `?`. Daaronder codeert de connector elk padsegment en weigert hij een pad met een
puntsegment, zodat geen enkele aanroeper met het token van OPI buiten zijn pad kan stappen.

Het token van een mens is **tien uur** geldig (`OPENBAO_HUMAN_TOKEN_TTL`, zie "Een werkdag
binnen blijven"), dat van een pod **een uur** (`OPENBAO_TOKEN_TTL`). Een lid dat uit het
projectbestand gaat, krijgt na de eerstvolgende verwerking bij een nieuwe inlog geen rechten
meer; een token dat hij al had, blijft nog hooguit tien uur geldig.

**Alleen `users` telt.** De groepen worden gevuld uit de leden in het projectbestand, en
uit niets anders. Een platformbeheerder die een project in ZAD opent zonder er lid van te
zijn, komt langs de wall maar krijgt in de vault alleen de policy `default`. De UI
meldt dan "Not authorized" met `preflight capability check returned 403 ... path "kv/"`. Dat
is de bedoeling: beheer van het platform geeft geen toegang tot de secrets van een team.

## Per component aan te zetten

Wie de sleutels mag lezen is een vinkje per **component**: in het component-modaal, bij
Diensten, en standaard uit. Alleen een component met dat vinkje krijgt de init container, de
mount en de NetworkPolicy naar OpenBao; een component zonder vinkje krijgt niets van de
vault. Bij OpenBao komt hij ook niet: de NetworkPolicy naar OpenBao is er alleen voor de
aangevinkte componenten. De grens tussen componenten van één deployment is dus de
NetworkPolicy en niet de role.

De pod-role is per DEPLOYMENT, maar de BINDING scheidt de deployments niet: elke deployment
van een project draait in dezelfde namespace op dezelfde service account, dus de `sub`
waarop de roles binden is voor alle deployments van een project gelijk. Wat ze scheidt is de
policy op de role (twee exacte paden, zonder wildcard) plus het feit dat alleen de init
container een token met audience `openbao` gemount krijgt; de applicatiecontainer heeft er
geen, en de service account van een project heeft geen RBAC om er een te vragen. De binding
scheidt wel de PROJECTEN: een ander project heeft een andere namespace en service account.

Via de API betekent `components` dus ook echt alleen die componenten:

```
POST /api/v2/projects/{project}/services   { "service": "vault", "components": ["app"] }
```

Projecten die de vault al hadden voordat dit vinkje bestond, zijn bij de migratie naar
schemaversie 2.21 aangevinkt op de componenten waarop ze al draaiden, dus er valt bij
niemand iets weg.

## Wat een project instelt

Niets. De vault draagt geen config in het projectbestand: er is geen lijst sleutels meer om
op te geven, want een pod krijgt alles wat in `alle-deployments` en in het secret van zijn
eigen deployment staat. Het enige dat een project kiest, is de dienst aanzetten en hem
aanvinken bij de componenten die hem nodig hebben.

Tot RC-561 stond er een veld `keys` op de deployment. De migratie naar schemaversie 2.22
haalt dat veld weg, en met het veld de hele service-entry op de deployment als er niets
anders in stond (`vault_keys_out_of_the_deployment` in `opi/services/schema_migration.py`).

Een sleutel toevoegen gaat dus alleen in de vault zelf, en dat vraagt `vault.write`, dus
`developer` of `ops`. Er is geen weg via ZAD meer, en dat is de bedoeling: de inhoud van de
vault is van het team.

## Paden in de vault

```
zad/<project>/kv/alle-deployments    elke deployment van het project leest dit
zad/<project>/kv/<deployment>        alleen die deployment leest dit
```

`zad/<project>` is de namespace, `kv` de mount erin. In de API staat de namespace vooraan
het pad (`zad/<project>/kv/data/alle-deployments`); de CLI en de init container geven hem
mee als `VAULT_NAMESPACE` en noemen dan alleen nog het secret.

Een pod van een deployment leest precies die twee secrets, en niets anders: zijn policy
noemt de twee paden exact, zonder wildcard, dus ook het secret van een andere deployment van
hetzelfde project is voor hem dicht. Mensen houden hun rollen op de HELE projectmap, want
een team deelt zijn kluis.

## Een project verwijderen

Dit hangt aan het verwijderen van het PROJECT (`delete_project`), niet aan het uitvinken van
de dienst: de vault hoort bij het project, dus een deployment die weggaat verliest alleen
zijn login (de role en de policy, bij de volgende verwerking) en houdt zijn secret, want dat
is data van het team. Het opruimen loopt via de generieke haak
`project_cleanup_manager_key` en gebeurt vóór de deployments, want hier verlaat data het
platform: mislukt het, dan stopt het verwijderen (tenzij force) en blijft het projectbestand
staan voor een volgende poging.

Dan gebeurt er, in deze orde:

1. de sleutels van het project worden geëxporteerd naar de back-upbestemming, als één JSON
   onder `vault-export/<project>/<tijdstempel>.json` in de back-upbucket van dat project. Die
   bucket wordt zo nodig eerst aangemaakt: een project met alleen de vault heeft er nog geen;
2. daarna gaat de **namespace** van het project weg, en daarmee zijn kv-mount, zijn secrets
   en elke versie daarvan (gemeten op 2.7.2, RC-562 A6). Dat is EEN aanroep, en OPI wacht tot
   de namespace echt verdwenen is: OpenBao antwoordt een verwijdering met `in-progress` en
   ruimt erachter op. Een sleutel in een subpad kan zo niet gemist worden. Wat OPI zelf in de
   root neerzette, ruimt het daarna op: de policies, de groepen en de login-roles van elke
   deployment.

Het lijstje hierboven is ook de ORDE: de export gaat eerst, en een mislukte export stopt het wissen: data weg zonder kopie is het
enige dat niemand kan repareren. Dit is de bewuste uitzondering op "OPI leest geen waarden".

**Die export verloopt NIET van zichzelf.** De enige lifecycle-regel die het platform op een
back-upbucket zet, geldt voor niet-actuele VERSIES
(`ensure_noncurrent_version_rule`), en de bewaartermijnen van Kopia gelden voor
Kopia-snapshots. Een los object onder `vault-export/` valt onder geen van beide en blijft dus
staan tot iemand het weghaalt. Hoe lang de secrets van een verwijderd project mogen blijven,
is een beslissing die nog genomen moet worden; tot die tijd is het handwerk, en dat staat zo
in `docs/operations/openbao.md`.

## Op welke clusters

De dienst bestaat alleen op een cluster waarvan de configuratie een `openbao`-blok heeft
(`opi/core/cluster_config.py`). Vandaag is dat alleen `sandboxed-local`: op `odcn-staging` en
`odcn-production` staat het component nog uit (uitgecommentarieerd in
`infrastructure/bootstrap/clusters/`), en daarom staat daar ook geen `openbao`-blok. Zonder
blok verschijnt de kaart niet en wordt een project dat de dienst noemt geweigerd. Dat is
bewust streng: een project dat de dienst wel kon aanvinken terwijl OPI de policies niet kan
schrijven, valt daarna elke verwerkingsronde om. Een cluster dat het blok wel heeft maar
waar OpenBao niet werkt, weigert de verwerking met de reden, en slaat hem nooit stil over.

Er is geen tweede voorwaarde naast dat blok: OPI logt met zijn eigen serviceaccount in op
dezelfde JWT-mount als de pods van een project, dus er is geen beheertoken dat iemand moet
zetten. Aanzetten op een cluster gaat in één draaiboek,
`docs/operations/openbao.md` onder "Aanzetten op een cluster".

## Risico's

1. **Het starten van een pod hangt aan OpenBao.** Een draaiende pod merkt niets, maar een
   herstart of een scale-up wacht. OpenBao draait met een replica, dus een herstart of
   uitrol van OpenBao is een korte onderbreking; de wall staat los van de OpenBao-pod en
   de init container wacht zonder te falen.
2. **Een nieuw kritisch component** met beheerlast. Het draaiboek hoort erbij:
   `docs/operations/openbao.md`.
3. **OPI kan zichzelf leesrecht geven**, want het schrijft policies. Sentinel, dat dit zou
   kunnen afdwingen, is Enterprise. Wat er wel is: OPI's beheerpolicy mag alleen policies
   met het prefix `zad-` schrijven, en elke policy-wijziging staat in de audit-log van
   OpenBao. Dat is **detectie en geen preventie**, en het staat hier zodat niemand denkt dat
   het anders is.
4. **De waarden in de pod** staan in geheugen en zijn leesbaar voor wie in de container
   komt. Precies hetzelfde als nu met omgevingsvariabelen.

## Wat er niet is

- nog geen vault per groep;
- geen secret per component: de componenten van één deployment lezen dezelfde bestanden, en
  het vinkje bepaalt alleen welke componenten dat doen;
- geen API of CLI van buiten het cluster;
- geen dynamic secrets;
- geen vault-waarden als omgevingsvariabele;
- geen lijst van sleutels in ZAD. Die zou OPI leesrecht vragen, en dat is precies wat het
  niet heeft.

## Waar het staat

| onderdeel | plek |
|---|---|
| de dienst | `opi/services/catalog/vault/` |
| de gegenereerde policies | `opi/services/catalog/vault/policies.py` |
| de connector | `opi/connectors/openbao.py` |
| de manager | `opi/manager/vault_manager.py` |
| de init container | `operations-manager/python/manifests/init-vault.yaml.jinja` |
| het component | `infrastructure/bootstrap/infrastructure/openbao/` |
| de event source | `opi/services/catalog/vault/events.py` |
| het draaiboek | `docs/operations/openbao.md` |
