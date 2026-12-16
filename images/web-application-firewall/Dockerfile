# The OWASP CRS image (nginx + ModSecurity v3 + Core Rule Set), with three changes. No value from
# a request reaches a log: only names do (rule id, field name, path), so disabled-rules keeps
# working. And the application cannot tell the WAF is there: it takes no path and no extra
# port, and passes every request and response header unchanged. The directories the
# entrypoint and ModSecurity write are group 0 writable, so the image runs under any uid in
# group 0, as OpenShift starts it. And a body costs memory up to SecRequestBodyLimit, not its
# size: patches/0002-request-body-from-file-in-chunks.patch, and the rate limits of the
# sidecar run in a server in front of ModSecurity (front-server.conf). The sidecar of the
# web-application-firewall service sets all other configuration through env.
#
# Three places wrote request values, and each has its own fix below:
# - libmodsecurity puts the matched value in every match message, and the URI with its query
#   string in the audit log: patches/0001-no-request-values-in-logs.patch;
# - the CRS rules put the value in logdata and in two msg texts: rewritten to names, with a
#   guard that fails the build on any macro that can carry a value;
# - nginx logs the request line, query string included, in the access log and in every
#   error-level line: the access log gets a format without it, and the error log only logs
#   from crit, since nginx itself has no setting for the request line in the error log.
#
# The digest is the guard on upstream: a re-pushed tag fails the build instead of slipping in.
# A new WAF_VERSION needs a new digest, and libmodsecurity must stay the version upstream
# ships; the steps are in README.md next to this file.
ARG WAF_VERSION=4.31.0-nginx-alpine-202611300311
ARG WAF_DIGEST=sha256:1c939a520bdcbd39c1f4ea3f2ef2b7c17963131a5725c252ec09bacaab995c92

FROM owasp/modsecurity-crs:${WAF_VERSION}@${WAF_DIGEST} AS upstream

FROM upstream AS libmodsecurity

# renovate: datasource=github-releases depName=owasp-modsecurity/ModSecurity
ARG LIBMODSECURITY_VERSION=3.0.17
ARG LIBMODSECURITY_SHA256=f283b33d5c21130fd3a15c84a93a1abe12bd1949edaf44288b12af571b671a50

USER root
WORKDIR /build

# The configure flags are those of upstream (docker-bake.hcl in coreruleset/modsecurity-crs-docker),
# so the library matches the one it replaces apart from the patch. SSL_CERT_FILE of upstream
# points at the server certificate of nginx, not at a CA bundle.
COPY patches/ /build/patches/
RUN set -eux; \
    apk add --no-cache --virtual .build-deps \
        autoconf automake curl-dev g++ gcc libc-dev libfuzzy2-dev libmaxminddb-dev libtool \
        libxml2-dev linux-headers lmdb-dev lua5.3-dev make patch pcre2-dev pkgconfig yajl-dev zlib-dev; \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt curl -sSfL -o modsecurity.tar.gz \
        "https://github.com/owasp-modsecurity/ModSecurity/releases/download/v${LIBMODSECURITY_VERSION}/modsecurity-v${LIBMODSECURITY_VERSION}.tar.gz"; \
    echo "${LIBMODSECURITY_SHA256}  modsecurity.tar.gz" | sha256sum -c -; \
    tar -xzf modsecurity.tar.gz; \
    cd "modsecurity-v${LIBMODSECURITY_VERSION}"; \
    for p in /build/patches/*.patch; do patch -p1 < "$p"; done; \
    ./configure --with-yajl --with-ssdeep --with-lmdb --with-pcre2 --with-maxmind --enable-silent-rules; \
    make -j"$(nproc)"; \
    make install; \
    strip "/usr/local/modsecurity/lib/libmodsecurity.so.${LIBMODSECURITY_VERSION}"

FROM upstream

# renovate: datasource=github-releases depName=owasp-modsecurity/ModSecurity
ARG LIBMODSECURITY_VERSION=3.0.17

COPY --from=libmodsecurity /usr/local/modsecurity/lib/libmodsecurity.so.${LIBMODSECURITY_VERSION} /usr/local/modsecurity/lib/
COPY multipart-over-limit.conf /tmp/multipart-over-limit.conf
COPY front-server.conf /tmp/front-server.conf

USER root
RUN set -eux; \
    lib="/usr/local/modsecurity/lib/libmodsecurity.so.${LIBMODSECURITY_VERSION}"; \
    if [ "$(readlink -f /usr/local/modsecurity/lib/libmodsecurity.so.3)" != "$lib" ]; then \
        echo "nginx does not load the patched $lib: upstream ships another libmodsecurity" >&2; exit 1; fi; \
    rules="/opt/owasp-crs/rules"; \
    base="/etc/nginx/templates/modsecurity.d"; \
    sed -i -E "s/logdata:'[^']*'/logdata:'%{MATCHED_VAR_NAME}'/g" "$rules"/*.conf; \
    cp -r "$rules" /tmp/rules-upstream; \
    sed -i -E ":a; s/(msg:'[^']*)%\{MATCHED_VAR\}/\1%{MATCHED_VAR_NAME}/; ta" "$rules"/*.conf; \
    if diff -r /tmp/rules-upstream "$rules" | grep -E '^>' | grep -vE "(logdata|msg):'"; then echo "the rewrite changed a rule beyond its log text" >&2; exit 1; fi; \
    rm -r /tmp/rules-upstream; \
    leaks="$(grep -rhoE "(logdata|msg):'[^']*'" /opt/owasp-crs "$base" \
        | grep -oE '%\{[^}]+\}' | sort -u \
        | grep -viE '^%\{(MATCHED_VAR_NAME|MATCHED_VARS_NAMES|TX\.[a-z_]*anomaly_score|TX\.sampling_[a-z0-9]+|reqbody_error_msg)\}$' || true)"; \
    if [ -n "$leaks" ]; then echo "a rule can log a request value: $leaks" >&2; exit 1; fi; \
    if grep -rqE 'logdata:[^'"'"']' /opt/owasp-crs "$base"; then echo "unquoted logdata escapes the rewrite" >&2; exit 1; fi; \
    log="/etc/nginx/templates/conf.d/logging.conf.template"; \
    sed -i -e 's/"\$request"/"$request_method $uri $server_protocol"/' -e 's/ "\$http_referer"//' "$log"; \
    if grep -qE '\$request"|\$request_uri|\$args|\$query_string|\$http_referer' "$log"; then echo "the access log still writes the query string or referer" >&2; exit 1; fi; \
    tpl="/etc/nginx/templates"; \
    server="$tpl/conf.d/default.conf.template"; \
    proxy="$tpl/includes/proxy_backend.conf.template"; \
    : > "$tpl/includes/location_common.conf.template"; \
    awk '/^server \{/{n++} n<2' "$server" > /tmp/server && cat /tmp/server > "$server" && rm /tmp/server; \
    sed -i -e '/more_set_headers/d' -e '/include includes\/cors.conf;/d' "$server"; \
    sed -i 's|^    include includes/location_common.conf;|    error_page 403 @zad_forbidden;\n    location @zad_forbidden {\n        default_type text/plain;\n        return 403 "403 Forbidden\\nReferentie: $request_id\\n";\n    }|' "$server"; \
    echo 'modsecurity_transaction_id "$request_id";' >> "$tpl/conf.d/modsecurity.conf.template"; \
    modsec="$base/modsecurity.conf.template"; \
    if [ "$(grep -c '^SecRule REQBODY_ERROR ' "$modsec")" != 1 ]; then echo "rule 200002 is not where multipart-over-limit.conf goes" >&2; exit 1; fi; \
    awk '/^SecRule REQBODY_ERROR /{while ((getline l < "/tmp/multipart-over-limit.conf") > 0) print l} {print}' "$modsec" > /tmp/modsec \
        && cat /tmp/modsec > "$modsec" && rm /tmp/modsec /tmp/multipart-over-limit.conf; \
    rm "$tpl/includes/cors.conf.template"; \
    sed -i -e 's/^proxy_set_header Host .*/proxy_set_header Host $http_host;/' \
        -e '/^proxy_set_header Proxy /d' -e '/REAL_IP_PROXY_HEADER/d' \
        -e 's/\$proxy_add_x_forwarded_for/$http_x_forwarded_for/' \
        -e 's/\${NGINX_X_FORWARDED_PORT}/$http_x_forwarded_port/' \
        -e 's/\${NGINX_X_FORWARDED_PROTO}/$http_x_forwarded_proto/' "$proxy"; \
    printf '%s\n' 'proxy_pass_header Server;' 'proxy_pass_header Date;' >> "$proxy"; \
    front="$tpl/includes/proxy_front.conf.template"; \
    sed -e 's|^proxy_pass \${BACKEND};$|proxy_pass http://unix:/tmp/zad-waf.sock;|' \
        -e '/^SET_REAL_IP_FROM$/d' -e '/^real_ip_/d' "$proxy" > "$front"; \
    echo 'proxy_request_buffering off;' >> "$front"; \
    sed -i 's|^    listen \${PORT} default_server;$|    listen unix:/tmp/zad-waf.sock default_server rcvbuf=256k;|' "$server"; \
    cat /tmp/front-server.conf >> "$server" && rm /tmp/front-server.conf; \
    mkdir -p /etc/nginx/includes && : > /etc/nginx/includes/zad-front-limits.conf; \
    printf '%s\n' 'underscores_in_headers on;' 'ignore_invalid_headers off;' 'large_client_header_buffers 4 64k;' \
        > "$tpl/conf.d/zad-transparent.conf.template"; \
    if [ "$(grep -c 'listen ' "$server")" != 2 ] || [ "$(grep -c '^    listen \${PORT} default_server rcvbuf=256k;$' "$server")" != 1 ] \
        || [ "$(grep -c '^    listen unix:/tmp/zad-waf.sock default_server rcvbuf=256k;$' "$server")" != 1 ]; then echo "the WAF listens on more than its own port" >&2; exit 1; fi; \
    if [ "$(grep -c 'proxy_pass http://unix:/tmp/zad-waf.sock;' "$front")" != 1 ]; then echo "the front server does not pass to ModSecurity" >&2; exit 1; fi; \
    if grep -rnE 'location ' "$tpl" | grep -vE 'location (/|@zad_forbidden) \{'; then echo "the WAF claims a path of the application" >&2; exit 1; fi; \
    if ! grep -q 'error_page 403 @zad_forbidden;' "$server" || grep -rq 'proxy_intercept_errors' "$tpl"; then echo "the 403 page is missing or replaces the application's own errors" >&2; exit 1; fi; \
    if grep -rn 'more_set_headers' "$tpl"; then echo "the WAF sets a response header" >&2; exit 1; fi; \
    if grep -nE 'proxy_add_x_forwarded_for|REAL_IP_PROXY_HEADER|PROXY_HOST_HEADER|NGINX_X_FORWARDED|Proxy ""' "$proxy" "$front"; then echo "the WAF changes a request header" >&2; exit 1; fi; \
    chgrp -R 0 /etc/nginx /etc/modsecurity.d /opt/owasp-crs /var/cache/nginx /tmp/modsecurity; \
    chmod -R g=u /etc/nginx /etc/modsecurity.d /opt/owasp-crs /var/cache/nginx /tmp/modsecurity
USER nginx

ENV LOGLEVEL=crit
