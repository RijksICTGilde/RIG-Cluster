# Operations Manager utility scripts

Standalone operational tools that use the `opi` package and its dependencies (python-keycloak,
grafana clients, etc.). **Run them from `operations-manager/python`** so `opi` and the venv are on
the path:

```bash
cd operations-manager/python
uv run python scripts/<tool>.py [args]
```

Most tools talk to live infrastructure and read credentials/config from environment variables or
`opi.core.config.settings`. Check each script's module docstring for its exact inputs.

> Note: there is a second, separate scripts folder at the repo root (`/scripts`) with a few
> **shell** utilities (`pod-resources.sh`, `resourcequota-compare.sh`, `traffic-generator.sh`).
> The **Python** tooling lives here.

## Keycloak

| Tool | What it does |
|---|---|
| `keycloak_debug.py` | Read-only look at a live Keycloak: `list-realms`, `get-realm`, `list-clients`, `get-client` and `get-themes` for a realm. Takes `--url`, `--user` and `--password` of an admin account. |
| `keycloak_add_users.py` | Pre-create users in a realm from a CSV (`first_name,last_name,email`) and grant a realm role (`--role`, default `allowed-user`): username = email, email verified, no password, no required actions, so their first SSO login auto-links and passes the authorization wall. Idempotent; an existing user is fixed, not duplicated. `--dry-run` writes nothing. Needs `KEYCLOAK_URL` and `KEYCLOAK_ADMIN_PASSWORD` (optional `KEYCLOAK_ADMIN_USER`). |
| `keycloak_flow_tool.py` | Inspect/rebuild the ZAD **auto-link first-broker-login flow** on a live realm (`inspect <realm>`, `rebuild <realm> [--confirm-link]`, `inspect-all`). Rebuilds with explicit execution priorities so `idp-create-user-if-unique` precedes the handle-existing subflow (see `features/keycloak-auto-link.md`). Needs `KEYCLOAK_ADMIN_PASSWORD` (optional `KEYCLOAK_URL`, `KEYCLOAK_ADMIN_USER`). |
| `keycloak_thema_shots.py` | Zet elke pagina van het NLDD-loginthema op de foto, in nl en en, op bureaublad- en telefoonbreedte, tegen de testcontainer van `task test-keycloak-image`. Doorloopt de flows met Playwright, dus hij meet tegelijk dat de NLDD-invoervelden hun waarde posten. Vraagt `--wachtwoord`, het adminwachtwoord dat die taak per ronde toont. Zie `features/keycloak-nldd-thema.md`. |

## Mail

| Script | Wat het doet |
|---|---|
| `mail_identity_check.py` | Toetst de identiteitsregels van de mailrelay tegen een draaiende sandbox: is de `From:` overschreven met het vaste adres (met en zonder weergavenaam, en bij een kaal adres), draagt de envelope het account in het plusdeel en blijft die in hetzelfde domein, en zijn de `Received`-keten en de verklikkerheaders eraf. Vraagt twee port-forwards (relay 587 en de sink-API 8025) en de inloggegevens van een send-email-account. Zie `features/send-email.md`. |
| `mail_autoban_check.py` | Toetst dat de mailrelay een afgebroken verbinding van een intern adres niet als scan verbant (RC-261). Breekt 40 verzoeken op de management-poort af en eist dat `/healthz/live` daarna nog 200 geeft; zonder `[server.allowed-ip]` in de relayconfiguratie faalt hij. Vraagt alleen een port-forward naar poort 8080, geen inloggegevens en geen account. Zie `features/send-email.md`, Storingen. |

## Grafana / observability

| Tool | What it does |
|---|---|
| `grafana_loki_logs.py` | Query OPI production logs from Grafana Loki (`kubectl logs` only keeps ~3h). Token in `.env.odcn-production.secrets`. |
| `log_watch/watch.py` | Periodic OPI production-log triage (standalone verbose CLI); see `log_watch/config.example.py`. |

## Diagnostics

| Tool | What it does |
|---|---|
| `argo_diagnostics.py` | ArgoCD diagnostics. |
| `argocd_orphan_sweep.py` | Find what a deleted ArgoCD Application left behind: cluster resources ArgoCD marked as its own whose Application no longer exists, and deployments-repo paths no Application points at, and with `--projects-repo`/`--argo-repo` the Applications git still keeps for a deployment the projects repo no longer has. Helmfile projects are left alone. In a Capsule tenant `--deployments-repo` is required: completeness is then judged by the kinds that repo renders. Reports (`SCHOON` when there is nothing), deletes only with `--delete`, and `--delete` together with `--deployments-repo` refuses without `--projects-repo`, `--argo-repo` and `--cluster`: short of them the directory of a deployment whose Application is momentarily absent reads as an orphan. Exit 0 clean, 1 orphans, 2 refused. Also as `task argocd-orphan-sweep`; see `features/argocd-vastgelopen-verwijdering.md`. |
| `diagnose_oom.py` | OOM-kill diagnostics for tuning/analysis. |
| `oom_growth_report.py` | Read-only report: per project, which deployment components sit above the auto-tune growth ceiling (current memory limit vs the limit declared on the catalog component), with the `oom-watcher` history entries that got them there. Left behind by the unbounded escalation RC-157 fixed. Also as `PROJECTS=... task oom-growth-report`. |

## Project-file maintenance

| Tool | What it does |
|---|---|
| `migrate_project_to_sandbox.py` | Migrate production project files to the sandbox cluster. `--probe-image` additionally swaps every component workload for the e2e-allservices probe and moves the inbound port to 8080 (RC-19 upgrade-safety test). |
| `compare_deployments_diff.py` | Summarize a zad-deployments `git diff` into disappeared keys (env vars, secrets, ingress, mounts, schemas) per project, for the RC-19 upgrade-safety test (`features/upgrade-safety-test.md`). Reads a ref-pair via git or a diff via `--stdin`. |
| `compare_service_identity.py` | RC-19 upgrade-safety test: decrypt the generated secrets in two zad-deployments trees and assert every service still resolves to the SAME thing (database host/name/user/schema, OIDC url/realm/client-id, bucket name, published Ingress host). Catches a same-key/different-value identity change the diff summarizer cannot see. Needs the AGE key (`SOPS_AGE_KEY` or `--key-file`). |

## Infra / DNS

| Tool | What it does |
|---|---|
| `transip_delete_dns.py` | Delete TransIP DNS records (the TransIP API key is IP-whitelisted; calls must originate from an allowed IP). |

## De code zelf

| Gereedschap | Wat het doet |
|---|---|
| `measure_code.py` | Meet `opi/` tegen de drempels van `docs/development/coding-rules.md`: per module, functie en class de maat, en per package de import-pijlen (apart voor top-level, in een functie en onder `TYPE_CHECKING`). Draai via `task code-metrics`, met `CSV=<map>` voor de tabellen. |

## De testsuite

| Gereedschap | Wat het doet |
|---|---|
| `suite_inventory.py` | Inventariseer de unit-suite uit een junit-xml: per bestand het aantal toetsen, de duur, de soort en de module. Zie `docs/development/toetsen.md`. Draai via `task test-inventaris`. |
| `tests_for_changes.py` | Print de toetsbestanden die bij de gewijzigde bestanden horen, op naam. Draai via `task test-changed BASE=<tak>`. |
