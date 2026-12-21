# Testeisen

Lees eerst `workflow/regels.md`: de harde regels die elke ronde gelden.

De lagen en wanneer elke laag draait staan in `docs/development/toetsen.md`.

- **De testfase draait `task test-changed`**, plus de toetsen die je zelf kiest bij wat het venster raakt. Die keuze mag bestanden uit de brede laag bevatten: wie een databasepad wijzigt, draait de toetsen van dat pad met de database erbij. Een sessie start daarvoor een eigen test-Postgres op 127.0.0.1; er is geen handwerk nodig. Zet het aantal geslaagde en mislukte toetsen in je verslag.
- **De snelle en de brede laag (`task test`, `task test-wide`) draai je hier niet.** Die draaien op `main`, na de merges, gebundeld over meerdere merges (`merge.md`).
- De brede laag vangt wat een selectie mist: toetsen die de hele codebase aflopen, zoals de schrijversinventaris (`tests/test_schrijvers_inventaris.py`), de conventie- en lagencontroles en de golden tests. Verplaats je code, dan faalt juist zo'n toets, en dan op `main` in plaats van hier.
- Een rode toets in je eigen selectie is rood, ook als hij buiten je venster lijkt te liggen. Repareer hem of zet op de PR waarom hij niet van deze taak is, met het bewijs dat hij op de basiscommit ook rood is.
- De live groepen en de sandboxsuite blijven waar `toetsen.md` en `review.md` ze plaatsen.
