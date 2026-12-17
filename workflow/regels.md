# De harde regels

De regels die elke ronde gelden, op een plek. Elke regel noemt waar zijn uitleg staat; wie
twijfelt, leest daar verder. Een overtreding in een toegevoegde of gewijzigde regel is rework
(`review.md`).

1. **Code is Engels**: namen, commentaar, docstrings, testnamen en logregels, ook in een bestand
   dat nog Nederlands is (`CLAUDE.md`, "Woordenlijst"; `coding-rules.md` hoofdstuk 2).
2. **Tekst die de gebruiker kan zien is Nederlands en blijft letterlijk staan**, ook als die in
   Python staat: een `detail=`, een `raise`-melding, een label, een hulptekst (`text.md`).
3. **Een logbericht logt nooit een waarde**, ook niet in een foutmelding (`text.md`).
4. **Commentaar zegt wat een lezer nu nodig heeft, nooit hoe de code zo geworden is**; de
   afweging en de geschiedenis horen in het commitbericht of op de PR
   (`coding-rules.md` hoofdstuk 6, gemeten door `task code-conventions`).
5. **Nooit meer commentaar dan code** in een functie (`coding-rules.md` hoofdstuk 6).
6. **Geen `TODO` in code**: open werk is een kaartje op het ZAD-bord
   (`coding-rules.md` hoofdstuk 6).
7. **Nooit em dashes of en dashes**, nergens (`principles.md`, `text.md`).
8. **Imports staan bovenaan het bestand**, nooit in een functie (`CLAUDE.md`, `build.md`).
9. **Specifieke excepties, en nooit stil slikken** (`coding-rules.md` hoofdstuk 7).
10. **Annotaties op elke parameter en elk returntype**, met moderne type hints
    (`coding-rules.md` hoofdstuk 8).
11. **Eerst zoeken, dan schrijven**: een tweede exemplaar naast een bestaande helper is duurder
    dan een aanroep die net niet past (`principles.md`).
12. **Chirurgisch wijzigen**: raak aan wat de taak vraagt, ruim de rest niet terloops op
    (`CLAUDE.md` hoofdstuk 3, `coding-rules.md` hoofdstuk 11).
13. **UI-componenten komen van het NLDD Designsysteem**; een nieuwe `<c-*>` is een bevinding
    (`build.md`).
14. **Een commitbericht noemt het gereedschap niet** en beschrijft de wijziging
    (`principles.md`).
15. **Elk punt uit het plan is geleverd, of de afwijking staat met reden op de PR**
    (`build.md`, `review.md`).
