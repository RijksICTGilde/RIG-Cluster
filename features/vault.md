# Vault per project (vault)

Een project zet de dienst `vault` aan en krijgt een eigen kluis in OpenBao: een plek waar
het team zelf secrets bewaart, terugvindt en met elkaar deelt. Externe API-keys,
wachtwoorden van andere partijen, waarden die nergens in een repository horen.

**ZAD regelt wie erbij mag, niet wat erin staat.** OPI schrijft de policies, de identity
groups, de entities en de login-roles. Het heeft geen `read` op `kv/data` en geeft nooit een
waarde door aan iets anders. Eén uitzondering, en die staat verderop: het verwijderen van
een project.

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

### Mensen: de OpenBao-UI achter een Authorization Wall

Op de projectpagina staat een knop naar de vault van het project. Die gaat rechtstreeks
naar het pad van dat project: niemand mag de namen van andere projecten zien, dus van boven
af navigeren levert niets op.

Op dat inlogscherm staat OIDC als enige methode, en daarmee ook voorgeselecteerd: OPI zet
`listing_visibility: unauth` op de OIDC-mount, en de andere mounts blijven uit die lijst.
Een klik op "Sign in with OIDC Provider" is wat er overblijft. Meteen doorlopen zonder die
klik kan de UI van OpenBao 2.7.2 niet: zijn inlog start alleen uit de submit van dat
formulier, en de enige manier om de UI een token aan te reiken is een wrapped token in de
URL (`?wrapped_token=`), wat een token in een adresbalk en in een access-log betekent. Zie
de meting in de PR van RC-557.

Inloggen gaat met OIDC tegen **het realm waar ZAD zelf op inlogt**, hetzelfde account als
waarmee iemand in ZAD zit. Dat realm staat nergens als naam in de code of in een manifest:
OPI leidt het af uit zijn eigen `OIDC_DISCOVERY_URL` (vandaag het realm
`operations-manager`), maakt daar de twee clients aan, en schrijft de issuer in het Secret
`openbao-wall-oidc`. Ontbreekt die instelling, of noemt hij geen realm, dan weigert de
verwerking van een vault-project met die reden.

Voor OpenBao staat een wall (oauth2-proxy) als eigen Deployment. Elke gebruiker van dat
realm mag langs die wall; wat iemand ziet, bepalen de policies. Zie stap 5 van
"Aanzetten op een cluster" in `docs/operations/openbao.md` voor hoe dit na een uitrol klaarkomt
zonder handwerk of project.

Een API of CLI van buiten het cluster is er niet. De ingress laat alleen de paden door die
de UI nodig heeft.

### Een leeg projectpad bestaat toch

OpenBao kent geen pad dat niets bevat, dus een project waarin nog geen sleutel een waarde
had, landde op "404 Not Found" en moest zelf een pad typen. Daarom zet OPI bij elke
verwerking elke sleutel uit het projectbestand klaar: met KV-v2 check-and-set op versie 0,
dus alleen als er nog niets staat. Een waarde die het team erin heeft gezet, raakt OPI
nooit aan, en lezen doet het nog steeds niet.

Wat er dan staat is een **placeholder zonder veld `value`**: alleen een veld
`zad-nog-in-te-vullen` met de uitleg dat de waarde in een veld `value` hoort. Dat is met
opzet, want `value` is wat de init container leest: zolang de placeholder er staat, krijgt
de pod geen bruikbare waarde maar meldt de init container dat die sleutel nog geen waarde
heeft en start de pod niet, precies zoals bij een sleutel die er helemaal niet is. De
gebruiker ziet het pad van zijn project met zijn sleutels erin, en vult de waarde in zonder
een pad te typen.

Een project dat nog geen enkele sleutel opgeeft en een lege map heeft, krijgt een item
`LEESMIJ` met een veld `uitleg`. Daarmee bestaat de map, opent de knop op de projectpagina
het overzicht, en maakt de gebruiker daar secrets aan met "Create secret". Zodra er iets
anders in de map staat, mag `LEESMIJ` weg; OPI zet hem alleen terug als de map weer leeg is.

Hier hoort `create` op `kv/data/projects/*` bij in de policy van OPI, en dat is `create`
zonder `update`. Dat is niet alleen netjes: een schrijfactie op een sleutel die al bestaat is
voor OpenBao een UPDATE, dus de ACL weigert hem met een 403 (gemeten op 2.7.2, 08-12-2026).
De grens "OPI overschrijft nooit een waarde" wordt dus door de ACL afgedwongen, en de
check-and-set die OPI meestuurt is de tweede laag eronder.

Die policy komt uit de zelf-initialisatie van OpenBao, en die draait maar EEN keer, dus op een
cluster dat al geinitialiseerd was is dit een stap met de hand (`docs/operations/openbao.md`,
"Een bestaand cluster bijwerken"). Tot die stap gezet is, zet OPI niets klaar en geeft een leeg
projectpad nog steeds een 404; verder blijft de vault werken zoals hij werkte.

### Pods: een init container die bestanden schrijft

Per deployment geeft een project op welke sleutels de pods mogen lezen. Elk component dat de
vault aanvinkt, krijgt dan een init container die:

1. inlogt met het projected service-account-token van de pod (audience uit de instellingen,
   standaard `openbao`), op de JWT-mount;
2. per sleutel de waarde ophaalt en als bestand wegschrijft, één bestand per sleutel;
3. in een `emptyDir` met `medium: Memory`, dus in geheugen en nooit op een schijf;
4. waarna de applicatiecontainer elk van die bestanden **alleen-lezen** mount, op
   `/run/secrets/<SLEUTEL>`.

Geen sidecar per pod, geen waarden in een Kubernetes Secret, en geen waarde die door OPI
heen gaat.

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
variabele staat alleen in een deployment die minstens één sleutel noemt. Het pad komt uit
één instelling (`OPENBAO_SECRETS_PATH`), en dat is ook wat de mounts gebruiken.

Dat is de enige variabele die de dienst zet. `VAULT_ADDR`, `VAULT_TOKEN` en de andere namen
die een Vault- of OpenBao-client zelf leest, zet ZAD nooit: de applicatie praat niet met de
vault, ze leest bestanden.

Zet een component zelf een omgevingsvariabele met dezelfde naam, dan wint de dienst: de
variabelen van een dienst worden OVER die van het component heen gelegd
(`apply_manifest_contributions`). Dat is de bestaande regel voor elke dienst, en die is hier
niet veranderd.

**Elke sleutel wordt los gemount, nooit de map zelf.** Kubernetes zet het
service-account-token van de pod op `/var/run/secrets/kubernetes.io/serviceaccount`, en in
de meeste images is `/var/run` een symlink naar `/run`. Een volume op `/run/secrets` zou die
map dus leegmaken, en dan breekt elke applicatie die met de Kubernetes-API praat. Daarom
krijgt elke sleutel een eigen `subPath`-mount, en wordt er nooit iets op `/run/secrets` zelf
of onder `/run/secrets/kubernetes.io` gemount.

**Een waarde met meerdere regels werkt gewoon**, want het is een bestand en geen
omgevingsvariabele. Een certificaat in de sleutel `TLS_CERT` wijs je zo aan:

```
SSL_CERT_FILE=/run/secrets/TLS_CERT
```

**Een gewijzigde waarde komt pas na een herstart in de pod.** De init container leest de
vault één keer, bij het starten. Verandert iemand een waarde in de vault, dan zien de
draaiende pods de oude waarde tot er een nieuwe uitrol of een herstart komt.

**Een sleutel heeft een veld `value`.** Dat is de afspraak: de init container leest
`-field=value`, en dan is de inhoud van het bestand exact de waarde. Staat er geen veld
`value`, dan meldt de pod dat bij het starten met de naam van de sleutel (nooit de waarde)
en start hij niet.

**Wachten is normaal, falen is dat niet.** Is OpenBao even niet bereikbaar, of geeft het een
tijdelijke fout, dan wacht de init container met backoff en blijft hij draaien: de pod staat
op `Init:0/1` en niet in `CrashLoopBackOff`, en de draaiende versie van de applicatie merkt
er niets van. Alleen een definitief antwoord is een fout: geen recht, een sleutel die niet
bestaat, of een sleutel zonder waarde.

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

Een token van OpenBao is **een uur** geldig (`OPENBAO_TOKEN_TTL`). Een lid dat uit het
projectbestand gaat, verliest zijn toegang dus binnen een uur.

## Per component aan te zetten

De sleutels horen bij de **deployment**, op een plek beheerd, maar wie ze mag lezen is een
vinkje per **component**: in het component-modaal, bij Diensten, en standaard uit. Alleen een
component met dat vinkje krijgt de init container, de mounts en de NetworkPolicy naar
OpenBao; een component zonder vinkje krijgt niets van de vault. Bij OpenBao komt hij ook
niet: de NetworkPolicy naar OpenBao is er alleen voor de aangevinkte componenten. De
pod-role zelf is per project, op de service account van de namespace, dus de grens tussen
componenten is de NetworkPolicy en niet de role.

Via de API betekent `components` dus ook echt alleen die componenten:

```
POST /api/v2/projects/{project}/services   { "service": "vault", "components": ["app"] }
```

Projecten die de vault al hadden voordat dit vinkje bestond, zijn bij de migratie naar
schemaversie 2.21 aangevinkt op de componenten waarop ze al draaiden, dus er valt bij
niemand iets weg.

## Wat een project instelt

Op deploymentniveau, bij de deployment op de projectpagina ("Sleutels uit de vault"), of via
de API:

```
PUT /api/v2/projects/{project}/services/vault/config/deployment/{deployment}
{ "keys": ["STRIPE_KEY", "TLS_CERT"] }
```

In het projectbestand:

```yaml
deployments:
  - name: productie
    services:
      - name: vault
        config:
          keys:
            - STRIPE_KEY
```

Een sleutelnaam is een omgevingsvariabelenaam in hoofdletters: hij begint met een hoofdletter
of een underscore en bevat verder alleen hoofdletters, cijfers en underscores
(`UPPERCASE_ENV_VAR_NAME_PATTERN`), hoogstens 63 tekens, hoogstens 25 per deployment, en elke
naam hoogstens één keer. Zowel als vault-pad als als bestandsnaam veilig, en hij sluit
`/`, `..` en `.` uit, dus geen botsing met `kubernetes.io`.

Schrijven gaat via dezelfde poort als de rest van de deployment-config van een dienst:
`service.configure`, dus `developer` op een project zonder productie en `ops` op een project
met productie. Dat geldt op elke schrijfweg (formulier, API, YAML-upload, reprocess), want
ze lopen allemaal door `validate_service_configs` en het publicatiepad in `project_manager`.

Een sleutel die nog niet in de vault staat, blokkeert het opslaan **niet**: de vault is van
het team en niet van ZAD. De pod meldt het bij het starten.

## Paden in de vault

```
kv/projects/<project>/...                     de project-vault (deze release)
kv/projects/<project>/deployments/<d>/...      per deployment (nog niet gebouwd)
kv/groups/<groep>/...                          per groep (nog niet gebouwd)
```

Een pod leest alleen de sleutels direct onder `kv/projects/<project>/`, en zijn policy
WEIGERT `deployments/` expliciet. Daardoor hoeft een latere vault-per-deployment niets te
verhuizen.

## Een project verwijderen

Dit hangt aan het verwijderen van het PROJECT (`delete_project`), niet aan het uitvinken van
de dienst: de vault hoort bij het project, dus een deployment die weggaat stopt alleen met het
mounten van zijn sleutels. Het opruimen loopt via de generieke haak
`project_cleanup_manager_key` en gebeurt vóór de deployments, want hier verlaat data het
platform: mislukt het, dan stopt het verwijderen (tenzij force) en blijft het projectbestand
staan voor een volgende poging.

Dan gebeurt er, in deze orde:

1. de sleutels van het project worden geëxporteerd naar de back-upbestemming, als één JSON
   onder `vault-export/<project>/<tijdstempel>.json` in de back-upbucket van dat project. Die
   bucket wordt zo nodig eerst aangemaakt: een project met alleen de vault heeft er nog geen;
2. daarna worden de data, de policies, de groepen en de login-role verwijderd. De export
   en het wissen lopen RECURSIEF: een lid mag een sleutel in een subpad zetten (de policy van
   een schrijvende rol eindigt op `*`, en dat matcht ook een `/`), en zo'n sleutel mag niet
   achterblijven voor een volgend project met dezelfde naam.

De export gaat eerst, en een mislukte export stopt het wissen: data weg zonder kopie is het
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

- nog geen vault per deployment of per groep: de sleutels zijn van het project, en het
  vinkje per component bepaalt alleen wie ze leest;
- geen inlog zonder klik: na Keycloak staat er nog een knop in OpenBao zelf, zie hierboven;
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
| het draaiboek | `docs/operations/openbao.md` |
