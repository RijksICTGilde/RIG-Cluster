# Statische seal van een Secret-bestand; zelf-initialisatie via het initialize-blok.
ui = true
disable_mlock = true

listener "tcp" {
  address     = "0.0.0.0:8200"
  tls_disable = true
}

storage "raft" {
  path    = "/openbao/data"
  node_id = "NODE_ID_PLACEHOLDER"
}

seal "static" {
  current_key_id = "initieel"
  current_key    = "file:///openbao/seal/current"
}

# Declarative only: OpenBao 2.7.2 refuses `bao audit enable` and requires config-based setup.
audit "file" "to-stdout" {
  description = "Auditregels naar de gewone log van de pod."
  options {
    file_path = "stdout"
  }
}

# Event socket to OPI for pod restarts when keys change. Address and port from env/statefulset.
# Changing an option on an existing device fails at startup; rename instead (see docs/operations/openbao.md).
# skip_test: without it, an unreachable OPI at device creation keeps the node out of active.
audit "socket" "opi-events" {
  description = "Auditregels naar de event-socket van de operations-manager."
  options {
    address       = "EVENT_SOCKET_PLACEHOLDER"
    socket_type   = "tcp"
    write_timeout = "200ms"
    skip_test     = "true"
  }
}

# Self-init runs once; only bootstrap login here. Other settings in bootstrap-configmap.yaml.
# If config_jwt fails, the entire init aborts, so the container waits for jwks-proxy first.
initialize "platform" {
  request "enable_jwt" {
    operation = "update"
    path      = "sys/auth/jwt"
    data = {
      type = "jwt"
    }
  }

  request "config_jwt" {
    operation = "update"
    path      = "auth/jwt/config"
    data = {
      jwks_url     = "http://127.0.0.1:8001/openid/v1/jwks"
      bound_issuer = "TOKEN_ISSUER_PLACEHOLDER"
    }
  }

  # Het recht van de bootstrap-stap: precies de paden die hij schrijft en niets anders.
  # Zonder het prefix zad-, want OPI mag elke zad-policy herschrijven en zou zich
  # daarmee anders zelf meer kunnen geven.
  request "policy_bootstrap" {
    operation = "update"
    path      = "sys/policies/acl/openbao-bootstrap"
    data = {
      policy = <<-HCL
        # De config van de JWT-mount, zodat een gewijzigde issuer een bestaand cluster bereikt.
        path "auth/jwt/config"                         { capabilities = ["create", "update"] }
        # De login-role van OPI, gebonden op het subject van de OPI-pod.
        path "auth/jwt/role/zad-operations-manager"    { capabilities = ["create", "update"] }
        # De beheerpolicy van OPI, de bron ervan staat in bootstrap-configmap.yaml.
        path "sys/policies/acl/zad-operations-manager" { capabilities = ["create", "update"] }
        # De ouder-namespace van alle projecten. Geen delete: die zou de kluis van elk
        # project in een keer meenemen.
        path "sys/namespaces/zad"                      { capabilities = ["create", "update"] }
      HCL
    }
  }

  request "role_bootstrap" {
    operation = "update"
    path      = "auth/jwt/role/openbao-bootstrap"
    data = {
      role_type               = "jwt"
      user_claim              = "sub"
      bound_audiences         = ["openbao"]
      bound_issuer            = "TOKEN_ISSUER_PLACEHOLDER"
      bound_subject           = "BOOTSTRAP_SUBJECT_PLACEHOLDER"
      token_policies          = ["openbao-bootstrap"]
      token_ttl               = "1h"
      token_max_ttl           = "1h"
      token_no_default_policy = true
    }
  }
}

# api_addr and cluster_addr go in env vars (BAO_*), not here; kubelet doesn't substitute in ConfigMap.
