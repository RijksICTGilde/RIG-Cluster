# Een deployment herstarten

## Wat het is

Een knop "Deployment herstarten" op het acties-blok van de deploymentpagina. Hij vervangt
de pods van elk component van die deployment, zoals `kubectl rollout restart` dat doet. Er
verandert niets in Git: geen commit in de deployments-repo, geen wijziging van het
projectbestand.

## Waarvoor

Een pod leest sommige input alleen bij het starten, zoals de keys uit de vault. Verandert
die input buiten ZAD om, dan merkt de draaiende pod het niet. Voor dat geval, en voor elk
ander geval waarin een herstart nodig is, is dit de knop. Herverwerken (de knop ernaast)
doet iets anders: dat rendert de manifests opnieuw en laat ArgoCD synchroniseren.

## Wie mag het

De regel `deployment.restart` in `opi/core/authz/rules.py`, dezelfde scopes als
verwijderen:

| rol | niet-productie | productie |
|---|---|---|
| `developer`, `developer-ci` | mag | - |
| `ops` | (via de stapeling) | mag, met een verse step-up |

De step-up op productie is `StepUpAction.DEPLOYMENT_RESTART`: een herstart onderbreekt de
applicatie zolang de rollout duurt. De volledige matrix staat op `/rollen`, zie
[rollen-en-rechten.md](rollen-en-rechten.md).

Elke herstart levert een auditrij op, toegestaan of geweigerd, met de actor, het project
en de deployment. Dat komt van de `@action(Action.DEPLOYMENT_RESTART)` op de route; zie
[audit.md](audit.md).

## Wat je na de klik ziet

Per component wat de herstart deed:

- **Herstart**: de pods van dit component worden vervangen.
- **Slaapt**: het component staat op nul replicas (slaapstand, of uitgezet). Er is niets
  herstart, en een herstart wekt het niet.
- **Nog niet uitgerold**: het cluster antwoordde NotFound op deze Deployment, dus hij
  staat er echt niet. Verwerk de deployment eerst.
- **Niet herstart**: de Kubernetes-API gaf geen antwoord, op de leesactie of op de
  herstart zelf. Gold dat voor elk component, dan antwoordt de route met een fout in
  plaats van met een groene melding.

Een tijdelijke weigering van de API-server wordt binnen tien seconden opnieuw geprobeerd
(`_RESTART_RETRY_SECONDS` in `opi/connectors/kubectl.py`). Een storing die daarna nog
staat, is "Niet herstart" en nooit "Nog niet uitgerold": dat verschil bepaalt of je het
opnieuw probeert of eerst de deployment verwerkt.

Staat de deployment op een ander cluster dan dit exemplaar beheert, dan herstart hij niets
en antwoordt de route met een fout: alleen het exemplaar van dat cluster kan er pods
vervangen.

## Hoe het loopt

- `restart_deployment` in `opi/services/deployment_restart.py` is de operatie. Hij staat
  buiten de dienstencatalogus, want hij hoort bij geen enkele dienst: een inkomend event
  van een ander systeem roept hem net zo goed aan
  ([inkomende-events.md](inkomende-events.md)). Zonder `components` herstart hij alle
  componenten van de deployment.
- Hij leest het aantal replicas uit het cluster (`get_deployment_status`) en niet uit het
  projectbestand: dat is wat zegt of er iets te herstarten valt, wat het component ook op
  nul zette. Die leesactie antwoordt met een lege lijst zodra ze faalt, dus een component
  dat er niet in staat wordt nog eens apart gecontroleerd met `resource_exists`, dat
  "bestaat niet" en "ik weet het niet" uit elkaar houdt.
- De herstart zelf gaat via `KubectlConnector.restart_deployment`, dus via de connector en
  niet via een eigen subprocess. De Deployment heet `generate_unique_name(deployment,
  component)` in de namespace van het project.
- De route is `POST /projects/{project}/restart-deployment/{deployment}` in
  `opi/web/router.py`, met de bevestiging via de gedeelde weg
  ([project-action-confirmations.md](project-action-confirmations.md)). Er is geen
  API-endpoint; dat komt als iemand erom vraagt.

## Rechten op het cluster

OPI patcht de pod-template van de Deployment, dus de service account heeft `patch` op
`deployments` nodig. Op de sandbox staat die regel in
`bootstrap/rig-system/kustomize/operations-manager/overlays/sandboxed-local/cluster-role.yaml`;
op ODCN geeft Capsule de admin-rechten op elke tenant-namespace al, en de blueprint
ernaast houdt dezelfde regel voor de parity.

ArgoCD draait de `restartedAt`-annotatie niet terug: hij staat niet in Git en niet in de
last-applied-configuration, dus hij valt buiten wat ArgoCD beheert. De restart-actie van
ArgoCD zelf doet precies dezelfde patch.
