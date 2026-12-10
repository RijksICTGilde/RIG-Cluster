# pyrage, vendored

Dit is **overgenomen bron**, geen eigen code. Niets hierin is door ons aangepast, op twee
toevoegingen na die onderaan staan.

| | |
|---|---|
| Bron | https://github.com/woodruffw/pyrage, PR [#175](https://github.com/woodruffw/pyrage/pull/175) |
| Commit | `magnuswatn/pyrage@ad9ca62cea6798f0065c04a14b54a5715674e365` |
| Versie | 1.4.0 (gelijk aan de release-tag `v1.4.0`, plus de PQ-module) |
| Licentie | MIT, zie `LICENSE` |

## Waarom vendored

Alles wat ZAD met age versleutelt staat in Git, en `zad-deployments` is publiek. Klassieke
age-sleutels zijn X25519, dus wie de versleutelde waarden nu bewaart kan ze later met een
quantumcomputer openen ("harvest now, decrypt later"). age 1.3 heeft daar een hybride
sleuteltype voor (ML-KEM-768 + X25519), en deze PR voegt de Python-kant ervan toe als
module `pyrage.pq`.

De gepubliceerde pyrage 1.4.0 heeft die module niet. Daarom bouwen we hem voorlopig zelf.

## Hoe deze map weer weggaat

Zodra pyrage een release met `pyrage.pq` heeft:

1. haal deze map weg;
2. haal `[tool.uv.sources] pyrage` uit `operations-manager/python/pyproject.toml`;
3. zet de ondergrens van `pyrage` in `pyproject.toml` op die release;
4. haal de Rust-stappen uit de `dependencies`-laag van `operations-manager/Dockerfile`
   (rustup-init, `gcc`/`libc6-dev`, de `COPY` van deze map en de `rm -rf /app/vendor`), de
   `setup-rust-toolchain`-stappen uit `.github/workflows/ci.yml`, `security.yml`,
   `aanvalsproef.yml` en `integration-tests.yaml` plus de rust-endpoints in hun
   `HARDEN_ENDPOINTS`, en de cargo-precondition uit `task requirements-check`.

Er verandert dan niets aan onze eigen code: pakketnaam en importnaam zijn `pyrage`, precies
zoals bij de gewone dependency. Dit staat als kaartje op
[RijksICTGilde/RIG-Cluster#500](https://github.com/RijksICTGilde/RIG-Cluster/issues/500).

## Wat wij hebben toegevoegd

Twee dingen, en verder niets:

- **`rust-toolchain.toml`** pint Rust 1.94.0. `age` 0.13 vraagt 1.87, maar de `Cargo.toml`
  van upstream schrijft de pyo3-dependency als een inline tabel over meer regels, en dat
  parst cargo pas vanaf 1.94. Gemeten: 1.93 valt om op `invalid inline table`, 1.94 bouwt.
- **deze `README.md`** (upstream had er een; die is hiermee vervangen).

Verder is `.github/` weggehaald: dat was de CI van upstream, die in onze repo niets doet.

## Bouwen en toetsen

```bash
# het wheel, met de gepinde toolchain
uv tool run --from 'maturin>=1.0,<2.0' maturin build --release --locked --out dist

# de tests van upstream, inclusief test/test_pq.py
uv run python -m unittest discover -s test -t .
```

Een `uv sync` in `operations-manager/python` bouwt deze map vanzelf, en heeft daarvoor
cargo nodig. `task requirements-check` controleert dat.
