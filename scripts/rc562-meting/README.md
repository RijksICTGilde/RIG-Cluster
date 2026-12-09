# Meetgereedschap RC-562

Wegwerpgereedschap voor de meting van RC-562: een OpenBao-namespace per project, en een
inlogstap achter de wall zonder inlogscherm. Niets hiervan is productiecode, en niets
hiervan hoort in `opi/`. Het staat hier zodat de meting op de PR te herhalen is.

Alles meet tegen `openbao/openbao:2.7.2` in dev-mode:

```bash
docker run -d --name rc562-bao -e BAO_DEV_ROOT_TOKEN_ID=rc562root \
  -e BAO_DEV_LISTEN_ADDRESS=0.0.0.0:8200 -p 127.0.0.1::8200 \
  openbao/openbao:2.7.2 server -dev
docker port rc562-bao 8200
```

| bestand | wat het doet |
|---|---|
| `mint_jwt.py` | maakt een RS256-token plus de publieke sleutel, om een jwt-mount te voeden zonder cluster |
| `meet_keycloak_jwt.sh` | maakt een wegwerpclient in Keycloak, haalt een echt id-token en laat OpenBao het valideren; ruimt de client weer op |
| `login_step.py` | prototype van de inlogstap: wisselt het id-token van de wall in en zet het token neer waar de UI het leest |
| `echo_upstream.py` | upstream die vertelt welke headers de wall ervoor zette |
| `ui_probe.py` | plant een token in `localStorage` en rapporteert wat de UI toont |
| `ui_login_step.py` | opent de inlogstap in een browser en volgt wat de UI daarna doet |
| `ui_wall_login.py` | logt in een browser door de wall heen en toont wat de upstream kreeg |

De python-scripts hebben de omgeving van `operations-manager/python` nodig
(`uv run --project operations-manager/python python scripts/rc562-meting/<script>.py`, uit de
wortel van de repo): playwright, joserfc en cryptography.

`ui_wall_login.py` meet de wall zelf. De binary haal je zonder container uit het image, want
`docker create` mag niet in een sessie en het image heeft geen shell:

```bash
docker save quay.io/oauth2-proxy/oauth2-proxy:v7.7.1 -o i.tar
mkdir -p img/rootfs && tar xf i.tar -C img && cd img
for layer in $(python3 -c "import json;print(*json.load(open('manifest.json'))[0]['Layers'])"); do
  tar xf "$layer" -C rootfs
done
chmod +x rootfs/bin/oauth2-proxy
```

Draai hem daarna in de sessie zelf: die zit op het hostnetwerk, dus de Keycloak van de sandbox is
er op zijn eigen naam bereikbaar en de issuer blijft canoniek.
