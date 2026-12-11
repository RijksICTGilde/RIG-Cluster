#!/bin/sh
# Runs inside the WAF container (task test-web-application-firewall). Sends requests that trip
# CRS rules, with the marker $1 in every place a request carries a value; none may reach a log.
M=$1
U=http://127.0.0.1:8080
A="'%20OR%201%3D1--%3Cscript%3Ealert(1)%3C/script%3E..%2F..%2Fetc%2Fpasswd"
X="' OR 1=1--<script>alert(1)</script>"
c() { curl -s -o /dev/null -w "%{http_code} " "$@"; }
c --data "password=${M}a${A}" "$U/login"
c -H 'Content-Type: application/json' --data "{\"password\":\"${M}b${X}\"}" "$U/api"
c -F "secret=${M}c${X}" "$U/upload"
c -H "Cookie: session=${M}d${X}" "$U/"
c -H "Authorization: Bearer ${M}e${X}" "$U/"
c -H "X-Custom: ${M}f${X}" "$U/"
c -H "Referer: https://x.example/?token=${M}g" "$U/"
c "$U/search?q=${M}h${A}"
c "$U/plain?token=${M}i"
c -H 'Content-Type: application/json' --data "{\"password\":\"${M}j" "$U/api"
c -H 'Content-Type: application/xml' --data "<a><password>${M}k</password><b>" "$U/xml"
echo
