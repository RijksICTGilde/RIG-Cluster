# Embedded NLDD assets, built once on BUILDPLATFORM (architecture-independent).
FROM --platform=$BUILDPLATFORM node:26.13.0-alpine AS assets
WORKDIR /web
COPY web/package.json web/package-lock.json ./

# npm ci: the lockfile pins @nldd/design-system (same version as keycloak-zad/theme).
# --omit=dev excludes axe-core (accessibility scanning, dev-only).
RUN npm ci --omit=dev --no-audit --no-fund

# Only what the pages load. global.css imports the stylesheets listed here, and its
# @font-face rules point at ../fonts, so the two directories have to stay side by side.
RUN D=node_modules/@nldd/design-system/dist \
 && mkdir -p /out/css /out/fonts \
 && for f in global.css rijksoverheid-fonts.css jetbrains-mono-font.css variables.css \
             colors.generated.css document-reset.css rich-text.css form-section.css \
             form.css fouc.css; do cp "$D/css/$f" /out/css/; done \
 && cp "$D/fonts/RijksSansWeb-Regular.woff2" "$D/fonts/RijksSansWeb-Italic.woff2" \
       "$D/fonts/JetBrainsMono[wght].woff2" "$D/fonts/JetBrainsMono-Italic[wght].woff2" /out/fonts/ \
 && cp "$D/nldd.min.js" "$D/favicon.svg" /out/

# Build the static waker binary...
FROM golang:1.27.3-alpine AS build
WORKDIR /src
COPY go.mod ./
COPY main.go assets.go ./
COPY templates ./templates
COPY --from=assets /out ./web/assets
# CGO off + static so it runs on distroless static (no libc).
RUN CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /zad-waker .

# ...and ship it on distroless static as non-root.
FROM gcr.io/distroless/static-debian12:nonroot@sha256:afa5c872c891853ca7fcf1f12c3edb23f7eeef36189728842dd51042ff57f7ab
COPY --from=build /zad-waker /zad-waker
# Size the Go runtime to the container rather than the node.
ENV GOMAXPROCS=1 GOMEMLIMIT=56MiB
USER 1001
EXPOSE 8080
ENTRYPOINT ["/zad-waker"]
