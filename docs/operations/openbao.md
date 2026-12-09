# OpenBao beheren

OpenBao is de vault achter de dienst `vault`: een kluis per project, waarin een team zelf
secrets bewaart. Dit draaiboek gaat over het component, niet over de dienst; die staat in
`features/vault.md`.

Wat waar staat:

| cluster | namespace | adres van de UI | staat aan |
|---|---|---|---|
| sandboxed-local | `rig-system` | `https://vault.sandbox.rijksapp.dev` | ja |
| odcn-staging | `rig-staging-operations` | `https://vault.staging.rijksapp.dev` | nee |
| odcn-production | `rig-prd-operations` | `https://vault.rijksapps.nl` | nee |

De overlays voor de twee ODCN-clusters bestaan, maar zijn niet aangezet, en er staat voor
die clusters ook geen `openbao`-blok in de clusterconfiguratie. De dienst `vault` is daar
dus niet beschikbaar; "Aanzetten op een cluster" hieronder is de hele weg erheen. OpenBao
initialiseert zichzelf en OPI logt in met zijn eigen serviceaccount, dus er is geen token en
geen `bao operator init` met de hand.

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
- Een Deployment `openbao-wall` met oauth2-proxy, twee replica's, als enige weg van buiten.
  Bewust GEEN sidecar in de OpenBao-pods: een haperende sidecar haalt de OpenBao-pod uit de
  interne Service, en die Service is precies wat elke pod-start van een project nodig heeft.
- Een Deployment `openbao-login` met de inlogstap (`images/zad-vault-login`), achter die
  wall. Twee paden gaan daar naartoe in plaats van naar OpenBao: `/zad/vault/<project>` (de
  knop op de projectpagina) en `/ui/vault/auth` (waar de UI een lid met een verlopen token
  naartoe stuurt). De wall geeft hem het id-token van Keycloak mee als
  `Authorization: Bearer` (`--pass-authorization-header`), en hij wisselt dat bij OpenBao in
  voor een vault-token. Zie `images/zad-vault-login/README.md` en `features/vault.md`.

  De inlogstap draagt een NetworkPolicy: alleen de wall komt binnen, en hij gaat alleen naar
  OpenBao en naar DNS.
- Een Ingress met een toelatingslijst van paden. Wat er niet in staat, komt er niet in; de
  administratieve paden van OpenBao zelf (`/v1/sys/policies/`, `/v1/sys/mounts/`,
  `/v1/sys/auth/`, seal, raft) en de andere auth-mounts staan er dus niet op.

  Gemeten (01-12-2026, sandbox):
  - Administratieve paden geven allemaal een 404.
  - Leespaden van de UI krijgen een 401.
  - De wall dient aanmelding met doorstuur naar het realm van ZAD.

  Gemeten (03-12-2026, sandbox, met het realm van ZAD): inloggen in de browser als de
  lokale portaal-admin komt langs de wall, daarna met OIDC in OpenBao zelf, en de UI
  laadt het pad van het project met zijn sleutels erin.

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
Op `sandboxed-local` staat die regel aan; op `odcn` en `odcn-staging` staat hij
UITGECOMMENTARIEERD, want er is een stap die vooraf moet gaan: zonder zijn seal-secret
draait er een StatefulSet die niet opengaat.

1. **De secrets genereren voor dat cluster.** Het gaat om `openbao-seal` en
   `openbao-wall-cookie`, uit de templates in
   `infrastructure/bootstrap/infrastructure/secrets/templates/`:

   ```bash
   task select-cluster
   task generate-infrastructure-secrets-for-cluster
   ```

   Dat schrijft de SOPS-bestanden in `secrets/config/overlays/<cluster>/`. Commit ze.

2. **De regel aanzetten** in `infrastructure/bootstrap/clusters/<cluster>/kustomization.yaml`.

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
   OpenBao met de rol van de inlogstap erop, het Secret `openbao-wall-oidc` dat de wall
   leest, en de ConfigMap `openbao-wall-oauth2-signin` met de inlogkaart van ZAD (uit
   hetzelfde sjabloon als de authorization wall van een project). Daar is geen project voor
   nodig en geen handwerk; voor RC-556 kwam dit alleen langs als er toevallig een project
   met de vault verwerkt werd, en tot die tijd gaf `vault.<cluster>` een 503 omdat de wall
   zonder dat Secret niet start.

   Antwoordt Keycloak of OpenBao nog niet, dan is dat geen fout maar een poging te vroeg:
   OPI probeert het opnieuw met oplopende pauzes (tot een half uur in totaal) en gaat
   ondertussen gewoon door met opstarten. In de log van `operations-manager` is dat te
   volgen op "Platform setup"; lukt het binnen die tijd niet, dan staat er een regel
   `Platform setup of vault did not succeed` en haalt een herstart van de pod het opnieuw.

## Zichzelf initialiseren

Auto-unseal is niet auto-init, maar OpenBao kan het tweede ook zelf: het `initialize`-blok
in `infrastructure/bootstrap/infrastructure/openbao/controller/base/configmap.yaml`. OpenBao
draait die verzoeken EEN keer, meteen nadat het zijn opslag heeft aangelegd, met een
root-token dat het daarna zelf intrekt. Wat het aanlegt:

- de kv-v2-mount op `kv/` (die blijft, voor de projecten die nog verhuizen);
- de ouder-namespace `zad/`, waaronder elk project zijn eigen namespace krijgt;
- de JWT-auth op `jwt/`, met `jwks_url` via de sidecar en de issuer van dit cluster;
- de policy `zad-operations-manager`, het recht van OPI (de inhoud staat in dat bestand);
- de jwt-role `zad-operations-manager`, gebonden op het subject van de OPI-pod.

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

### Een bestaand cluster bijwerken

Het blok draait EEN keer, dus een wijziging erin bereikt een cluster dat al geinitialiseerd
is niet. Voor RC-563 is dat per bestaand cluster EEN stap met de hand: de nieuwe
beheerpolicy van OPI. De ouder-namespace `zad/` hoeft niet met de hand, want die legt OPI
bij het opstarten zelf aan, en de nieuwe policy is precies wat hem dat recht geeft. Zolang
die policy er niet staat, kan OPI geen namespace aanmaken en blijft de vault werken zoals
hij werkte: de oude secrets staan er nog, de verhuizing gebeurt niet, en de knop op de
projectpagina loopt op niets uit.

In de OpenBao-pod zelf kan het niet: het root-token van de initialisatie bestaat niet meer.
De enige weg is het token van OPI, dat `zad-*`-policies mag schrijven. Draai dus uit de
OPI-pod, met zijn eigen connector:

```bash
kubectl --context <context> -n <operations-namespace> exec deploy/operations-manager -- \
  sh -c 'cd /app && PYTHONPATH=/app python -c "
import asyncio
from opi.manager.vault_manager import vault_connector
async def main():
    c = vault_connector()
    print(await c.read_policy(\"zad-operations-manager\"))
asyncio.run(main())
"'
```

Wat er moet komen te staan, is de HCL uit het `initialize`-blok in
`infrastructure/bootstrap/infrastructure/openbao/controller/base/configmap.yaml`. Dat bestand
IS de bron; kopieer hem daaruit en schrijf hem met `write_policy` terug op dezelfde manier:

```bash
kubectl --context <context> -n <operations-namespace> exec deploy/operations-manager -- \
  sh -c 'cd /app && PYTHONPATH=/app python -c "
import asyncio
from opi.manager.vault_manager import vault_connector
HCL = \"\"\"<de HCL uit de ConfigMap>\"\"\"
async def main():
    await vault_connector().write_policy(\"zad-operations-manager\", HCL)
asyncio.run(main())
"'
```

Herstart daarna de pod van `operations-manager`, of wacht op de eerstvolgende verwerking van
een vault-project: OPI legt dan de ouder-namespace `zad/` aan en verhuist de secrets.

Het teken dat de stap gezet is: bij de eerstvolgende verwerking van een vault-project meldt
de log van `operations-manager` dat de secrets verplaatst zijn naar de eigen namespace, en de
knop "Vault openen" zet een lid in `zad/<project>`.

Daarna kunnen de twee regels op `kv/metadata/projects/*` en `kv/data/projects/*` uit de
beheerpolicy. Ze staan er alleen voor de eenmalige verhuizing; is die op elk cluster gedaan en
staat er niets meer onder dat prefix, dan horen ze eruit, uit de ConfigMap EN met de hand uit
de policy van elk bestaand cluster.

Gemeten (08-12-2026, sandbox): met alleen `create` weigert OpenBao een schrijfactie op een
sleutel die al bestaat met een 403, want dat is voor hem een UPDATE. Die grens is dus door de
ACL afgedwongen en niet alleen door de check-and-set die OPI meestuurt.

Het audit device hoeft niet aangezet te worden: het staat declaratief in dezelfde
configuratie (`audit "file" "to-stdout"`), en OpenBao 2.7.2 weigert `bao audit enable` juist
met de melding dat het declaratief moet. De auditregels komen dus in de gewone log van de pod.

### Secrets die nog onder het prefix in de root staan

Tot RC-563 stond de map van een project als prefix in de root (`kv/projects/<project>/`).
OPI verhuist elk secret daaruit bij de eerstvolgende verwerking naar de eigen namespace van
het project, schrijft eerst en verwijdert het oude pas als het nieuwe er staat.

Lukt dat voor een secret niet omdat de namespace het al heeft (OPI mag aanmaken en niet
bijwerken), dan blijft het oude STAAN en zegt de log hoeveel het zijn:

```
Vault van project '<project>': N secret(s) staan nog in de oude opzet en bestaan al in de namespace
```

Dan is het een stap met de hand, voor iemand die de vault van dat project mag lezen en
schrijven (`developer` of `ops` in het project), niet voor OPI:

1. open in de vault-UI de root-namespace en het pad `kv/projects/<project>/`;
2. kopieer per secret de regels naar het secret met dezelfde naam in `zad/<project>/kv`;
3. verwijder het oude secret (Delete secret, inclusief alle versies).

### Sleutels van de oude opzet die blijven staan

Tot RC-561 was elke sleutel een eigen secret (`projects/<p>/<SLEUTEL>`) met de waarde in een
veld `value`. Bij de eerste verwerking na die release verhuist OPI die sleutels naar het
secret `alle-deployments`, en verwijdert het de oude pas als de nieuwe er staat.

Dat lukt alleen als `alle-deployments` nog niet bestond, want OPI mag een secret aanmaken en
niet bijwerken. Bestond het al (iemand maakte het zelf aan, of een eerdere ronde liep half),
dan blijven de oude sleutels staan en zegt de log van OPI hoeveel het zijn:

```
Vault van project '<project>': N sleutel(s) in de oude opzet, maar 'alle-deployments' bestaat al
```

Dan is het een stap met de hand, en die hoort bij iemand die de vault van dat project mag
lezen en schrijven (`developer` of `ops` in het project), niet bij OPI:

1. open de projectmap in de vault-UI;
2. open elk secret met een naam in hoofdletters en kopieer de waarde uit het veld `value`
   naar een regel met diezelfde naam in `alle-deployments`;
3. verwijder het oude secret (Delete secret, inclusief alle versies).

Een oud secret dat alleen een veld `zad-nog-in-te-vullen` heeft, is een placeholder van
RC-557 zonder waarde: die kan zonder meer weg.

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

Wat die role mag, staat in de policy `zad-operations-manager` in het `initialize`-blok van
de ConfigMap. Let op de regels op `zad/+/kv/data/*` en `zad/+/kv/metadata/*`: dat IS
leesrecht op de waarden in de kluis van elk project. Het is de bewuste uitzondering voor de
export bij het verwijderen van een project, en het is detectie en geen preventie dat OPI er
niets anders mee doet. Zie het risico-hoofdstuk in `features/vault.md`.

Buiten `zad/` reikt die policy niet: de root, de ouder-namespace zelf en elke andere
namespace zijn dicht (gemeten op 2.7.2, RC-562). De twee regels op `kv/*/projects/*` zijn de
uitzondering, en die zijn er alleen voor de eenmalige verhuizing hierboven.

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
