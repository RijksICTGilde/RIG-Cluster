=========================================
 ZAD Sandbox - Reference Card
=========================================

SERVICE URLS AND CREDENTIALS

  Service              URL                                              Username     Password
  -------------------  -----------------------------------------------  -----------  -----------
  ArgoCD               https://argo.sandbox.rijksapp.dev                admin        admin1234
  Forgejo              https://forgejo.sandbox.rijksapp.dev             rig-admin    admin1234
  Keycloak             https://keycloak.sandbox.rijksapp.dev            admin        admin1234
  MinIO                https://minio.sandbox.rijksapp.dev               admin        admin1234
  ZAD                  https://zad.sandbox.rijksapp.dev                 admin        admin1234

EERSTE LOGIN OP ZAD

  De bootstrapbeheerder admin / admin1234 (admin@sandbox.rijksapp.dev) kan meteen
  inloggen. Zijn adres (admin@sandbox.rijksapp.dev) bestaat niet als postbus en
  hoeft niet te worden bevestigd.

COMMON TASK COMMANDS

  Sync infrastructure changes to Forgejo:
    task sandbox:sync

  Rebuild and deploy ZAD:
    task sandbox:update-operations-manager

  Start hot-reload development with Skaffold:
    task sandbox:skaffold-dev

  Destroy the cluster:
    task sandbox:destroy

  Wissel de routing-stand (ingress-nginx of de Gateway API):
    een regel in infrastructure/bootstrap/routing/sandboxed-local, dan task sandbox:sync
    (zie docs/sandbox/routing-wisselen.md)

USEFUL KUBECTL COMMANDS

  De taken geven hun context zelf mee, dus task sandbox:setup laat je huidige
  context waar hij staat. Noem de context ook in je eigen commando's: op een
  machine met meer dan een cluster landen ze anders ergens anders.

  View all pods:
    kubectl --context kind-rig-sandbox get pods -n rig-system

  Check ArgoCD applications:
    kubectl --context kind-rig-sandbox get applications -n rig-system

  View ZAD logs:
    kubectl --context kind-rig-sandbox logs -n rig-system -l app=operations-manager -f

  View Forgejo logs:
    kubectl --context kind-rig-sandbox logs -n rig-system -l app=forgejo -f

HOW TO UNINSTALL

  Run:
    task sandbox:destroy

  This removes:
  - The Kind cluster (rig-sandbox)
  - Generated SOPS-encrypted secrets
  - The sandbox AGE key (security/sandbox-key.txt)
  - Local secrets file (.env.sandboxed-local.secrets)

  It does NOT remove:
  - Installed CLI tools (kind, kubectl, etc.)
  - Docker images
  - The TLS certificate files

=========================================
