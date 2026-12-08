# Our mirror of the OWASP CRS image (nginx + ModSecurity v3 + Core Rule Set), unchanged.
# The sidecar of the web-application-firewall service sets all configuration through env.
#
# The digest is the guard: a re-pushed upstream tag fails the build instead of slipping in.
# A new WAF_VERSION needs a new digest; the steps are in README.md next to this file.
ARG WAF_VERSION=4.31.0-nginx-alpine-202611300311
ARG WAF_DIGEST=sha256:1c939a520bdcbd39c1f4ea3f2ef2b7c17963131a5725c252ec09bacaab995c92

FROM owasp/modsecurity-crs:${WAF_VERSION}@${WAF_DIGEST}
