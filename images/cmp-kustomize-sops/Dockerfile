# Multi-stage build to download tools
FROM alpine:3.25.0 AS tools-downloader

# TARGETARCH is set automatically by Docker buildx (amd64 or arm64)
ARG TARGETARCH

# Install curl, bash, git and other tools for downloading
RUN apk add --no-cache curl bash tar file git

# Download all tools
WORKDIR /tools

# Versies en checksums van het gereedschap. De checksums staan hier literaal: dat laat een
# gewijzigd artefact omvallen, waar een .sha256sum van dezelfde bron alleen de overdracht
# toetst. Bij een nieuwe versie horen nieuwe sommen; de hele weg staat in images/README.md.
#
# kubectl volgde eerder stable.txt, dus elke bouw een andere versie. Nu dezelfde minor als
# de OPI-image (operations-manager/Dockerfile): v1.33, binnen een minor van het sandbox-cluster
# (v1.32) en van ODCN (v1.34).
# renovate: datasource=github-releases depName=kubernetes/kubernetes
ARG KUBECTL_VERSION=v1.33.13
ARG KUBECTL_SHA256_AMD64=316d712726d857c20744c57cb36aa47cfc79bc0af7e82cebf3780244b654c073
ARG KUBECTL_SHA256_ARM64=9fe8aadd5aab9421978c7ac95de6fad304a3c4c0ce9dbf4127579779e0699080
# renovate: datasource=github-releases depName=kubernetes-sigs/kustomize extractVersion=^kustomize/v(?<version>.+)$
ARG KUSTOMIZE_VERSION=5.8.3
ARG KUSTOMIZE_SHA256_AMD64=cb9e31198d3f63b44848bd0afc4c8efc56e6cfef9c93a4a39a211940e6decd61
ARG KUSTOMIZE_SHA256_ARM64=9867b76482cfc6d25b546abc1d2b5a32bd137505aba640649b4b378f64f6d68f
# renovate: datasource=github-releases depName=getsops/sops
ARG SOPS_VERSION=v3.13.3
ARG SOPS_SHA256_AMD64=e5bec3346a873ae91d871550f3e698c1aad962aff462a080e40f25fde17fef6b
ARG SOPS_SHA256_ARM64=53b0abacd38ef1b12a66d6c100956691b9cefce018d91f81e73ddf7438b94d77
# renovate: datasource=github-releases depName=mikefarah/yq
ARG YQ_VERSION=v4.54.3
ARG YQ_SHA256_AMD64=129534601871538efe0ba4c5e62a34fb1d5f469bcb975c4fddeb467d82974973
ARG YQ_SHA256_ARM64=89f69310b61b68d1245065a1241d1fc843f7a36cd6103ffd77ad987613bd1b67
# renovate: datasource=github-releases depName=helm/helm
ARG HELM_VERSION=v3.22.1
ARG HELM_SHA256_AMD64=896cf63684a42a723d61c980369d6e588330927deb13676ca0d85006dd6da0ea
ARG HELM_SHA256_ARM64=4c29e286b279d170fa048ddfc3e4e83dcd069ca9c52102766ba672d7149e694d
# renovate: datasource=github-releases depName=helmfile/helmfile extractVersion=^v(?<version>.+)$
ARG HELMFILE_VERSION=1.8.6
ARG HELMFILE_SHA256_AMD64=2018c1c2a9a5f113f298565ad65199bde2a9c8f9b417a5237d998e55a8fd157b
ARG HELMFILE_SHA256_ARM64=99badd01aeff4e0478e925f2d10c3307a4e9ce0630033c4a77629bdcaf27760d
# renovate: datasource=github-releases depName=databus23/helm-diff extractVersion=^v(?<version>.+)$
ARG HELM_DIFF_VERSION=3.15.15
ARG HELM_DIFF_SHA256_AMD64=504e99410611daa70702362e1b10dc74929df8a912cb3f6b5d21d1ee9d0cb7d9
ARG HELM_DIFF_SHA256_ARM64=fc046bf3c3f63a435741fe8c37a9d740dfa17ea7f5f0c2a9da2c0222bb4384e6
# renovate: datasource=github-releases depName=viaduct-ai/kustomize-sops extractVersion=^v(?<version>.+)$
ARG KSOPS_VERSION=4.5.1
ARG KSOPS_SHA256_AMD64=9641e03a301bf2fc4b98d0e837a0351e1ca443ecd7a68b25e6af2149fbb2ef30
ARG KSOPS_SHA256_ARM64=c7bb562cc2d580a1decc6c77a35e4d35575fb01ca003425726004ecd13dc1cb5

# Download kubectl
RUN case "${TARGETARCH}" in \
      amd64) SHA256="${KUBECTL_SHA256_AMD64}" ;; \
      arm64) SHA256="${KUBECTL_SHA256_ARM64}" ;; \
      *) echo "geen kubectl-checksum voor TARGETARCH=${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && curl -fsSLo kubectl "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl" \
    && echo "${SHA256}  kubectl" | sha256sum -c - \
    && chmod +x kubectl

# Download kustomize
RUN case "${TARGETARCH}" in \
      amd64) SHA256="${KUSTOMIZE_SHA256_AMD64}" ;; \
      arm64) SHA256="${KUSTOMIZE_SHA256_ARM64}" ;; \
      *) echo "geen kustomize-checksum voor TARGETARCH=${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && ARCHIEF="kustomize_v${KUSTOMIZE_VERSION}_linux_${TARGETARCH}.tar.gz" \
    && curl -fsSLO "https://github.com/kubernetes-sigs/kustomize/releases/download/kustomize/v${KUSTOMIZE_VERSION}/${ARCHIEF}" \
    && echo "${SHA256}  ${ARCHIEF}" | sha256sum -c - \
    && tar xz -f "${ARCHIEF}" \
    && rm "${ARCHIEF}" \
    && chmod +x kustomize

# Download sops
RUN case "${TARGETARCH}" in \
      amd64) SHA256="${SOPS_SHA256_AMD64}" ;; \
      arm64) SHA256="${SOPS_SHA256_ARM64}" ;; \
      *) echo "geen sops-checksum voor TARGETARCH=${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && curl -fsSLo sops "https://github.com/getsops/sops/releases/download/${SOPS_VERSION}/sops-${SOPS_VERSION}.linux.${TARGETARCH}" \
    && echo "${SHA256}  sops" | sha256sum -c - \
    && chmod +x sops

# Download yq
RUN case "${TARGETARCH}" in \
      amd64) SHA256="${YQ_SHA256_AMD64}" ;; \
      arm64) SHA256="${YQ_SHA256_ARM64}" ;; \
      *) echo "geen yq-checksum voor TARGETARCH=${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && curl -fsSLo yq "https://github.com/mikefarah/yq/releases/download/${YQ_VERSION}/yq_linux_${TARGETARCH}" \
    && echo "${SHA256}  yq" | sha256sum -c - \
    && chmod +x yq

# Download helm
RUN case "${TARGETARCH}" in \
      amd64) SHA256="${HELM_SHA256_AMD64}" ;; \
      arm64) SHA256="${HELM_SHA256_ARM64}" ;; \
      *) echo "geen helm-checksum voor TARGETARCH=${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && ARCHIEF="helm-${HELM_VERSION}-linux-${TARGETARCH}.tar.gz" \
    && curl -fsSLO "https://get.helm.sh/${ARCHIEF}" \
    && echo "${SHA256}  ${ARCHIEF}" | sha256sum -c - \
    && tar xz -f "${ARCHIEF}" \
    && mv linux-${TARGETARCH}/helm . \
    && rm -rf "${ARCHIEF}" linux-${TARGETARCH} \
    && chmod +x helm

# Download helmfile
RUN case "${TARGETARCH}" in \
      amd64) SHA256="${HELMFILE_SHA256_AMD64}" ;; \
      arm64) SHA256="${HELMFILE_SHA256_ARM64}" ;; \
      *) echo "geen helmfile-checksum voor TARGETARCH=${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && ARCHIEF="helmfile_${HELMFILE_VERSION}_linux_${TARGETARCH}.tar.gz" \
    && curl -fsSLO "https://github.com/helmfile/helmfile/releases/download/v${HELMFILE_VERSION}/${ARCHIEF}" \
    && echo "${SHA256}  ${ARCHIEF}" | sha256sum -c - \
    && tar xz -f "${ARCHIEF}" \
    && rm "${ARCHIEF}" \
    && chmod +x helmfile

# Install helm-diff plugin (required by helmfile)
# Download pre-built release directly instead of using helm plugin install (faster)
# The tarball extracts to diff/, so we extract to plugins/ and rename
ENV HELM_DATA_HOME=/tools/helm-data
RUN case "${TARGETARCH}" in \
      amd64) SHA256="${HELM_DIFF_SHA256_AMD64}" ;; \
      arm64) SHA256="${HELM_DIFF_SHA256_ARM64}" ;; \
      *) echo "geen helm-diff-checksum voor TARGETARCH=${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && ARCHIEF="helm-diff-linux-${TARGETARCH}.tgz" \
    && mkdir -p $HELM_DATA_HOME/plugins \
    && curl -fsSLO "https://github.com/databus23/helm-diff/releases/download/v${HELM_DIFF_VERSION}/${ARCHIEF}" \
    && echo "${SHA256}  ${ARCHIEF}" | sha256sum -c - \
    && tar xz -f "${ARCHIEF}" -C $HELM_DATA_HOME/plugins \
    && rm "${ARCHIEF}" \
    && mv $HELM_DATA_HOME/plugins/diff $HELM_DATA_HOME/plugins/helm-diff

# Download KSOPS plugin
# KSOPS uses x86_64 instead of amd64 in release filenames
RUN case "${TARGETARCH}" in \
      amd64) KSOPS_ARCH=x86_64; SHA256="${KSOPS_SHA256_AMD64}" ;; \
      arm64) KSOPS_ARCH=arm64; SHA256="${KSOPS_SHA256_ARM64}" ;; \
      *) echo "geen ksops-checksum voor TARGETARCH=${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && ARCHIEF="ksops_${KSOPS_VERSION}_Linux_${KSOPS_ARCH}.tar.gz" \
    && curl -fsSLO "https://github.com/viaduct-ai/kustomize-sops/releases/download/v${KSOPS_VERSION}/${ARCHIEF}" \
    && echo "${SHA256}  ${ARCHIEF}" | sha256sum -c - \
    && tar xz -f "${ARCHIEF}" -C /tools \
    && rm "${ARCHIEF}" \
    && chmod +x /tools/ksops

# Verify all tools downloaded
RUN echo "=== Downloaded tools verification ===" && \
    echo "Target architecture: ${TARGETARCH}" && \
    echo "Directory contents:" && ls -la /tools/ && \
    echo "" && \
    echo "kubectl test:" && ./kubectl version --client && \
    echo "kustomize test:" && ./kustomize version && \
    echo "sops test:" && ./sops --version && \
    echo "yq test:" && ./yq --version && \
    echo "helm test:" && ./helm version && \
    echo "helmfile test:" && ./helmfile --version && \
    echo "" && \
    echo "=== KSOPS detailed check ===" && \
    echo "KSOPS file info:" && ls -la ./ksops && \
    echo "KSOPS file type:" && file ./ksops && \
    echo "KSOPS execution test:" && (./ksops --help 2>&1 | head -3 || echo "KSOPS execution failed in downloader stage") && \
    echo "=== Downloader verification complete ==="

# Final image based on ArgoCD
FROM ghcr.io/minbzk/base-images/argocd-rig:v3.5.13-rig2

# Switch to root to install packages and setup tools
USER root

# Install additional runtime dependencies and pick up Ubuntu security patches
# newer than the ArgoCD base image. Pebble comes with the Ubuntu base, nothing here runs it,
# and it carries Go CVEs of its own.
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    jq \
    file \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /usr/bin/pebble

# Copy all tools from downloader stage
COPY --from=tools-downloader /tools/kubectl /usr/local/bin/kubectl
COPY --from=tools-downloader /tools/kustomize /usr/local/bin/kustomize
COPY --from=tools-downloader /tools/sops /usr/local/bin/sops
COPY --from=tools-downloader /tools/yq /usr/local/bin/yq
COPY --from=tools-downloader /tools/helm /usr/local/bin/helm
COPY --from=tools-downloader /tools/helmfile /usr/local/bin/helmfile
COPY --from=tools-downloader /tools/ksops /usr/local/bin/ksops

# Copy helm plugins (including helm-diff required by helmfile)
COPY --from=tools-downloader /tools/helm-data /home/argocd/.local/share/helm

# Create kustomize plugin directory structure for KSOPS
RUN mkdir -p /home/argocd/.config/kustomize/plugin/viaduct.ai/v1/ksops

# Install KSOPS as kustomize plugin
RUN cp /usr/local/bin/ksops /home/argocd/.config/kustomize/plugin/viaduct.ai/v1/ksops/ksops

# Set proper ownership for argocd user
RUN chown -R 999:999 /home/argocd/.config /home/argocd/.local

# Create build info file
RUN echo "Image built on: $(date)" > /info.txt && \
    echo "KSOPS version: $(ksops --version 2>/dev/null || echo 'unknown')" >> /info.txt

# Set environment variables for KSOPS, kustomize plugins, and helm
ENV XDG_CONFIG_HOME=/home/argocd/.config
ENV KUSTOMIZE_PLUGIN_HOME=/home/argocd/.config/kustomize/plugin
ENV HELM_DATA_HOME=/home/argocd/.local/share/helm
ENV PATH=/usr/local/bin:$PATH

# Switch back to argocd user
USER 999

# Final verification of all tools and plugin setup
RUN echo "=== Final tool verification ===" && \
    echo "Current user: $(whoami)" && \
    echo "Current directory: $(pwd)" && \
    echo "PATH: $PATH" && \
    echo "" && \
    echo "=== Tool binaries ===" && \
    echo "kubectl:" && (kubectl version --client || echo "kubectl FAILED") && \
    echo "kustomize:" && (kustomize version || echo "kustomize FAILED") && \
    echo "sops:" && (sops --version || echo "sops FAILED") && \
    echo "yq:" && (yq --version || echo "yq FAILED") && \
    echo "helm:" && (helm version || echo "helm FAILED") && \
    echo "helmfile:" && (helmfile --version || echo "helmfile FAILED") && \
    echo "jq:" && (jq --version || echo "jq FAILED") && \
    echo "" && \
    echo "=== Helm plugins ===" && \
    echo "helm plugin list:" && (helm plugin list || echo "helm plugin list FAILED") && \
    echo "" && \
    echo "=== KSOPS specific checks ===" && \
    echo "ksops binary location:" && ls -la /usr/local/bin/ksops && \
    echo "ksops file type:" && file /usr/local/bin/ksops && \
    echo "ksops test run:" && (/usr/local/bin/ksops --help 2>&1 | head -5 || echo "ksops execution FAILED") && \
    echo "" && \
    echo "=== Plugin directory ===" && \
    echo "ksops plugin:" && ls -la /home/argocd/.config/kustomize/plugin/viaduct.ai/v1/ksops/ && \
    echo "plugin file:" && file /home/argocd/.config/kustomize/plugin/viaduct.ai/v1/ksops/ksops && \
    echo "" && \
    echo "=== Environment variables ===" && \
    echo "  XDG_CONFIG_HOME=$XDG_CONFIG_HOME" && \
    echo "  KUSTOMIZE_PLUGIN_HOME=$KUSTOMIZE_PLUGIN_HOME" && \
    echo "  HELM_DATA_HOME=$HELM_DATA_HOME" && \
    echo "  PATH=$PATH" && \
    echo "=== Verification complete ==="

WORKDIR /home/argocd
