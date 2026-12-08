# Post-quantum AGE-sleutels (hybride ML-KEM-768 + X25519)

Elke AGE-sleutel die ZAD vanaf nu maakt is hybride post-quantum. Lezen kan beide soorten,
zodat bestaande klassieke sleutels blijven werken zolang ze er zijn.

## Waarom

Alles wat ZAD met age versleutelt gebruikte X25519, en dat is niet bestand tegen een
quantumcomputer. De versleutelde waarden staan in Git, en `zad-deployments` is publiek: wie
ze vandaag bewaart kan ze later openen. Dat is "harvest now, decrypt later", waar de NSA op
02-12-2026 voor waarschuwde. age 1.3 heeft een hybride sleuteltype (ML-KEM-768 naast
X25519), en dat is wat hier wordt gebruikt.

**Wat dit NIET beschermt: de Git-historie.** Opnieuw versleutelen zet een nieuwe waarde
naast de oude; de oude blijft in de historie staan en is net zo leesbaar als eerst. Wie een
langlevend geheim echt uit de wereld wil hebben, moet het geheim zelf vervangen, niet alleen
de sleutel. Dat is een eigen ronde: RijksICTGilde/RIG-Cluster#501.

## Hoe een sleutel eruitziet

| | klassiek | post-quantum |
|---|---|---|
| recipient | `age1...`, 62 tekens | `age1pq1...`, 1959 tekens |
| identity | `AGE-SECRET-KEY-1...`, 74 tekens | `AGE-SECRET-KEY-PQ-1...`, 77 tekens |

Een sleutelbestand van `age-keygen -pq` heeft dezelfde drie regels als eerst (`# created`,
`# public key`, de identity), dus alles wat een sleutel op regelnummer leest (`sed -n '2p'`
en `'3p'` in de Taskfile) blijft werken. Gemeten.

Een bestand kan niet tegelijk naar een PQ- en een klassieke recipient versleuteld zijn; age
weigert dat. Een ingepakte projectsleutel is wel een eigen age-bestand met één recipient, dus
een klassieke KEK om een PQ-projectsleutel (en omgekeerd) werkt. Ook gemeten.

## Wat er waar gebeurt

- **Nieuwe sleutels**: `generate_age_key_pair()` in `opi/utils/age.py` maakt een PQ-paar. Alle
  drie de plekken die een projectsleutel maken (wizard, selfservice, rotatie) lopen daarlangs,
  dus elk nieuw project krijgt er een zonder instelling.
- **Lezen**: `_recipient_from_str` en `_identity_from_str` kiezen op het prefix. `age1pq1` en
  `AGE-SECRET-KEY-PQ-1` gaan naar `pyrage.pq`, de rest naar `pyrage.x25519`.
- **Sleutelbestanden**: `task generate-age-key` en `task sandbox:generate-age-key` gebruiken
  `age-keygen -pq`, en `scripts/key_rotation.py` ook.
- **De projectpagina**: de publieke sleutel staat onder Configuratie & Secrets in een
  `c-secret-field`, dat de waarde op een regel afkapt met een kopieerknop ernaast. 1959
  monospace-tekens zijn ongeveer 15.000 pixels breed, dus zonder die ellipsis loopt de sleutel
  zijn kaart uit. Niet te meten aan de breedte van de pagina: `nldd-page` heeft
  `overflow-x: hidden`, dus de schil kapt de overloop af en de pagina houdt hoe dan ook zijn
  eigen breedte. Meet op de breedte van de `code` tegen zijn veld, zoals
  `tests/e2e/test_lotc_project_tab.py::test_the_long_public_key_stays_inside_its_field`
  (1280 en 400 pixels).
- **sops**: ondersteunt PQ sinds getsops/sops#2033. Gemeten met sops 3.13.2: versleutelen en
  ontsleutelen met een PQ-recipient werkt.

## pyrage komt voorlopig uit onze eigen boom

De module `pyrage.pq` zit nog in geen release. De bron staat daarom in
`operations-manager/python/vendor/pyrage/`; dat is overgenomen code, niet onze eigen. Wat het
is en hoe het weer weggaat staat in `vendor/pyrage/README.md`
(RijksICTGilde/RIG-Cluster#500).

Daardoor heeft een `uv sync` cargo nodig, en wel 1.94 of nieuwer: de `Cargo.toml` van upstream
schrijft een inline tabel over meer regels, en dat parst cargo pas vanaf 1.94. `age` 0.13 zelf
vraagt 1.87. `task requirements-check` houdt beide ondergrenzen vast (age 1.3, cargo 1.94). In
de container staat Rust alleen in de laag die het wheel bouwt en wordt hij in diezelfde laag
weggegooid, dus de eindimage heeft geen cargo of rustc. Die laag haalt rustup op als een op
versie en sha256 vastgepinde `rustup-init` van `static.rust-lang.org`, niet via
`https://sh.rustup.rs`: dat installatiescript is altijd de nieuwste en is dus niet te pinnen,
terwijl elke andere download in dat Dockerfile wel een `sha256sum -c` heeft. De toolchain zelf
staat in `vendor/pyrage/rust-toolchain.toml`, die rustup bij het bouwen leest.

## Een bestaand project omzetten

Een nieuw project heeft meteen een PQ-sleutel; een bestaand project houdt de zijne tot hij
vervangen wordt. Dat gaat per portie met:

```bash
# eerst kijken wat er nog op een klassieke sleutel staat
uv run --project operations-manager/python python scripts/rotate-project-keys-to-pq.py \
    --projects <clone>/projects --limit 1 --dry-run

# en dan die portie echt. Het token komt uit de omgeving, niet uit de regel zelf:
# `read -rs` houdt hem uit de shell-historie.
read -rsp 'platformbeheerder-token: ' ZAD_TOKEN && export ZAD_TOKEN
uv run --project operations-manager/python \
    python scripts/rotate-project-keys-to-pq.py \
    --projects <clone>/projects --base-url https://zad.rijksapps.nl --limit 1
```

Het script is een lus om de bestaande route `:rotate-project-key`
(`features/projectsleutel-vervangen.md`) en bevat geen eigen rotatielogica. `--limit` is
verplicht en heeft geen standaard "alles": elke rotatie verwerkt het project opnieuw, en een
massa-refresh op productie is geen bijproduct dat je per ongeluk aanzet.

**`--limit 1` is de praktijkwaarde.** De route eist een verse step-up, en dat venster duurt
vijf minuten en schuift niet mee (`features/otp-op-de-zad-gebruiker.md`). Een rotatie zelf
duurt langer dan dat, want hij verwerkt het project opnieuw. Een portie van meer dan een
project loopt daarom op het tweede project in een 403 `urn:zad:step-up-required`: het script
doet zelf geen step-up, want dan zou het een OTP-geheim moeten kennen. Een volgende portie
is dus een nieuwe step-up en een nieuwe aanroep.

## Draaiboek voor staging en productie

Per cluster, in deze volgorde, volgens `docs/operations/uitrollen.md`, en nooit tijdens
lopende taken:

1. **De CMP-image uitrollen**, als die is opgehoogd.
2. **De OPI-release** met de vendored pyrage. Bestaande projecten merken niets; nieuwe
   projecten krijgen vanaf dat moment een PQ-sleutel.
3. **De platformsleutel naar PQ**, volgens `features/sops-sleutel-roteren.md` met een sleutel
   uit `age-keygen -pq`: de SOPS-bestanden, de losse waarden, de projectbestanden, de
   ArgoCD-repository-secrets en `--database` voor de versleutelde kolommen. Op staging ook de
   repo `zad-staging-secrets`.
4. **Een nieuwe PQ-KEK** plaatsen en de projectsleutels opnieuw inpakken
   (`set-sops-key-secret.py --target project-kek`, dan `rewrap-project-keys.py`).
5. **Bestaande projecten in porties**, met het script hierboven. Elke portie apart
   afgesproken, en eerst één testproject.

**De terugweg** is bij elke stap dezelfde rotatie terug naar de vorige sleutel. Bewaar die
sleutel dus tot het einde: zolang hij er is, is elke stap omkeerbaar.
