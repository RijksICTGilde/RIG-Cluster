#!/bin/sh
# Runs inside the WAF container (task test-web-application-firewall), next to smoke-echo.py on
# port 9000. Every request goes once straight to the application and once through the WAF on
# 8080; what the application receives and what the client gets back must be the same. With
# $1 = On the requests a CRS rule blocks on purpose are left out.
ENGINE=$1
COOKIE="big=$(head -c 12000 /dev/zero | tr '\0' a)"
failed=0

seen() {
    response="$(curl -si -H 'Host: app.example' "$@" | tr -d '\r')"
    echo "$response" | head -1 | cut -d' ' -f2
    echo "$response" | sed '/^$/q' | tr 'A-Z' 'a-z' | grep -E '^(server|content-type|access-control-[a-z-]*):' | sort
    echo "$response" | sed '1,/^$/d'
}

same() {
    url=$1; shift
    direct="$(seen "$@" "http://127.0.0.1:9000$url")"
    waf="$(seen "$@" "http://127.0.0.1:8080$url")"
    if [ "$direct" != "$waf" ]; then
        echo "$ENGINE: $url $(echo "$*" | cut -c1-80) differs through the WAF" >&2
        echo "  direct: $direct" | cut -c1-300 >&2
        echo "  waf:    $waf" | cut -c1-300 >&2
        failed=1
    fi
}

same /
same / -H 'Host: App.example:8443'
same / -H 'X-Forwarded-For: 203.0.113.9'
same / -H 'X-Forwarded-For: 10.0.0.1, 203.0.113.9'
same / -H 'X-Real-IP: 203.0.113.9'
same / -H 'X-Forwarded-Proto: https' -H 'X-Forwarded-Port: 443'
same / -H 'X_Api_Key: k'
same / -H "Cookie: $COOKIE"
same / -X OPTIONS -H 'Origin: https://other.example' -H 'Access-Control-Request-Method: PUT'
same /healthz
same /healthz/ready
same /metrics/nginx
same /50x.html
same /deny
[ "$ENGINE" = On ] || same / -H 'Proxy: http://proxy.example'

ports="$(netstat -ltn | awk 'NR > 2 { sub(/.*:/, "", $4); print $4 }' | sort -un | tr '\n' ' ')"
if [ "$ports" != "8080 9000 " ]; then
    echo "$ENGINE: listening on $ports, expected only 8080 (WAF) and 9000 (application)" >&2
    failed=1
fi

attack="$(curl -si 'http://127.0.0.1:8080/?q=%3Cscript%3Ealert(1)%3C/script%3E' | tr -d '\r')"
if [ "$ENGINE" = On ]; then
    status="$(echo "$attack" | head -1 | cut -d' ' -f2)"
    reference="$(echo "$attack" | sed -n 's/^Referentie: \([0-9a-f]\{32\}\)$/\1/p')"
    if [ "$status" != 403 ] || ! echo "$attack" | grep -qi '^content-type: text/plain' || [ -z "$reference" ]; then
        echo "$ENGINE: an attack got $status without a plain-text page and its reference, expected 403" >&2
        failed=1
    fi
    # The reference must be the unique_id of the audit log line, so a visitor's report finds the hit.
    echo "$reference" > /tmp/reference
fi

exit $failed
