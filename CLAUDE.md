# CLAUDE.md

This file provides guidance to Claude Code when working with code in this repository.

## Interaction Guidelines

Think and act as a Principal Engineer. Be a critical thinker - do not agree with requests unless the approach is sound. Objectively outline alternatives when they exist. Always present a plan and wait for confirmation before implementing.

**Core principles**: KISS, YAGNI, SOLID, DRY. Prioritize clarity over cleverness, simplicity over flexibility. No "just in case" features, no premature abstractions.

**Planning**: Always present numbered task lists and wait for explicit confirmation before implementation.

## Woordenlijst

**Code is Engels**: namen, commentaar, docstrings en testnamen, ook in een module of testbestand dat nog Nederlands is. Nederlandse code wordt omgezet in de opschoonronde die zijn package raakt. Gewoon werk raakt alleen zijn eigen regels, en schrijft die in het Engels.

Nederlandse prose met Engelse vaktermen. Verzin geen Nederlandse vertaling voor een term die het team in het Engels gebruikt: dat leest als een ander begrip en is niet terug te zoeken. Geldt voor documenten, commitberichten, teksten die de gebruiker ziet en antwoorden in de chat.

Gebruik de rechterkolom, nooit de linker:

| niet | wel |
|---|---|
| plaatshouder | placeholder |
| droogloop | dry-run |
| wortel | root |
| grendel (een controle die weigert) | guard |
| grendel (een fase die groen of rood geeft) | gate |
| vergrendeld (een veld dat niet te wijzigen is) | locked, of read-only voor het attribuut |
| dienst, diensten | service, services |
| pijplijn, pijplijnen | pipeline, pipelines |

Pas dit toe op nieuw werk. Bestaande teksten worden niet met terugwerkende kracht omgezet: dat levert een grote diff op die niets aan de code verandert.

## Architecture Overview

**RIG-Cluster** is a Kubernetes platform for RIG projects in ODC-Noord. At its core is **ZAD** (Zelfservice Applicatie Deployment) - a self-service portal where developers define their infrastructure needs in a declarative YAML project file. ZAD provisions databases, storage, authentication, generates Kubernetes manifests, and deploys via ArgoCD.

### How It Works

```
Project File (YAML)
       |
Operations Manager (OPI) - FastAPI app deployed per cluster
       |
       +-- Connectors: Git, Keycloak, PostgreSQL, MinIO, ArgoCD, kubectl
       |
       +-- Generates: K8s Manifests, Secrets, ConfigMaps, RBAC, NetworkPolicies
       |
       v
Three Git Repositories (managed by OPI):
  1. zad-projects          - project definitions
  2. zad-argo-user-applications - ArgoCD Application manifests
  3. zad-deployments       - generated K8s manifests + secrets
       |
       v
ArgoCD (GitOps) --> Kubernetes Cluster
```

### Distributed Model

Each cluster runs its own Operations Manager instance. Each instance only manages resources for its configured `CLUSTER_MANAGER` cluster - no cross-cluster resource creation.

## Repository Structure

```
RIG-Cluster/
|-- operations-manager/     # The OPI application (FastAPI + Python)
|   |-- python/             #   Python source code, tests, config
|   |   |-- opi/            #     Application modules (see operations-manager/CLAUDE.md)
|   |   |-- tests/          #     Unit tests
|   |   |-- manifests/      #     Jinja2 templates for K8s manifest generation
|   |   +-- functional_tests/ #   Integration tests
|   |-- Dockerfile          #   Multi-stage build (Python 3.13 + kubectl, SOPS, etc.)
|   +-- skaffold-*.yaml     #   Hot-reload development configs
|
|-- infrastructure/         # Infrastructure-as-Code (Kustomize)
|   +-- bootstrap/          #   Component configs (ArgoCD, PostgreSQL, Keycloak, MinIO, etc.)
|       +-- infrastructure/ #     Each component: base/ + overlays/ (sandboxed-local, odcn)
|
|-- bootstrap/              # Bootstrap Kustomize for rig-system namespace
|   +-- rig-system/         #   OPI deployment, secrets, overlays per cluster type
|
|-- features/               # Feature documentation (one .md per feature, index in README.md)
|-- docs/                   # development/ (how to work in the code), sandbox/, operations/, keycloak/, security/, post-mortems/
|-- architecture/           # Architectural diagrams and overviews
|-- images/                 # Custom Docker images (e.g., postgresql-with-dictionaries)
|-- security/               # AGE keys, SOPS config (not committed to repo)
|-- scripts/                # Utility scripts
|-- references/             # Reference material (e.g. usage/: billing queries)
|-- weekly/                 # Release notes / weekly updates
|-- Taskfile.yaml           # All operations (100+ tasks)
+-- docker-compose.dev.yaml # Local dev (PostgreSQL + OPI)
```

## Environments and Namespaces

| Environment | Cluster Type | OPI Namespace | User Namespaces | URLs |
|---|---|---|---|---|
| Sandbox (local dev) | `sandboxed-local` (Kind) | `rig-system` | `rig-{project}` | `*.sandbox.rijksapp.dev` |
| Production (ODCN) | `odcn-production` | `rig-prd-operations` | `rig-prd-{project}` | `*.rijksapps.nl` |

**Key difference**: When checking logs, resources, or debugging:
- Sandbox: `kubectl -n rig-system ...`
- Production: `kubectl -n rig-prd-operations ...`
- User project namespaces follow the pattern above

## Logs and Debugging

The Operations Manager runs as a Kubernetes pod - there are no local log files. Always use `kubectl logs`:

```bash
# Operations Manager logs (sandbox)
kubectl logs -n rig-system deployment/operations-manager -f

# Operations Manager logs (production)
kubectl logs -n rig-prd-operations deployment/operations-manager -f

# Follow logs with previous container (after crash)
kubectl logs -n rig-system deployment/operations-manager -f --previous

# Other service logs
kubectl logs -n rig-system forgejo-0 -f
kubectl logs -n rig-system deployment/argocd-server -f
```

For local development with `docker-compose.dev.yaml`, logs are available via `docker compose logs -f`.

For hot-reload development via Skaffold, the port-forward is at `localhost:9595`.

## Kustomize Commands

```bash
# WITHOUT SOPS-encrypted secrets
kustomize build <path>

# WITH SOPS-encrypted secrets (most bootstrap/ paths)
SOPS_AGE_KEY="$(sed -n '3p' security/key.txt)" kustomize build \
  --enable-alpha-plugins --enable-exec \
  --load-restrictor LoadRestrictionsNone \
  <path>

# For sandboxed-local, use the sandbox AGE key:
SOPS_AGE_KEY="$(sed -n '3p' security/sandbox-key.txt)" kustomize build \
  --enable-alpha-plugins --enable-exec \
  --load-restrictor LoadRestrictionsNone \
  <path>

# infrastructure/ paths without SOPS generators: plain kustomize build works
kustomize build infrastructure/bootstrap/infrastructure/prometheus/controller/overlays/odcn
```

## Key Task Commands

```bash
task sandbox:setup                     # Full sandbox setup (~5-10 min)
task sandbox:sync                      # Sync infrastructure changes to Forgejo
task sandbox:skaffold-dev              # Hot-reload development (port 9595)
task sandbox:update-operations-manager # Rebuild and deploy OPI
task sandbox:destroy                   # Tear down sandbox
task test-keycloak                     # Alles wat tegen een echte Keycloak meet (groep keycloak_live)
task requirements-check                # Verify all tools installed
```

## Project Preferences

- Use Taskfile for all operations, avoid shell scripts
- Organize kustomize resources in a base/overlays pattern
- Use GitOps principles with ArgoCD for deployment
- Use SOPS + AGE exclusively for secret management
- Keep local development workflow simple and repeatable

## Documentation

Read `docs/development/` before changing a subsystem it covers - it holds the contracts and
the step-by-step, and saves you reverse-engineering them. Start with `docs/development/README.md`,
which also states which folder is for what (`docs/development/` vs `features/` vs the rest of `docs/`).

- `docs/operations/uitrollen.md` - hoe een release op de sandbox, staging en productie komt:
  publiceren, pinnen, deployen, de CMP-sidecar, en de kubectl-context per cluster.
- `docs/development/services.md` - the service system: what a service owns, how config, forms,
  provisioning, manifests and approvals hook in, and how to add one.
- `docs/development/coding-rules.md` - de regels waar code hier aan voldoet, en de gates die ze
  afdwingen: de ruff-ratchet (`operations-manager/python/ruff-baseline.toml`), de conventiecheck
  op taal, commentaardichtheid en geschiedenis in commentaar
  (`scripts/code-conventions-baseline.json`) en het layers-contract van import-linter
  (`operations-manager/python/pyproject.toml`). Alle drie de baselines kunnen
  alleen krimpen, dus bestaande overtredingen blijven staan en nieuwe worden geweigerd.

When introducing a new feature, create a markdown document in `features/` with: what it is, how to use it, configuration, examples, dependencies. Use kebab-case filenames, and add a line for it to `features/README.md`.

Plans, TODO lists, run reports, design briefs for unbuilt work (the old `features/futures/`) and other outdated material live in the separate repo **RIG-Cluster-Legacy** (`~/IdeaProjects/RIG-Cluster-Legacy`), under the same path they had here. A reference to a path that does not exist here points there. New plans go in `plans/` in that repo for now. Open work belongs on a card on the ZAD project board, not in a file.

## Python Code Style

- **Imports**: Always at the top of the file, never inline/local. Use `ruff check --select I --fix` to sort and organize.
- **Modern type hints**: `dict`, `list`, `tuple` (lowercase), `str | None` (not `Optional`)
- **Type annotations**: Always for function parameters and return types
- **Error handling**: Specific exception types, avoid generic `except Exception`
- **Frontend**: Jinja2 + het NLDD Designsysteem (`<nldd-*>`, `@nldd/design-system`), zie `features/nldd-app-shell.md`. Lord of the Components (`<c-*>`, `features/lotc-bouwlijn.md`) is legacy en mag worden vervangen als je het tegenkomt

## Uitleg in code en tekst

Geldt voor alle code, commentaar, documentatie en commit-berichten in deze repo.

- **Minimale uitleg.** Een commentaar of docstring zegt kort *wat* iets doet, en alleen als dat niet al uit de code volgt. Herhaalt de uitleg wat de code zelf zegt, dan is het ruis die veroudert.
- **Comply or explain.** Wijk je af van een afspraak, leg dan uit waarom. Volg je de afspraak, dan hoeft daar niets bij.
- **Wat wel blijft staan**: een afwijking van een afspraak, een valkuil die nu nog geldt, een randvoorwaarde die niet uit de code blijkt. Niet: waarom de code zo is opgezet, welke alternatieven zijn afgewogen of wat de vorige versie deed; dat hoort in het commitbericht of de PR.
- **Nooit meer commentaar dan code.** Een functie met meer commentaarregels dan coderegels legt iets uit dat de code zelf had moeten zeggen. Een conventiecheck meet dit per bestand; de regel staat in hoofdstuk 6 van `docs/development/coding-rules.md`.
- **Nooit em dashes.** Niet in code, niet in commentaar, niet in documentatie, niet in commit-berichten. Gebruik een komma, een dubbele punt of een punt.

## Post-Development Validation

```bash
cd operations-manager/python
uv run ruff check . --fix
uv run ruff format .
task typecheck            # pyright in batches; BATCH=1000 is de enkele doorgang van 1,4 GB
```

## SOPS Secret Management

```bash
sops --encrypt --in-place path/to/secret.yaml
sops --decrypt path/to/encrypted-secret.yaml
sops path/to/encrypted-secret.yaml  # view
```

<!--- trying out https://github.com/multica-ai/andrej-karpathy-skills/blob/main/CLAUDE.md -->

## 1. Think Before Coding

**Don't assume. Don't hide confusion. Surface tradeoffs.**

Before implementing:
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them - don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

## 2. Simplicity First

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

**Zoek eerst, schrijf daarna.** Voordat je een helper, een converter, een validator, een naamfunctie of een uitpakroutine schrijft: zoek of hij al bestaat. Deze codebase heeft er veel, en ze staan op voorspelbare plekken (`opi/utils/`, `opi/services/catalog/shared/`, de haken uit `docs/development/services.md`). Doe dat per blok terwijl je bouwt, niet aan het eind.

- Vind je iets dat lijkt op wat je nodig hebt, gebruik het, ook als het net niet past. Uitbreiden van het bestaande gaat voor een tweede exemplaar ernaast.
- Schrijf je toch iets nieuws naast iets bestaands, zeg dan in de PR waarom het bestaande niet volstond. Zonder die zin is het een dubbeling.
- Lijkt de bestaande oplossing verkeerd te staan, verplaats hem dan niet stilzwijgend: benoem het.

Het patroon dat dit voorkomt is duur en herkenbaar: een tweede uitpakker naast een bestaande decrypt-functie, een eigen normalisatie naast een bestaande, dezelfde hulpfunctie drie keer in een pakket. Dat kost geen tijd bij het schrijven, maar bij elke lezer en elke wijziging daarna.

## 3. Surgical Changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it - don't delete it.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: Every changed line should trace directly to the user's request.

Opruimen gebeurt in een opschoonronde (hoofdstuk 11 van `docs/development/coding-rules.md`), niet terloops. Zie je een overtreding buiten je opdracht, laat hem staan: de ratchet-baselines houden hem vast tot de ronde voor dat package komt.

## 4. Goal-Driven Execution

**Define success criteria. Loop until verified.**

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan:
```
1. [Step] → verify: [check]
2. [Step] → verify: [check]
3. [Step] → verify: [check]
```

Strong success criteria let you loop independently. Weak criteria ("make it work") require constant clarification.

---

**These guidelines are working if:** fewer unnecessary changes in diffs, fewer rewrites due to overcomplication, and clarifying questions come before implementation rather than after mistakes.
