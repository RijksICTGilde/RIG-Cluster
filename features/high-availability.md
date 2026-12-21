# Hoge beschikbaarheid: meer instanties per component, verdeeld over nodes

Een afnemer zet per deployment een schakelaar om, en elk component dat het kan draait twee instanties: verdeeld over verschillende nodes, met een rollende uitrol die er eerst een bij zet en een PodDisruptionBudget dat het cluster er bij onderhoud maar een tegelijk laat weghalen. Wie het per component anders wil, zet daar zelf een aantal neer.

## Waarom

Op 9 december 2026 gaven WIES en ZAD vanaf 16:09 ongeveer een kwartier een 503, tijdens onderhoud aan het ODCN-cluster. De meeste workloads draaiden met een replica. Een node drain loopt via de Eviction API en kent geen surge: de vervangende pod start pas nadat de oude weg is, en duurde die middag het ophalen van de image lang (RCR gaf herhaaldelijk `DeadlineExceeded`), dan duurde de onderbreking net zo lang.

Een PodDisruptionBudget op een enkele pod start geen tweede pod, en ODCN weigert hem (Kyverno `pdb-maxunavailable`, `pdb-minavailable-check`). Een lange preStop helpt niet als het ophalen langer duurt dan de preStop. Twee instanties die al draaien is de enige oplossing die niet van de pulltijd afhangt.

## Hoe je het aanzet

1. Kies de dienst **Hoge beschikbaarheid** op projectniveau. Dat is een eenmalige keuze; er is geen vinkje per component, want de keuze per component is het aantal zelf.
2. Zet in **Deployment bewerken** de schakelaar **Hoge beschikbaarheid** aan. Typisch alleen op de productie-deployment. Elk component van die deployment dat het kan draait dan twee instanties.
3. Wil je een component anders, kies dan bij dat component bij **Aantal instanties** een waarde uit de lijst. De lijst biedt de waarden die de declaratie toestaat, nu 1 en 2, plus **Volgt de deployment** als lege keuze; een waarde wint van de schakelaar.

De schakelaar staat in het projectbestand op `deployments[*].services[high-availability].config.enabled`, het aantal per component op `deployments[*].components[*].services.high-availability.config.instances`. Dat aantal is begrensd op 1 tot 2. Die grens zit op het type (`IntegerSetting` in `opi/services/catalog/high_availability/instances.py`), dus elke schrijfweg weigert een andere waarde: de wizard, de modal, de config-API en een projectbestand dat via de projects-repo binnenkomt. De keuzelijst in het formulier komt uit diezelfde declaratie (`InstancesOptionsProvider`), dus een hogere bovengrens verlengt de lijst vanzelf. Beide velden zijn ook via de config-API te zetten, op de deploymentlaag en op de deployment-componentlaag.

Een schakelaar die je niet aanraakt of uitzet schrijft niets: geen `enabled: false` en geen leeg entry in elke deployment bij elke save.

Er is **geen approval** voor. De bovengrens van 2 en de conflictcheck hieronder zijn de enige poorten, en het quotum van de tenant is de enige rem op de resources. Een eenmalige approval per project kan later via `service_use_approval()`; alles wat de dienst aanzet leest uit een plek, dus daar hoort dan een `is_approved` bij.

### Welk aantal geldt

| `instances` op het component | schakelaar op de deployment | permanente opslag (RWO) | resultaat |
|---|---|---|---|
| leeg | uit of afwezig | maakt niet uit | 1 |
| leeg | aan | nee | 2 |
| leeg | aan | ja | 1, de kaart **Instanties** zegt waarom; opslaan lukt |
| 1 | aan | maakt niet uit | 1 |
| 2 | maakt niet uit | nee | 2 |
| 2 | maakt niet uit | ja | opslaan geweigerd |

Bestaande projectbestanden met een 2 op een component werken precies zoals ze deden; er is geen datamigratie.

## Wat de deploymentpagina laat zien

- De kaart **Instanties** noemt per component het aantal dat echt rendert, met de bron erbij: `deployment` (het volgt de schakelaar), `eigen waarde`, of de reden waarom het component op een blijft.
- De deploymentkaart krijgt de tag **HA** zodra minstens een component van die deployment echt meer dan een instantie draait. De tag draagt als hover het aantal per component (`web: 2 instanties, worker: 1 instantie`); een eigen infoblok eronder is er niet, want dat zou hetzelfde twee keer zeggen. Staat de schakelaar aan terwijl alles door opslag op een blijft, dan is er geen tag: die zou het tegenovergestelde zeggen van wat er draait.

## Wat er in de manifesten verandert

Alleen boven een instantie. Op 1 instantie zijn de manifesten byte-identiek aan wat ze zonder de dienst waren.

| veld | waarde |
|---|---|
| `spec.replicas` | het aantal instanties |
| `spec.strategy.rollingUpdate` | `maxSurge: 1`, `maxUnavailable: 0`: eerst een pod erbij, dan pas een oude weg |
| `spec.template.spec.topologySpreadConstraints` | `maxSkew: 1` op `kubernetes.io/hostname`, `whenUnsatisfiable: DoNotSchedule` |
| een PodDisruptionBudget per component | `maxUnavailable: 1`, dezelfde selector als de Deployment |

De spreiding gebruikt bewust **geen** `matchLabelKeys` en `nodeTaintsPolicy`: die vragen Kubernetes 1.27, de versie van ODCN is niet gemeten, en een veld dat de apiserver niet kent geeft een blijvende diff in ArgoCD. De velden die er wel staan bestaan sinds 1.19 en werken op elk clustertype gelijk.

Zonder `matchLabelKeys` telt de spreiding tijdens een uitrol de pods van de oude ReplicaSet mee. Met `maxSurge: 1` en `maxSkew: 1` blijft dat schedulebaar op twee of meer nodes; na de uitrol zijn de oude pods weg.

De PodDisruptionBudget komt op elk clustertype mee, zonder vlag in `cluster_config.py`: ODCN laat een budget met `maxUnavailable: 1` op twee replica's toe, en weigert alleen een budget op een enkele pod. `PodDisruptionBudget` staat al op de `resourceInclusions` van alle drie de ArgoCD-overlays, dus hij wordt ook echt uitgerold.

## De grens bij permanente opslag

Een volume op dit platform is `ReadWriteOnce` (`get_storage_access_modes()`), en dat hangt aan een node. Een component met permanente opslag kan daarom maar een pod hebben. De dienst **Permanente opslag** zegt dat zelf, in dezelfde haak als waarin hoge beschikbaarheid om een tweede pod vraagt, en het opslaan wordt geweigerd met een melding die beide kanten noemt:

> component 'web' in deployment 'productie': high-availability vraagt 2 instanties, maar persistent-storage verdraagt geen tweede pod: een permanent volume op dit cluster kan maar aan een pod tegelijk hangen

Die weigering geldt voor een **eigen** aantal 2 op zo'n component: dat is een uitspraak over dit ene component. De schakelaar van de deployment vraagt het voor alle componenten tegelijk, en wijkt daarom (`PodShapeAnswer.preferably`): het component met opslag blijft op een pod met `Recreate`, het opslaan lukt, en de kaart **Instanties** zegt waarom.

De weigering van een eigen aantal werkt in beide richtingen: hoge beschikbaarheid aanzetten op een component met opslag, en opslag toevoegen aan een component met hoge beschikbaarheid, lopen door dezelfde regel. Staat het conflict toch in een bestaand projectbestand, dan rendert het met een pod en `Recreate`, met een log: twee pods op een RWO-volume lopen anders vast op multi-attach. Komt er een cluster met `ReadWriteMany`, dan geeft de opslagdienst geen bezwaar meer en werkt hoge beschikbaarheid met opslag zonder codewijziging.

Tijdelijke schijfruimte (emptyDir) is geen bezwaar: elke pod krijgt zijn eigen volume.

## Wat je applicatie moet kunnen

Twee instanties naast elkaar, op dezelfde database en opslag. Dat vraagt drie dingen, en ze staan ook in de help van de dienst: geen sessies alleen in het geheugen, geen interne planner die maar een keer mag lopen, en geen staat op de schijf van de pod.

## Slaapstand, uitzetten en herstarten

Geen conflict, en geen wijziging in die diensten:

- **slaapstand**: een slapende deployment gaat naar nul pods, een wakende komt terug op zijn normale aantal (dus 2). Het wekken is klaar bij de eerste Ready pod; dat is bewust zo, want dan is de applicatie weer bereikbaar.
- **uitgezet** (deployment-shutdown): nul pods, en dat wint van alles.
- **herstarten** (de knop, en een herstart door een vault-wijziging): dat zet een annotatie op de pod-template, en met twee instanties en `RollingUpdate` is dat een herstart zonder onderbreking.

Het aantal pods komt bij nul uit een plek: `collect_deployment_state(...).expects_no_application_pods`, het feit dat de diensten zelf melden. De manifestbouw noemt geen enkele dienst meer bij naam.

## Als een instantie er niet bij kan

Twee gevallen, met dezelfde uitkomst: de instanties die er zijn blijven draaien, en ZAD zegt waarom de andere er niet is.

- **Het quotum van de tenant is vol.** Op ODCN telt de Capsule `GlobalCustomQuota` de requests van alle projecten van de tenant samen, en twee instanties verdubbelen de requests van het component inclusief zijn sidecars (de firewall, de inlogmuur). Tijdens een uitrol komt er door `maxSurge: 1` tijdelijk nog een pod bij. OPI kan dat quotum niet vooraf lezen (het service account krijgt op `gcq` een lege lijst, zie `opi/runtime/periodic/capacity_watcher.py`), dus er is bewust geen weigering vooraf. De ReplicaSet krijgt dan `FailedCreate` met `exceeded quota`, en de melding in de health en in de taakuitkomst heet **Quotum van de tenant is vol**.
- **Geen node met ruimte.** De scheduler laat de pod Pending met `Unschedulable`, en de melding noemt die reden.

De detectie leest de `ReplicaFailure`-conditie van de huidige ReplicaSet en de `PodScheduled`-conditie van de pod (`opi/services/oom_watcher.py`), dus van de objecten zelf en niet uit een tweede event-lezer. Ze wordt alleen gemeld als er wel een pod van dit component Ready is: een component waar nog niets draait is een gewone uitrol die bezig is, en die heeft zijn eigen melding.

Een component dat met minder instanties draait dan gevraagd is een **waarschuwing**, niet een mislukte sync: de applicatie is bereikbaar. De deployment wordt wel als unhealthy gemeld, en de rij in `component_failures` noemt de oorzaak met de woorden van het cluster.

## Weinig nodes

Op een cluster met precies twee schedulebare nodes kan de vervangende pod tijdens een drain Pending blijven: de gecordonde node telt mee als domein, en `DoNotSchedule` laat de pod dan wachten. Een pod draait dan door, en dat is het moment waarvoor hoge beschikbaarheid bestaat. ODCN heeft meer workernodes.

Op de sandbox (kind, een node) is de skew altijd 0 en is de spreiding geen beperking. De sandbox bewijst dus dat de pods starten, niet dat ze spreiden; dat laatste staat in de golden manifests (`tests/golden/manifests/deployment-high-availability.golden.yaml`).

## Waar het staat

| onderdeel | plek |
|---|---|
| de dienst | `opi/services/catalog/high_availability/` |
| het aantal, de schakelaar en de grens | `opi/services/catalog/high_availability/instances.py` |
| de afleiding van aantal en strategie | `opi/services/pod_shape.py` |
| de haak die elke dienst krijgt | `Service.pod_shape` in `opi/services/catalog/base.py` |
| het bezwaar van permanente opslag | `opi/services/catalog/persistent_storage/__init__.py` |
| de PodDisruptionBudget | `manifests/pod-disruption-budget.yaml.jinja` |
| spreiding en surge | `manifests/deployment.yaml.jinja` |
| de melding bij een vol quotum | `opi/services/event_interpreter.py` |

## Wat er bewust niet is

- meer dan 2 instanties;
- een approval per project (de bovengrens is de poort);
- hoge beschikbaarheid voor ZAD zelf, dat is apart werk;
- een weigering vooraf als het quotum vol is.
