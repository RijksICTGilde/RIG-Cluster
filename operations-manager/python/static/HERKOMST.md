# Herkomst van de meegeleverde bibliotheken

Deze bestanden komen uit npm en staan hier in eigen beheer, zodat `script-src` en
`style-src` geen externe host meer hoeven toe te staan. Een host in de CSP laat ELKE
bibliotheek van die host toe, en zonder uitgaand verkeer laadt er niets.

**De versies staan in `js/package.json`**, met de lockfile ernaast, zodat de npm-manager
van Renovate ze vindt. Ze stonden hier eerder als tabel, en daar leest geen enkele manager
ze: chart.js, mermaid, htmx en de rest zijn daardoor nooit een update aangeboden.

Bijwerken gaat niet met de hand maar met het script:

```bash
python3 scripts/vendor_static.py
```

Dat haalt per bibliotheek het bestand uit het npm-tarball van de versie die de lockfile
oploste, toetst het tarball tegen de `integrity` daarvan, schrijft het naar `static/` en
legt vast wat het schreef in `.vendored-checksums` in de repo-root. Renovate draait het als postUpgradeTask,
dus een ophoging en de nieuwe bytes staan in dezelfde PR.
`tests/test_vendored_static.py` weigert een bestand dat van die vastlegging afwijkt.

Welk bestand uit welk pakket komt, staat in de tabel `VENDORED` in dat script, en de
licentie komt mee als het bestand ernaar verwijst (`*.LICENSE.txt`). Mermaid levert geen
licentiebestand in zijn npm-pakket; MIT komt uit zijn `package.json`.

Mermaid blijft op 10: `renovate.json` houdt hem daar met `allowedVersions`.

## Niet uit npm

| bestand | herkomst |
|---|---|
| `js/zad-map.js` | zelf gebouwd uit `operations-manager/zad-map` met `task zad-map:build` (svelte, @xyflow/svelte, elkjs, roughjs; die versies staan in de `package.json` daar) |
| `js/codemirror-bundle.js` | zelf gebouwd uit `js/codemirror-entry.js` met `npm run build:cm` (de codemirror-pakketten staan in `js/package.json`) |
