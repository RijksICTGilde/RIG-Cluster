# zad-vault-login

De inlogstap voor de vault van een project. Hij staat achter de authorization wall van de
vault, op dezelfde hostnaam, en zorgt dat een lid na Keycloak meteen in de vault van zijn
project staat: geen inlogscherm van OpenBao, geen keuze van een inlogmethode, geen pad en
geen namespace typen.

## Waarom een eigen pod en niet OPI

OPI heeft geen toegang tot de waarden in een vault, en hoort ook geen tokens van gebruikers
te zien. Daarom is dit een eigen Deployment naast de wall, net zoals de wall zelf er een is;
het manifest staat in
`infrastructure/bootstrap/infrastructure/openbao/controller/base/login-deployment.yaml`.

## Hoe het werkt

1. De wall heeft de bezoeker al aangemeld bij Keycloak en stuurt het id-token mee als
   `Authorization: Bearer`. Een token dat een client zelf meestuurt komt er niet langs: de
   wall zet die header met `preserveRequestValue: false`, dus de waarde van de client wordt
   eerst weggegooid.
2. De inlogstap wisselt dat token server-side bij OpenBao in op de jwt-rol van de wall. Hij
   valideert zelf niets: OpenBao controleert de issuer en de audience.
3. Het antwoord is EEN pagina die het token neerzet waar de UI van OpenBao het bewaart
   (`localStorage`) en doorstuurt naar de namespace van het project. Het token staat dus
   alleen in de body van het antwoord aan de ingelogde bezoeker, nooit in een URL.

Het doel van de doorsturing wordt altijd opgebouwd uit een vaste vorm met een projectnaam
die aan het patroon van een ZAD-project voldoet. Een `?namespace=` of `?redirect=` uit het
verzoek kan daar niets aan veranderen.

## Routes

| Route | Gedrag |
| --- | --- |
| `GET /zad/vault/<project>` | De inlogstap. Dit is waar de knop "Vault openen" op de projectpagina naartoe wijst |
| `GET /zad/vault` | Zonder project: de uitlegpagina met de link naar ZAD, status `400`. De wall stuurt ook de kale ingang van de vault hierheen (`/`, `/ui` en `/ui/`), zodat die niet op het inlogscherm van OpenBao uitkomt |
| `GET /ui/vault/auth` | Hetzelfde als de eerste, met het project uit `?namespace=zad/<project>`. Hier komt een lid terecht dat op "Reauthenticate" klikt als zijn token verlopen is |
| `GET /healthz` | Altijd `200` (liveness en readiness) |

## Omgevingsvariabelen

| Variabele | Beschrijving |
| --- | --- |
| `OPENBAO_ADDR` | Verplicht. Het adres van OpenBao binnen het cluster, bijvoorbeeld `http://openbao:8200` |
| `OPENBAO_AUTH_MOUNT` | De auth-mount waarop het id-token wordt ingewisseld (standaard `oidc`) |
| `OPENBAO_ROLE` | De rol op die mount (standaard `zad-wall`) |
| `OPENBAO_KV_MOUNT` | De kv-mount in de namespace van een project (standaard `kv`) |
| `OPENBAO_NAMESPACE_PARENT` | De namespace waaronder de projecten hangen (standaard `zad`) |
| `ZAD_URL` | Het portaal, voor de pagina die een bezoeker zonder project krijgt |
| `PORT` | De poort (standaard 8080) |

De mount en de rol maakt OPI aan bij het opstarten (`ensure_platform_setup` in
`opi/manager/vault_manager.py`), dus deze namen horen gelijk te zijn aan `OIDC_MOUNT` en
`WALL_ROLE` daar.

## Het formaat in localStorage

De naam en de vorm van de `localStorage`-entry zijn intern aan de UI van OpenBao
(`ui/app/services/auth.js`). Bij een nieuwe versie van OpenBao hoort dat opnieuw gemeten te
worden; zie `docs/operations/openbao.md`. De toets
`TestLoginPlantsTheTokenAndGoesToTheProjectNamespace` legt vast wat deze versie neerzet.

## Base image

`gcr.io/distroless/static-debian12:nonroot`. Statische `CGO_ENABLED=0`-binary, draait als
UID 1001, geen schrijfbare paden.

## Bouwen en publiceren

```bash
# Go-toetsen, zonder Docker
cd images/zad-vault-login && go vet ./... && go test ./...

# Lokale build
docker build -t zad-vault-login:test images/zad-vault-login/

# Bouwen en publiceren naar GHCR
task publish-vault-login
```

De task publiceert onder de tag die `login-deployment.yaml` pint, plus `latest`. Verhoog voor een nieuwe versie eerst de tag in dat manifest, anders overschrijf je de versie die de clusters al draaien.
