# OpenBao beheren

OpenBao is de vault achter de dienst `vault`: een kluis per project, waarin een team zelf
secrets bewaart. Dit draaiboek gaat over het component, niet over de dienst; die staat in
`features/vault.md`.

Wat waar staat:

| cluster | namespace | adres van de UI | staat aan |
|---|---|---|---|
| sandboxed-local | `rig-system` | `https://vault.sandbox.rijksapp.dev` | ja |
| odcn-staging | `rig-staging-operations` | `https://vault.staging.rijksapp.dev` | ja |
| odcn-production | `rig-prd-operations` | `https://vault.rijksapp.nl` | ja, vanaf de release van december 2026 |

Op staging en productie staat het component aan. Productie volgt `main`, dus daar draait
de vault pas na de merge van de release. "Aanzetten op een cluster" hieronder is de hele
weg erheen voor een nieuw cluster. OpenBao
initialiseert zichzelf, een eigen stap zet de platforminstellingen bij elke sync opnieuw, en
OPI logt in met zijn eigen serviceaccount. Er is dus geen token, geen `bao operator init` en
geen stap met de hand.

De manifests staan in `infrastructure/bootstrap/infrastructure/openbao/`, met een overlay
per cluster, en worden per cluster aangezet in
`infrastructure/bootstrap/clusters/<cluster>/kustomization.yaml`.

## Wat er draait

- Een StatefulSet `openbao` met een replica, met Raft integrated storage op zijn eigen
  volume. Een herstart of uitrol van OpenBao is daarmee een korte onderbreking: de UI is
  even weg en nieuwe pods van projecten wachten in `Init`; draaiende pods merken niets.
- In diezelfde pod een sidecar `jwks-proxy` (`kubectl proxy`). OpenBao's JWT-methode haalt
  `jwks_url` anoniem op, en dat geeft op ODCN een 403 (gemeten 27-11-2026). De sidecar
  stuurt het serviceaccount-token van de pod mee, dus `jwks_url` is
  `http://127.0.0.1:8001/openid/v1/jwks` en een sleutelrotatie van het cluster volgt
  vanzelf.
- Een Deployment `openbao-wall` met oauth2-proxy, twee replica's (op `sandboxed-local`
  één), als enige weg van buiten.
  Bewust GEEN sidecar in de OpenBao-pods: een haperende sidecar haalt de OpenBao-pod uit de
  interne Service, en die Service is precies wat elke pod-start van een project nodig heeft.
- Een Deployment `openbao-bootstrap` die de platforminstellingen toepast, met het image van
  OpenBao zelf. Zie "De instellingen bij elke sync".
- Een Deployment `openbao-login` met de inlogstap (`images/zad-vault-login`), achter die
  wall. Drie soorten paden gaan daar naartoe in plaats van naar OpenBao: `/zad/vault/<project>`
  (de knop op de projectpagina), `/ui/vault/auth` (waar de UI een lid met een verlopen token
  naartoe stuurt), en de kale ingang `/`, `/ui` en `/ui/` (herschreven naar `/zad/vault`).
  De kale ingang krijgt daar de uitlegpagina met de link naar ZAD. De wall geeft hem het
  id-token van Keycloak mee als `Authorization: Bearer`, en hij wisselt dat bij OpenBao in
  voor een vault-token. Zie `images/zad-vault-login/README.md` en `features/vault.md`.

  De upstreams en de headers van de wall staan NIET in de `args` van zijn Deployment maar in
  `controller/base/wall-config.yaml`, de alpha-config van oauth2-proxy (`--alpha-config`).
  Een exact `/` en `/ui/` zijn met `--upstream` niet uit te drukken: daar is een pad met een
  slash erachter een prefix. Dat bestand gaat via een `configMapGenerator`, dus een wijziging
  erin verandert de naam van de ConfigMap en rolt de wall zelf opnieuw uit. De volgorde van de
  lijst doet niet mee: oauth2-proxy sorteert zelf, een upstream met een `rewriteTarget` eerst
  en daarna op het langste pad (`sortByPathLongest`). De vlaggen die hierheen verhuisden
  moeten ALLE negen weg uit de `args`, want oauth2-proxy breekt met de alpha-config af op
  `unknown flag`.

  De inlogstap draagt een NetworkPolicy: alleen de wall komt binnen, en hij gaat alleen naar
  OpenBao en naar DNS.
- Een Ingress met een toelatingslijst van paden. Wat er niet in staat, komt er niet in; de
  administratieve paden van OpenBao zelf (`/v1/sys/policies/`, `/v1/sys/mounts/`,
  `/v1/sys/auth/`, seal, raft) en de andere auth-mounts staan er dus niet op.

  Gemeten (01-12-2026, sandbox):
  - Administratieve paden geven allemaal een 404.
  - Leespaden van de UI krijgen een 401.
  - De wall dient aanmelding met doorstuur naar het realm van ZAD.

  Gemeten (09-12-2026, sandbox, met het realm van ZAD): de knop "Vault openen" als de
  lokale portaal-admin gaat langs Keycloak en de inlogstap, en de UI opent zonder
  inlogscherm van OpenBao in de namespace van het project, met `alle-deployments` en het
  secret van de deployment.

  De ingress draagt daarvoor `proxy-buffer-size: 16k` en `proxy-buffers-number: 4`: het
  sessiekoekje van de wall draagt het id-token, en zonder die twee geeft nginx een 502 op
  `/oauth2/callback` en komt de inlog nooit rond.

  De UI opent in de namespace van een project: `/ui/vault/secrets/kv/list?namespace=zad/<project>`.
  Dat is wat de inlogstap als doel neerzet, en wat de UI zelf uit het opgeslagen token haalt.

  **Het formaat in `localStorage`** waarin de inlogstap het token neerzet, is intern aan de UI
  van OpenBao (`ui/app/services/auth.js`: de naam `vault-<mount>` met een sneeuwpop en de
  cluster-id erachter, de waarde een JSON met onder andere `userRootNamespace`, `token` en
  `tokenExpirationEpoch`). Bij een nieuwe versie van OpenBao hoort dat OPNIEUW GEMETEN te
  worden, voordat die versie uitgerold wordt: verandert het, dan opent de UI niet en ziet een
  lid weer een inlogscherm. De toets
  `TestLoginPlantsTheTokenAndGoesToTheProjectNamespace` in `images/zad-vault-login` legt vast
  wat deze versie neerzet.

  Mist de UI daarna een pad, dan laadt het scherm half met een 404 in de browserconsole.
  Welk pad vraagt de browser op? Zet dat op de lijst: het gaat om een leespad dat de UI
  nodig heeft.

## Aanzetten op een cluster

Het component staat per cluster in `infrastructure/bootstrap/clusters/<cluster>/kustomization.yaml`.
Op `sandboxed-local`, `odcn-staging` en `odcn` staat die regel aan. Op een nieuw cluster
gaat er een stap aan vooraf: zonder zijn seal-secret draait er een StatefulSet die niet
opengaat.

1. **De secrets genereren voor dat cluster.** Het gaat om `openbao-seal` en
   `openbao-wall-cookie`, uit de templates in
   `infrastructure/bootstrap/infrastructure/secrets/templates/`:

   ```bash
   task select-cluster
   task generate-infrastructure-secrets-for-cluster
   ```

   Dat schrijft de SOPS-bestanden in `secrets/config/overlays/<cluster>/`. Commit ze.

2. **De regel aanzetten** in `infrastructure/bootstrap/clusters/<cluster>/kustomization.yaml`,
   en in dezelfde ronde de twee kanten van de event-socket openzetten: een NetworkPolicy op OPI
   die poort 8002 vanaf de pods van OpenBao toelaat (zoals `operations-manager-events` in de
   sandbox-overlay van OPI), en de egress-regel ernaartoe als OpenBao op dat cluster een
   restrictieve egress heeft (op odcn en odcn-staging is dat zo). Zonder die twee schrijft het
   audit device `opi-events` in het niets: een opgeslagen sleutel bereikt de pods niet en elk
   verzoek aan OpenBao kost de `write_timeout` van dat device extra.

3. **Het `openbao`-blok in de clusterconfiguratie zetten**
   (`operations-manager/python/opi/core/cluster_config.py`). Dat blok IS de aan/uit-schakelaar
   van de dienst: zolang het er niet staat, verschijnt de vault-kaart niet in de wizard en
   wordt een project dat de dienst noemt geweigerd. Daarom staat het alleen op clusters waar
   het component echt draait. Het blok heeft vier sleutels:

   ```python
   "openbao": {
       "host": "openbao.<operations-namespace>.svc.cluster.local",
       "port": OPENBAO_PORT,
       "ui_host": "vault.<ingress-postfix van dit cluster>",
       # Het iss-claim van een service-account-token van DIT cluster, exact zoals het cluster
       # het schrijft: kubectl get --raw /.well-known/openid-configuration. OpenShift geeft
       # https://kubernetes.default.svc, Kind https://kubernetes.default.svc.cluster.local.
       "token_issuer": "https://kubernetes.default.svc",
   },
   ```

   Dezelfde issuer staat als `TOKEN_ISSUER` in de env van de OpenBao-container, en de
   overlays van de ODCN-clusters patchen hem. Die twee horen gelijk te zijn: de JWT-mount
   weigert op een string die niet exact klopt.

4. **De buffer voor het sessiekoekje regelen op de router van dit cluster.** De ingress
   draagt de twee `nginx.ingress.*`-annotaties uit "Wat er draait", maar op ODCN staat
   HAProxy achter de ingress-to-route-controller en daar zijn die annotaties inert. Of
   HAProxy een eigen instelling nodig heeft voor het koekje met het id-token (3676 bytes
   gemeten op de sandbox) is niet gemeten; zonder genoeg buffer geeft `/oauth2/callback`
   een 502 en komt de inlog nooit rond.

5. **OPI uitrollen, en verder niets.** De mensenkant van de vault zet OPI zelf neer zodra
   hij opstart op een cluster met dit blok: de twee Keycloak-clients (`openbao` voor het
   inloggen in OpenBao, `openbao-wall` voor de wall) in het realm van ZAD, de OIDC-mount in
   OpenBao met de rol van de inlogstap erop, en het Secret `openbao-wall-oidc` dat de wall
   leest. Daar is geen project voor nodig en geen handwerk; voor RC-556 kwam dit alleen
   langs als er toevallig een project met de vault verwerkt werd, en tot die tijd gaf
   `vault.<cluster>` een 503 omdat de wall zonder dat Secret niet start.

   De inlogkaart van ZAD (de ConfigMap `openbao-wall-oauth2-signin`) komt NIET van OPI maar
   uit git: `openbao/controller/base/wall-signin-configmap.yaml`, gegenereerd uit hetzelfde
   sjabloon als de authorization wall van een project. De wall start daarmee ook als OPI
   niet draait.

   Antwoordt Keycloak of OpenBao nog niet, dan is dat geen fout maar een poging te vroeg:
   OPI probeert het opnieuw met oplopende pauzes (tot een half uur in totaal) en gaat
   ondertussen gewoon door met opstarten. In de log van `operations-manager` is dat te
   volgen op "Platform setup"; lukt het binnen die tijd niet, dan staat er een regel
   `Platform setup of vault did not succeed` en haalt een herstart van de pod het opnieuw.

## Zichzelf initialiseren

Auto-unseal is niet auto-init, maar OpenBao kan het tweede ook zelf: het `initialize`-blok
in `infrastructure/bootstrap/infrastructure/openbao/controller/base/config.hcl`. OpenBao
draait die verzoeken EEN keer, meteen nadat het zijn opslag heeft aangelegd, met een
root-token dat het daarna zelf intrekt. Wat het aanlegt:

- de JWT-auth op `jwt/`, met `jwks_url` via de sidecar en de issuer van dit cluster;
- de policy `openbao-bootstrap` en de jwt-role `openbao-bootstrap`, gebonden op het subject
  van de pod `openbao-bootstrap`.

En niets meer: het blok draait EEN keer, dus alles wat erin staat bereikt een cluster dat al
geinitialiseerd was nooit. Wat de bootstrap-stap daarna toepast, staat hieronder. Een toets
(`tests/test_openbao_bootstrap_step.py`) faalt als dit blok meer zet dan die login.

Alles wat per PROJECT is (policies, groepen, entities, de role van een project) doet OPI,
want dat volgt uit een projectbestand. De OIDC-koppeling met Keycloak doet OPI ook, maar
die hoort bij het cluster en staat er na het opstarten van OPI, zonder project (stap 5 van
"Aanzetten op een cluster").

Gemeten met 2.7.2 (03-12-2026):

- Op een opslag die al geinitialiseerd is draait het blok NIET; een herstart verandert dus
  niets. Herstarten van de pod is daarmee hetzelfde als bij de seal: hij komt zelf open.
- Een verzoek dat FAALT is terminaal. OpenBao breekt af, en ook een volgende start weigert
  met `self-initialization failed: refusing to unseal`. Daarna helpt alleen de opslag
  weggooien. Daarom wacht de container tot de jwks-proxy antwoordt voordat de server start:
  `config_jwt` haalt die URL meteen op en faalt zonder.
- De namen van de verzoeken mogen alleen letters, cijfers en underscores bevatten, en ze
  draaien in de volgorde waarin ze in het blok staan.
- Er komen GEEN recovery keys uit. `bao status` meldt `Total Recovery Shares 0`, en het blok
  kent geen optie om er wel om te vragen (`recovery_shares` wordt gemeld als onbekend veld).

Het audit device hoeft niet aangezet te worden: het staat declaratief in dezelfde
configuratie (`audit "file" "to-stdout"`), en OpenBao 2.7.2 weigert `bao audit enable` juist
met de melding dat het declaratief moet. De auditregels komen dus in de gewone log van de pod.

**Een optie van een bestaand audit device wijzigen kan niet.** OpenBao bewaart het device in
zijn opslag en weigert bij het opstarten elk verschil: `modifications to audit devices are not
allowed: audit device zad-events/ is missing option write_timeout differs: 2s (table) vs 200ms
(config)`, waarna `read-only post-unseal setup failed`, de node niet actief wordt en elk
verzoek een 500 geeft (`local node not active but active cluster node not found`). Toevoegen
en WEGHALEN mag wel, dus een gewijzigde optie vraagt een andere NAAM: OpenBao zet het oude
device dan uit (`disabling removed audit device`) en het nieuwe aan. Gemeten op de sandbox,
10-12-2026.

**Het socket-device staat op `skip_test = "true"`.** Zonder die optie stuurt OpenBao bij het
aanmaken van een device een proefregel, en luistert OPI op dat moment niet, dan faalt de hele
setup na het unsealen: de node geeft het leaderschap op, staat in standby en probeert het elke
twintig seconden opnieuw, en tot OPI er is beantwoordt de vault niets (gemeten op 11-12-2026,
ongeveer twee minuten uitval na een sync). Met de optie start OpenBao zonder OPI gewoon, zowel
bij het aanmaken van het device als bij elke herstart daarna (beide gemeten, actief binnen vijf
seconden). Tijdens het draaien verbindt het device bij elke regel opnieuw als de verbinding weg
is; een regel die dan niet aankomt, is een gemist event (`backend failed to log request` in de
log van OpenBao), en de knop "Deployment herstarten" haalt het in.

`config.hcl` is een GENERATOR in de kustomization, dus de ConfigMap draagt een hash van de
inhoud en een wijziging in dat bestand is vanzelf een rollout van de StatefulSet. Dat is
nodig omdat de container zijn configuratie EEN keer bij het starten rendert en leest; na een
`task sandbox:sync` staat een gewijzigd audit device er dus zonder dat iemand iets typt.

## Een sleutel komt niet in de pods

Een opgeslagen sleutel hoort binnen enkele seconden in de pods te staan: het tweede audit
device (`audit "socket" "opi-events"`) schrijft elke schrijfactie naar de
event-socket van OPI, en OPI herstart de componenten die de vault lezen
(`features/inkomende-events.md`). Komt een sleutel niet door, kijk dan in deze orde:

1. staat het socket-device er? De opstartbanner van de pod noemt beide devices
   (`enabled audit backend: path=opi-events/ type=socket`), en `config.hcl` in git is de bron.
   Geen device betekent dat de rollout van de StatefulSet niet gebeurd is. Dat OpenBao er ook
   echt naartoe schrijft, zie je aan de verbinding:
   `kubectl -n rig-system exec openbao-0 -c openbao -- netstat -tn | grep 8002` hoort een
   ESTABLISHED-regel naar de Service van OPI te geven;
2. de log van OPI: `kubectl -n rig-system logs deploy/operations-manager | grep "Event source"`
   geeft de regel waarmee de listener openging, en een geweigerde of onleesbare regel staat
   er als een weggegooide regel zonder inhoud;
3. de auditrij van de herstart: in het auditoverzicht van ZAD staat de herstart met
   `system:vault` als actor en de reden erbij;
4. de NetworkPolicy: alleen de pods van OpenBao mogen de poort van OPI bereiken
   (`operations-manager-events` in de sandbox-overlay van OPI). Op een cluster met een
   restrictieve egress voor OpenBao hoort daar de tegenhanger bij.

Een deployment met de markering `productie` herstart per ontwerp NIET vanzelf: schrijven in
de vault mag een developer daar wel, herstarten is `ops` plus een step-up, dus daar is de knop
"Deployment herstarten" de weg (`features/vault.md`).

Een gemist event wordt niet ingehaald; de knop "Deployment herstarten" op de pagina van de
deployment is wat er dan is. Is OPI weg, dan gaat een opslag in de vault WEL door: OpenBao
weigert een verzoek pas als geen enkel audit device kan schrijven, en het stdout-device lukt
altijd. De opslag kost dan hooguit de `write_timeout` van het socket-device extra. Starten
zonder OPI kan ook, door `skip_test` (zie hierboven bij de audit devices).

## De instellingen bij elke sync

Het `initialize`-blok draait EEN keer, dus een wijziging erin bereikt een cluster dat al
geinitialiseerd was nooit. Voor RC-567 was dat per release een stap met de hand (bij RC-561
en RC-563 beide keren de nieuwe beheerpolicy van OPI), en zonder die stap stopte de
opstartstap van OPI op `POST sys/namespaces/zad returned 403`.

Daarom staan de platforminstellingen in EEN ConfigMap,
`openbao/controller/base/bootstrap-configmap.yaml`, en past het Deployment
`openbao-bootstrap` ze herhaaldelijk toe. Wat het zet:

- de config van de JWT-mount (`jwks_url` via de sidecar, en de issuer van dit cluster);
- de ouder-namespace `zad/`, waaronder elk project zijn eigen namespace krijgt;
- de policy `zad-operations-manager`, het recht van OPI (de HCL staat in diezelfde
  ConfigMap, en dat bestand IS de bron);
- de jwt-role `zad-operations-manager`, gebonden op het subject van de OPI-pod.

Hoe het loopt: de pod wacht tot `bao status` zegt dat OpenBao open is, logt in op de role
`openbao-bootstrap` met het projected serviceaccount-token van zijn eigen pod, past toe, en
wacht daarna op een wijziging in de gemounte ConfigMap. De kubelet werkt die mount na een
sync binnen een minuut bij, en de stap past dan opnieuw toe. Een lege OpenBao komt alleen
voor bij een nieuw cluster, waar de pod bij zijn start toepast, en na
`task sandbox:reset-vault`, die de pod herstart. Een schrijfactie die faalt laat de pod
stoppen met een foutcode, dus een probleem is zichtbaar als een CrashLoopBackOff en niet als
stilte.

**Een Deployment en geen PostSync-hook van Argo CD.** Een Job draait alleen bij een sync, en
na `task sandbox:reset-vault` is er geen sync. Het image is dat van OpenBao zelf (`bao`-CLI), dus er komt geen nieuw
image bij.

**Wat de policy `openbao-bootstrap` mag**, staat in het `initialize`-blok, en dat is precies
de vier paden hierboven: `auth/jwt/config`, `auth/jwt/role/zad-operations-manager`,
`sys/policies/acl/zad-operations-manager` en `sys/namespaces/zad` (create en update, geen
delete: die zou de kluis van elk project meenemen). De naam draagt GEEN prefix `zad-`, want
OPI mag elke `zad-`-policy herschrijven en zou zich daarmee anders zelf meer kunnen geven.
`tests/test_openbao_bootstrap_step.py` faalt als de paden in het script en die in de policy
niet dezelfde verzameling zijn.

Een wijziging in de beheerpolicy van OPI is daarmee: regel aanpassen, committen,
`task sandbox:sync` (of een sync op het cluster), en binnen een minuut staat hij in OpenBao.

### Een sandbox een verse start geven

```bash
task sandbox:reset-vault
```

Dat gooit de PVC van OpenBao weg en laat de pod opnieuw opkomen, zodat de zelf-initialisatie
weer draait; daarna zet de bootstrap-stap alles goed en zet OPI bij de volgende verwerking
per project lege secrets klaar.

Twee dingen komen daarna niet vanzelf terug:

- **De mensenkant.** De OIDC-mount en de rol van de inlogstap zet OPI bij zijn eigen start
  neer (stap 5 van "Aanzetten op een cluster"), en de reset gooit ze weg. Herstart OPI
  daarom na de reset. Draait OPI onder Skaffold, herstart dan Skaffold en niet de pod: een
  `rollout restart` onder Skaffold zet een oud image terug.
- **De namespace van een project.** `zad/<project>` staat er pas weer als OPI dat project
  verwerkt. Tot die tijd geeft de UI een 404 op `sys/internal/ui/mounts/kv`. De taak weigert op elk ander clustertype dan
`sandboxed-local`, in zijn `preconditions` EN in zijn commando's, want `task --force` slaat
preconditions over en dit gooit de kluis van elk project weg.

Dit is alleen voor een sandbox. Op productie en staging gooit dit de kluis van elk project weg, en een bestaand
cluster heeft dit niet nodig: de bootstrap-stap doet het.

## Als een lid niet in de vault komt

Lees eerst de auditlog van OpenBao: per verzoek staan daar de namespace, het pad, de fout en
de policies van het token, zonder waarden.

```bash
kubectl -n <namespace> logs openbao-0 -c openbao --since=30m | grep '"type":"response"' | grep 'ui/mounts/kv'
```

| wat de UI zegt | wat het is |
|---|---|
| "Not authorized", `preflight capability check returned 403 ... path "kv/"` | Het token heeft alleen `default`: dit account staat niet in `users` van het project, of het project is na de teamwijziging nog niet verwerkt. Kijk in de auditlog welk account inlogde (`display_name`). |
| een 404 op `sys/internal/ui/mounts/kv` | De namespace van het project bestaat niet: het project is sinds een reset nog niet verwerkt. |
| "Your auth token expired" direct na het inloggen | Een oud token in de browser. De inlogstap ruimt de opslag op voordat hij het nieuwe token zet; ga via de knop "Vault openen" en niet via een bladwijzer op `/ui/vault/...`. |
| `{"errors":[]}` op `/zad/vault/<project>` | Het pad gaat niet naar de inlogstap maar naar OpenBao: de upstreams van de wall missen `/zad/vault/` of `/zad/vault`. Die staan in `wall-config.yaml`, niet in de `args`. |
| "Sign in to OpenBao" op `/` of `/ui/` | De wall mist de upstream van de kale ingang, of de pod draait nog op een oude ConfigMap: `kubectl -n <namespace> get deployment openbao-wall -o jsonpath='{.spec.template.spec.volumes}'` noemt de naam met de hash erachter. |

## Break-glass: er is geen root-token

Het root-token van de initialisatie bestaat niet meer (OpenBao trekt het zelf in), en
recovery keys komen er niet uit. Er is dus geen sleutel in een wachtwoordkluis waarmee
iemand bij de vault kan als de normale weg niet werkt.

Wat er WEL is:

- de seal-sleutel als Secret in het cluster, dus elke pod opent de opslag zelf;
- een Raft-snapshot terugzetten (hieronder);
- de policies en groepen opnieuw laten schrijven door OPI, bij de eerstvolgende verwerking.

Wie in het cluster Secrets mag lezen in de operations-namespace, kan de seal-sleutel en de
opslag al lezen; dat is de feitelijke ondergrens van de bescherming, met of zonder
break-glass-token. Bouw er geen eigen root-token omheen: een token dat ergens blijft staan
is precies wat deze opzet weghaalt.

## Seal: na een herstart gaat hij zelf open

De seal-sleutel staat als Secret `openbao-seal` in het cluster, via SOPS zoals de andere
platformsecrets (`infrastructure/bootstrap/infrastructure/secrets/templates/openbao-seal-secret.yaml`).
Hij wordt als BESTAND gemount: `file://` leest ruwe bytes, dus de 32 tekens die de
secretgenerator maakt zijn precies de 32 bytes die AES-256-GCM-96 vraagt.

Gevolg: een herstart van de pod vraagt geen handwerk. Een pod komt op, leest de sleutel
en opent zijn eigen opslag.

De sleutel roteren is GEEN gewone secretrotatie: OpenBao heeft de oude sleutel nodig om bij
zijn opslag te komen. Dat loopt via `previous_key`/`previous_key_id` naast
`current_key`/`current_key_id` in de config, en pas als `bao operator rekey` klaar is mag de
oude eruit. Doe dat niet met `task rotate-secret`.

## Hoe OPI inlogt

OPI heeft geen eigen token meer dat iemand zet. Het logt in op dezelfde JWT-mount als de
pods van een project: de Deployment van OPI mount een projected serviceaccount-token met de
audience `openbao` (`/var/run/secrets/zad/openbao/token`, `OPENBAO_TOKEN_FILE` in
`opi/core/config.py`), en de connector wisselt dat in op de role `zad-operations-manager`.
Het token dat OpenBao teruggeeft is een uur geldig; OPI bewaart het, vernieuwt het voor het
verloopt, en logt opnieuw in als een aanroep een 403 geeft.

Wat die role mag, staat in de policy `zad-operations-manager` in
`openbao/controller/base/bootstrap-configmap.yaml`. Let op de regels op `zad/+/kv/data/*` en
`zad/+/kv/metadata/*`: dat IS leesrecht op de waarden in de kluis van elk project. Het is de
bewuste uitzondering voor de export bij het verwijderen van een project, en het is detectie
en geen preventie dat OPI er niets anders mee doet. Zie het risico-hoofdstuk in
`features/vault.md`.

Buiten `zad/` reikt die policy niet: de root, de ouder-namespace zelf en elke andere
namespace zijn dicht (gemeten op 2.7.2, RC-562). De root-kv-mount is er niet meer: elk
project heeft zijn eigen kv-engine in zijn eigen namespace.

Gemeten (08-12-2026, sandbox): met alleen `create` weigert OpenBao een schrijfactie op een
sleutel die al bestaat met een 403, want dat is voor hem een UPDATE. Die grens is dus door
de ACL afgedwongen en niet alleen door de check-and-set die OPI meestuurt.

Een rolling update van OPI raakt dit niet: er is niets om terug te zetten. Een cluster met
het `openbao`-blok waar OpenBao niet werkt, laat de verwerking van een vault-project falen
met de reden, en slaat hem nooit stil over.

## Beheren met de hand

Van buiten kan het niet: de ingress laat de administratieve paden niet door. Gebruik een
port-forward:

```bash
kubectl -n <namespace> port-forward statefulset/openbao 8200:8200
export BAO_ADDR=http://127.0.0.1:8200
bao status
```

`bao status` werkt zonder token. Voor alles waar wel een token voor nodig is, is er geen
root-token meer: log in met je eigen account op de UI, of gebruik de policy van een project
waar je lid van bent. Zie "Break-glass" hierboven.

## De export van een verwijderd project

Wordt een project verwijderd, dan schrijft OPI de inhoud van zijn vault eerst als één JSON in
de back-upbucket van dat project, onder `vault-export/<project>/<tijdstempel>.json`, en wist
daarna. Die export is **niet** versleuteld met SOPS of AGE: het is de kale inhoud, beschermd
door de bucket.

Hij verloopt ook niet van zichzelf. De enige lifecycle-regel op een back-upbucket geldt voor
niet-actuele versies, en de bewaartermijnen van Kopia gelden voor Kopia-snapshots; een los
object valt onder geen van beide. Opruimen is dus handwerk:

```bash
mc ls <alias>/<backup-bucket>/vault-export/
mc rm --recursive --force <alias>/<backup-bucket>/vault-export/<project>/
```

Hoe lang zo'n export mag blijven staan is nog niet besloten. Tot die tijd: kijk er bij het
opruimen van een verwijderd project naar.

## Een snapshot terugzetten

**Er loopt nog geen automatische snapshot.** De CronJob die de andere componenten hebben
(`postgresql/database/base/platform-backup-cronjob.yaml`) is voor OpenBao niet gemaakt: hij
vraagt een token met `read` op `sys/storage/raft/snapshot`, en dat is leesrecht op de inhoud
van elke project-vault in een bestand. Wie dat token houdt en waar, is een openstaande
beslissing (RC-528), en zolang die er niet is, is er ook geen token dat dit mag: de policy
van OPI opent `sys/storage/raft/snapshot` niet, en een root-token bestaat niet meer. Een
snapshot maken vraagt dus eerst die beslissing en een policy die erbij hoort:

```bash
kubectl -n <namespace> port-forward statefulset/openbao 8200:8200
curl -H "X-Vault-Token: $BAO_TOKEN" http://127.0.0.1:8200/v1/sys/storage/raft/snapshot -o bao-snapshot.snap
```

Terugzetten:

```bash
kubectl -n <namespace> port-forward statefulset/openbao 8200:8200
bao operator raft snapshot restore -force bao-snapshot.snap
```

`-force` is nodig als de snapshot van een cluster met een andere seal-sleutel komt. Na het
terugzetten draait OPI bij de eerstvolgende verwerking de policies en groepen opnieuw, dus
die hoeven niet uit de snapshot te komen; de SLEUTELS van de teams wel.

## Bijwerken

De versie staat op twee plekken, en ze horen gelijk te blijven: het image in
`openbao/controller/base/statefulset.yaml` en `OPENBAO_IMAGE` in `opi/core/config.py` (het
image van de init container die een pod zijn sleutels geeft). Werk ze samen bij, en kies een
versie die minstens twee weken oud is.

En meet bij een nieuwe versie het formaat in `localStorage` opnieuw, VOORDAT je hem uitrolt:
daar leunt de inlogstap op, en het is intern aan de UI van OpenBao. Zie "Wat er draait".

Een upgrade van OpenBao is een herstart van de ene pod, en dus een korte onderbreking. Met
de statische seal komt hij zelf weer open; `bao status` zegt of hij geinitialiseerd en open
is.
