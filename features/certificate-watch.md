# Certificaten die blijven hangen: de certificate watch

## Wat het is

Een watch in OPI die elke vijf minuten de Certificates en Challenges van cert-manager in de
eigen namespaces leest, en via ntfy meldt wat langer dan vijftien minuten niet rond komt. Eén
melding per object per incident; komt het object weer in orde, dan staat de melding weer op
scherp. Lukt het lezen niet, dan is dat zelf een melding.

## Waarom

`fundament.rijks.app` (project fp-unj) was op productie zo'n 19 uur onbereikbaar, en niemand
zag het tot een gebruiker het meldde. De keten: bij een renewal maakte cert-manager voor de
http01-challenge een solver-ingress voor dezelfde host als de app-ingress, maar zonder
`external-dns.alpha.kubernetes.io/target`. external-dns zag twee verschillende targets voor
één naam, kon geen gewenste waarde bepalen en haalde met `--policy=sync` het record weg.
Zonder DNS faalt de challenge, blijft de solver-ingress staan en blijft het record weg: een
deadlock die zichzelf in stand houdt.

Die oorzaak is weg, zie hieronder. Deze watch dekt wat de volgende oorzaak ook is: een
certificaat dat niet rond komt, is binnen een kwartier bekend.

## De solver-ingress valt buiten external-dns

external-dns draait met
`--label-filter=acme.cert-manager.io/http01-solver!=true`
(`infrastructure/bootstrap/infrastructure/external-dns/controller/base/deployment.yaml`), dus
hij leest de tijdelijke solver-ingress van cert-manager niet meer. Die label
(`SolverIdentificationLabelKey`) zet cert-manager zelf op de solver-ingress en de solver-pod;
de netwerkregels van het platform selecteren er al op. De `!=`-operator laat objecten
zonder die label door, dus elke gewone ingress wordt nog steeds gelezen. De vlag staat in de
base, zodat beide overlays hem erven en een nieuwe issuer er niet aan hoeft te denken. Zie
ook [External Domains en Let's Encrypt](external-domains-letsencrypt.md).

## Hoe het werkt

```
kubectl get certificates.cert-manager.io --all-namespaces -o json
kubectl get challenges.acme.cert-manager.io --all-namespaces -o json
```

Op ODCN loopt dat over de Capsule Proxy, dus OPI ziet precies de namespaces van zijn eigen
tenant. Een geval is:

- een Certificate waarvan de conditie `Ready` niet `True` is en waarvan de
  `lastTransitionTime` meer dan vijftien minuten oud is (zonder conditie telt de
  `creationTimestamp`);
- een Challenge met een `status.state` anders dan `valid` en een `creationTimestamp` ouder
  dan vijftien minuten.

De push heet `ZAD <cluster>: certificaat komt niet rond`, prioriteit `high`, en noemt per
regel de namespace, de naam, de DNS-naam en de `reason` of `message`. Geen inhoud van een
secret: alleen namen en status. Elke geslaagde ronde logt een INFO-regel met de aantallen,
zodat te zien is dat hij kijkt.

Lukt een ronde niet (exitcode, parsefout, geen kubectl-verbinding), dan logt de watch een
WARNING en pusht `ZAD <cluster>: kan certificaten niet lezen`, eenmalig tot een ronde weer
lukt. "We konden niet kijken" mag niet lezen als "er is niets aan de hand".

De dedup staat in het geheugen van het proces. Een herstart van OPI kan een melding dus
herhalen; dat is goed genoeg voor een watch die er is om een storing van uren te vangen.

## Configuratie

| Instelling | Standaard | Betekenis |
|---|---|---|
| `CERTIFICATE_WATCH_ENABLED` | `false` | Zet de watch aan |
| `LOGWATCHER_NTFY_TOPIC` | leeg | Zonder topic is er geen meldroute, en start de watch niet |

Aan in de overlays `odcn-production` en `odcn-staging`. Uit op de sandbox: daar staat
cert-manager alleen als lege Issuer-CRD zonder controller, dus er zijn geen Certificates om
te lezen.

## Afhankelijkheden

- `opi/runtime/periodic/certificate_watcher.py`, gestart in `opi/server.py`
- `opi/connectors/kubectl.py` voor het lezen, `opi/connectors/ntfy.py` voor de push
- Leesrechten (`get`, `list`) op `certificates.cert-manager.io` en
  `challenges.acme.cert-manager.io`. Op ODCN geeft de `admin`-rol die Capsule per
  tenant-namespace aan `namespace-manager` bindt ze al (gemeten op 20 december 2026). Op de
  sandbox staan ze in de ClusterRole `namespace-manager`, met dezelfde regel in de blueprint.
  Ontbreken ze toch, dan meldt de watch dat als leesfout.
