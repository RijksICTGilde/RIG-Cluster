#!/usr/bin/env bash
# RC-562: does OpenBao 2.7.2 accept a real Keycloak id token on its jwt auth method?
#
# Makes a throwaway Keycloak client in the realm ZAD logs in on, fetches one id token for
# the local portal admin, configures a THROWAWAY OpenBao with the realm's own signing keys
# and issuer, and logs in. Removes the client again. The real vault, the real wall and the
# clients of the real realm are not touched.
#
# Usage: meet_keycloak_jwt.sh <bao-url> <keycloak-url> <realm> <kc-admin> <kc-pass> <user> <pass>
set -euo pipefail

BAO="${1:?bao url}"
KC="${2:?keycloak url}"
REALM="${3:?realm}"
KC_ADMIN="${4:?keycloak admin}"
KC_PASS="${5:?keycloak password}"
PORTAL_USER="${6:?realm user}"
PORTAL_PASS="${7:?realm password}"
CLIENT_ID="rc562-meting"
BAO_TOKEN="${BAO_TOKEN:-rc562root}"
# A python with joserfc and cryptography, for turning the realm jwks into pem.
PY_BIN="${PY_BIN:-python3}"
WORK=$(mktemp -d)

say() { printf '\n== %s\n' "$1"; }
bao_api() { curl -sk -o "$WORK/bao.json" -w "%{http_code}\n" -X "$1" -H "X-Vault-Token: $BAO_TOKEN" --data "$3" "$BAO/v1/$2"; }

say "beheer-token van Keycloak"
ADMIN_TOKEN=$(curl -sk -d "client_id=admin-cli" -d "username=$KC_ADMIN" -d "password=$KC_PASS" \
  -d "grant_type=password" "$KC/realms/master/protocol/openid-connect/token" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
echo "ok"

say "wegwerpclient $CLIENT_ID aanmaken in realm $REALM"
curl -sk -o /dev/null -w 'aanmaken: %{http_code}\n' -X POST -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d "{\"clientId\":\"$CLIENT_ID\",\"protocol\":\"openid-connect\",\"publicClient\":false,\"directAccessGrantsEnabled\":true,\"standardFlowEnabled\":false,\"serviceAccountsEnabled\":false}" \
  "$KC/admin/realms/$REALM/clients"
UUID=$(curl -sk -H "Authorization: Bearer $ADMIN_TOKEN" "$KC/admin/realms/$REALM/clients?clientId=$CLIENT_ID" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)[0]["id"])')
SECRET=$(curl -sk -H "Authorization: Bearer $ADMIN_TOKEN" "$KC/admin/realms/$REALM/clients/$UUID/client-secret" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["value"])')

cleanup() {
  say "wegwerpclient opruimen"
  curl -sk -o /dev/null -w 'verwijderen: %{http_code}\n' -X DELETE -H "Authorization: Bearer $ADMIN_TOKEN" \
    "$KC/admin/realms/$REALM/clients/$UUID"
  curl -sk -H "Authorization: Bearer $ADMIN_TOKEN" "$KC/admin/realms/$REALM/clients?clientId=$CLIENT_ID" \
    | python3 -c 'import sys,json;print("clients met die naam over:", len(json.load(sys.stdin)))'
  rm -rf "$WORK"
}
trap cleanup EXIT

say "id-token halen voor $PORTAL_USER"
curl -sk -d "client_id=$CLIENT_ID" -d "client_secret=$SECRET" -d "username=$PORTAL_USER" \
  -d "password=$PORTAL_PASS" -d "grant_type=password" -d "scope=openid" \
  "$KC/realms/$REALM/protocol/openid-connect/token" > "$WORK/kc.json"
WORK="$WORK" python3 - <<'PY'
import base64, json, os
work = os.environ["WORK"]
body = json.load(open(f"{work}/kc.json"))
if "id_token" not in body:
    print("GEEN id_token:", {k: v for k, v in body.items() if "token" not in k})
    raise SystemExit(1)
claims = json.loads(base64.urlsafe_b64decode(body["id_token"].split(".")[1] + "=="))
print("claims:", {k: claims.get(k) for k in ("iss", "aud", "azp", "typ", "sub", "email", "preferred_username", "exp")})
open(f"{work}/id.jwt", "w").write(body["id_token"])
PY

say "de ondertekensleutels van het realm als pem"
curl -sk "$KC/realms/$REALM/protocol/openid-connect/certs" > "$WORK/jwks.json"
WORK="$WORK" "$PY_BIN" - <<'PY'
import json, os
from cryptography.hazmat.primitives import serialization
from joserfc.jwk import RSAKey
work = os.environ["WORK"]
pems = []
for jwk in json.load(open(f"{work}/jwks.json"))["keys"]:
    if jwk.get("kty") != "RSA" or jwk.get("use") not in (None, "sig"):
        continue
    public = RSAKey.import_key(jwk).public_key
    pems.append(
        public.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    )
print("sleutels:", len(pems))
json.dump(pems, open(f"{work}/pems.json", "w"))
PY

say "jwt-mount op de wegwerp-OpenBao"
bao_api POST sys/auth/kc-meting '{"type":"jwt"}'
WORK="$WORK" KC="$KC" REALM="$REALM" python3 - <<'PY'
import json, os
work = os.environ["WORK"]
config = {
    "jwt_validation_pubkeys": json.load(open(f"{work}/pems.json")),
    "bound_issuer": f"{os.environ['KC']}/realms/{os.environ['REALM']}",
}
json.dump(config, open(f"{work}/config.json", "w"))
PY
bao_api POST auth/kc-meting/config "$(cat "$WORK/config.json")"
bao_api POST auth/kc-meting/role/zad-mens "{\"role_type\":\"jwt\",\"user_claim\":\"email\",\"bound_audiences\":[\"$CLIENT_ID\"],\"token_ttl\":\"1h\",\"token_max_ttl\":\"10h\",\"token_type\":\"service\"}"

say "inloggen met het echte id-token"
curl -sk -o "$WORK/login.json" -w 'login: %{http_code}\n' -X POST \
  -d "{\"role\":\"zad-mens\",\"jwt\":\"$(cat "$WORK/id.jwt")\"}" "$BAO/v1/auth/kc-meting/login"
WORK="$WORK" python3 - <<'PY'
import json, os
body = json.load(open(f"{os.environ['WORK']}/login.json"))
auth = body.get("auth")
if not auth:
    print("geweigerd:", body.get("errors"))
else:
    print("policies:", auth["policies"], "ttl:", auth["lease_duration"], "renewable:", auth["renewable"])
    print("alias:", (auth.get("metadata") or {}), "entity gezet:", bool(auth.get("entity_id")))
PY

say "en een token met de verkeerde audience (het access-token in plaats van het id-token)"
WORK="$WORK" python3 - <<'PY'
import json, os
work = os.environ["WORK"]
open(f"{work}/access.jwt", "w").write(json.load(open(f"{work}/kc.json"))["access_token"])
PY
curl -sk -o "$WORK/login2.json" -w 'login met access-token: %{http_code}\n' -X POST \
  -d "{\"role\":\"zad-mens\",\"jwt\":\"$(cat "$WORK/access.jwt")\"}" "$BAO/v1/auth/kc-meting/login"
WORK="$WORK" python3 -c "
import json,os;b=json.load(open(os.environ['WORK']+'/login2.json'));print('reden:', b.get('errors') or 'TOEGELATEN')"
