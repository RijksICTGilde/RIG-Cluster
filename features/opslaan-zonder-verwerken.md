# Opslaan zonder verwerken (`rollout=false`)

In de opbouwfase van een project wil je tien dingen achter elkaar toevoegen en daarna
één keer verwerken, niet tien keer een volledige uitrol uitlokken. Elk v2-endpoint dat
normaal het project verwerkt accepteert daarom `rollout=false`.

## Wat het doet

```
PUT /api/v2/projects/{project}/services/keycloak/config/project?rollout=false
  -> de wijziging is gevalideerd, opgeslagen en gecommit in het projectbestand
  -> geen manifestgeneratie, geen provisioning, niets naar het cluster

POST /api/v2/projects/{project}/:refresh
  -> nu wel, in een keer, voor alles wat je hebt opgespaard
```

Standaard blijft verwerken. Wie niets meegeeft krijgt exact het gedrag van daarvoor;
dit is een uitzondering die je aanvraagt, geen instelling die je vergeet.

## Waar het wel en niet mag

| Endpoint / taaktype | `rollout=false` |
|---|---|
| de routes die het projectbestand wijzigen: de upsert, componenten, diensten en hun config, de values, de schemas, de bijlagen en de image | ja: de write gebeurt in het verzoek, en de uitroltaak meldt de overgeslagen ronde (antwoord 202) |
| `create_project` | ja: een project zonder deployments heeft niets uit te rollen; `POST /api/v2/projects` zet de vlag zelf en biedt hem niet aan |
| `refresh_project`, `refresh_deployment` | nee: verwerken is de hele handeling |
| `delete_deployment` | nee: verwijderen haalt clusterbronnen weg; een refresh verwerkt wat het projectbestand declareert en zou de verwijdering nooit alsnog uitvoeren |
| `clone_database`, `clone_bucket` | nee: die werken rechtstreeks op het cluster en schrijven niets in het projectbestand |

Waar het niet mag wordt de vlag **geweigerd** met HTTP 422 en de reden erbij, niet stil
genegeerd. De indeling staat in `opi/services/tasks/task_rollout.py` (`DEFERRABLE_TASK_TYPES` en
`NON_DEFERRABLE_REASONS`); een taaktype dat in geen van beide staat wordt door een test
gemeld.

## Wat je terugkrijgt

De taakuitkomst zegt wat er niet gebeurd is, zodat een script het weet zonder de
documentatie te lezen:

```json
{
  "status": "success",
  "processing": {
    "status": "skipped",
    "reason": "rollout_disabled",
    "message": "Change saved to the project file; not rolled out because rollout=false ..."
  }
}
```

`status: "skipped"` bestond al voor "er was niets te doen" (een `clear` die niets vond,
een dienst die al geselecteerd was). De `reason` onderscheidt de twee: alleen een
uitgestelde uitrol draagt `rollout_disabled`.

In de voortgang van de taak verschijnt geen verwerkingsstap; in plaats daarvan staat er
één afgeronde stap **"Uitrol overgeslagen (rollout=false)"**.

## De drift zichtbaar maken

Een projectbestand dat vooruitloopt op het cluster is gevaarlijker dan een trage uitrol,
want een trage uitrol merk je. Daarom:

- **Projectdetailpagina**: boven de tabs een waarschuwing zodra er onverwerkte
  wijzigingen liggen, met het aantal, sinds wanneer de oudste wacht, en de knop
  "Nu verwerken" (dezelfde bevestiging als "Project herverwerken").
- **API**: `GET /api/v2/projects/{project}/pending-rollout` geeft
  `{project, count, failed, since, task_types, rollout_in_progress}`. Dit is wat een CLI of
  script kan pollen.

### Een mislukte uitrol is dezelfde drift (RC-585)

Een `rollout_project`-taak die mislukt, heeft zijn wijziging wel opgeslagen (de route schrijft
in het verzoek zelf) en daarna niet uitgerold. Dat is precies dezelfde drift, dus hij telt mee
in `count`, met dezelfde knop als uitweg. `failed` zegt hoeveel van `count` een mislukte uitrol
is, zodat de melding en zad-cli "uitrol mislukt" kunnen onderscheiden van "bewust niet
uitgerold". Het predicaat leest de kolommen `task_type`, `status` en `affects_deployments`, dus
het blijft kloppen nadat het opruimen de payload heeft geleegd. Een lege scope telt niet mee:
die wijziging gaf het cluster niets te doen.

Een taak probeert zijn ronde eerst zelf opnieuw. Levert de verwerking een fout op die van het
platform komt (`PLATFORM_FAILURES`, waar `KubectlConnectionError` nu bij hoort), dan gaat de
ronde opnieuw met een oplopende wachttijd van 30, 60, 120 en 120 seconden, elke keer met een
verse `ProjectManager`. Een storing van een minuut, zoals een kubectl-verbinding die wegvalt,
breekt de uitrol dus niet meer af. Een fout die niet van het platform komt (een image dat niet
bestaat, een validatiefout) wordt niet opnieuw geprobeerd. Dekt een nieuwere taak deze scope,
dan geeft de taak de ronde aan hem over. Na de laatste poging eindigt de taak als `failed`, en
dan is hij zichtbaar via `count` en `failed`. Een nieuwe poging begint niet meer zodra de taak
een kwartier bezig is: een ronde kan zelf een connector-timeout duren, en de worker kapt een
taak af na `TASK_WORKER_MAX_DURATION` (30 minuten).

### Een geannuleerde uitrol ook

Een `rollout_project`-taak die wordt geannuleerd heeft net zo goed opgeslagen en niet
uitgerold, dus hij telt op dezelfde manier mee in `count`. Hij telt niet in `failed`: er
ging niets mis, er is om de stop gevraagd. Hetzelfde predicaat dekt beide statussen.

Een geannuleerde uitrol neemt de wachtende uitrollen mee die hij bij het claimen
wegstreepte (`features/task-supersede.md`). Dat kan omdat wegstrepen `covers()` eist: zijn
scope omvat die van elke weggestreepte taak, en de weggestreepte rij blijft dus gewoon
`completed` met zijn `superseded_by`. Wat `count` daardoor te laag leest: zo'n reeks telt
als één wachtende wijziging, en `since` is het moment van annuleren en niet dat van de
oudste weggestreepte wijziging. Hetzelfde soort onderrapportage als bij
`rollout_in_progress` hieronder: liever te weinig gemeld dan een getal dat niet klopt.

Annuleren schrijft `cancelled` alleen op een rij die nog `pending` is, met de status in de
`UPDATE` zelf. Zonder die voorwaarde kon een annulering een taak overschrijven die net
geclaimd was, en dan meldde de teller drift voor een wijziging die al onderweg was.

### Hoe de drift gemeten wordt

**Wat er geschreven is** komt uit de taken: een afgeronde taak waarvan de payload
`rollout: false` was, heeft geschreven en bewust niet verwerkt. Zijn scope staat in
`affects_deployments` (NULL is projectbreed).

**Wat er gereconcilieerd is** legt de verwerking zelf vast, in de tabel
`project_reconciliation` (RC-188). `process_project` schrijft na geslaagde
manifestgeneratie en `create_argocd_resources`:

- een rij per verwerkte deployment van dit cluster (na het scope-filter);
- de projectbrede rij (`deployment_name` NULL) als de run ongescopet was;
- geen rij voor een deployment waarvan de manifestgeneratie een fout vastlegde, en dan
  ook geen projectbrede rij, want die zou die deployment meteen mee afstrepen;
- bij een project zonder deployments op dit cluster alleen de projectbrede rij, en ook die
  alleen als de run ongescopet was: er viel niets te doen, en anders blijft een uitgestelde
  wijziging daaraan eeuwig wachten.

Het taaktype doet er niet toe: ook `update_component`, `add_service`, de V1-route en de
nachtelijke resource-tuner verwerken het hele project.

De leesregel, voor een wachtende taak `T` met scope `S`:

```
projectbreed_at  = rij (project, NULL)   of -oneindig
deployment_at(d) = rij (project, d)      of -oneindig

S is NULL  -> T wacht als projectbreed_at < T.completed_at
S concreet -> T wacht als er een d in S is met max(projectbreed_at, deployment_at(d)) < T.completed_at
```

Een deployment op een ander cluster krijgt nooit een eigen rij; een uitgestelde
wijziging daaraan wordt afgestreept door de eerstvolgende volledige verwerking van dit
cluster.

Het opruimen van oude taken leest dezelfde regel: een uitgestelde uitrol die nog niet is
gereconcilieerd wordt **niet** verwijderd, ongeacht leeftijd. Anders zou de melding na
een week stil verdwijnen, precies de stille drift die dit moet voorkomen.

`rollout_in_progress` gaat over OPEN taken, waarvoor nog niets is vastgelegd: waar is een
open taak uit `PROCESSING_TASK_TYPES`, zonder `rollout: false`, waarvan de scope alles
dekt wat wacht (`covers()`). Omdat `scope_of()` een paar projectbrede handlers gescopet
noemt (`configure_service`, `configure_service_values`, `manage_database_schemas`), meldt
dit soms geen lopende uitrol terwijl die er wel is: de veilige kant.

### De grens is het LEESMOMENT van de verwerking, niet het einde

Een verwerking leest het projectbestand **één keer, aan het begin van zijn eigen run**,
en werkt de rest van de looptijd met die momentopname. Alles wat daarna wordt opgeslagen
zit er niet in, hoe lang de run daarna ook nog draait. Dat is meestal minuten, want de
ArgoCD-wacht domineert.

Daarom slaat de rij het moment op waarop de run het projectbestand las, en niet wanneer
hij klaar was. Met het eindtijdstip werd een uitgestelde wijziging die tijdens een
lopende refresh werd opgeslagen weggestreept door een refresh die hem nooit gelezen had
(RC-82).

Bij de invoering (migratie 006) is per project de uitkomst van de oude meting als
projectbrede rij weggeschreven, zodat de teller op het omschakelmoment hetzelfde leest en
pas vanaf de eerstvolgende verwerking beter wordt.

Welke wijzigingen binnen dat venster kunnen vallen volgt uit de wachtrij. Een uitroltaak
zonder deployment in zijn sleutel (een projectbrede ronde) wordt achter een projectbrede
refresh geserialiseerd en landt er dus nooit in. Een ronde mét een deployment loopt wél
gelijktijdig, en dat waren precies de gevallen die verdwenen.

Gemeten in `tests/test_refresh_merge_window.py`, dat ook vastlegt dat een tweede refresh
tijdens een lopende dezelfde taak teruggeeft (ontdubbeling op identiek lichaam) en dat
er in die lopende taak niets opnieuw wordt gelezen.

## Wat het oplevert

Gemeten bij RC-117 op een sandboxcluster, tien keer `add_component` op hetzelfde project:

| | Tijd |
|---|---|
| tien keer met uitrol (de standaard) | ~735s |
| tien keer `rollout=false` plus een `:refresh` | **67s** |

Elf keer sneller, en het is te verklaren: van een uitrollende actie gaat 90% naar het
wachten op ArgoCD en 8% naar het genereren van de manifesten. Het committen en pushen
van het projectbestand - het deel dat je per handeling betaalt en dat blijft staan - is
1,6%. Daarom is dit de vlag om te gebruiken bij een reeks handelingen, en niet iets aan
git. De hele meting staat in `docs/rc117-veel-acties-meting.md`.

## Voor ontwikkelaars

Sinds RC-530 schrijft een route die het projectbestand wijzigt in het verzoek zelf, en is
de taak alleen nog de uitrol (`features/project-wijzigen-een-pad.md`). De route leest de
vlag op één plek, `rollout_of` in `opi/http/task_helpers.py`, en die zet hem in de payload
van de uitroltaak. Die taak komt er altijd, ook met `rollout=false` of als het verschil geen
ronde nodig heeft: het antwoord is altijd 202 met een taak-id, en de taak meldt de ronde die
hij niet maakte. Dat is ook wat de wijziging in `pending_rollout` laat meetellen, want die
teller leest de taken waarvan de payload `rollout: false` zegt.

De handler leest `rollout_requested(payload)` op het punt waar hij anders
`process_project_from_git` zou aanroepen. Dat geldt ook voor een taaktype van voor RC-530 dat
nog in de rij kan staan en zelf verwerkt.

## Nog niet gedaan

- **`zad-cli`**: de CLI en zijn spec-kopie in `api/upstream-openapi.json` liggen in een
  andere repository en zijn hier niet bereikbaar. De parameter en het
  `pending-rollout`-endpoint staan wel in `/openapi.json` van een draaiende instantie,
  dus de CLI-kant kan daarop worden bijgewerkt.
- **`post_save_action="save_only"`** (de formulierkant, gebruikt door invite) is nog een
  eigen mechanisme. Dat samenvoegen met deze vlag raakt de wizard-opslagstap, die op dit
  moment door RC-43 en RC-44 wordt verbouwd; het is bewust buiten deze wijziging
  gehouden.

## Zie ook

- `docs/development/wanneer-een-wijziging-live-is.md` - het contract voor wanneer een
  wijziging live is, mislukt, nog bezig of overgenomen.
