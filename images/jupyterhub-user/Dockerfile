# De pod per gebruiker van JupyterHub: JupyterLab plus VS Code.
FROM quay.io/jupyter/minimal-notebook:2026-10-12

# renovate: datasource=github-releases depName=coder/code-server extractVersion=^v(?<version>.+)$
ARG CODE_SERVER_VERSION=4.146.0
# renovate: datasource=pypi depName=jupyter-vscode-proxy
ARG VSCODE_PROXY_VERSION=0.7
# renovate: datasource=pypi depName=jupyter-server-proxy
ARG SERVER_PROXY_VERSION=4.6.0
# renovate: datasource=pypi depName=jupyter-collaboration
ARG COLLABORATION_VERSION=5.0.4
# Geen datasource voor VS Code-extensiemarktplaats; handwerk.
# Uitzonderingslijst in tests/test_dockerfile_downloads_hebben_een_checksum.py.
ARG PYTHON_EXTENSION_VERSION=2026.4.0
ARG BASEDPYRIGHT_VERSION=1.40.2

# Het .deb van de release in plaats van install.sh van internet: het script verandert per bouw.
# code-server publiceert geen checksumbestand, dus deze sommen zijn van het artefact zelf berekend.
ARG TARGETARCH
ARG CODE_SERVER_SHA256_AMD64=e4825ae7afb441dfa63a4f579c121569de7c7958d2f35c3d18d803c8a3c7018f
ARG CODE_SERVER_SHA256_ARM64=485d87c3c8df5978a89419d4fed0b3e0604a9b203bd177c7effa47bf21055a97

USER root
RUN case "${TARGETARCH}" in \
      amd64) SHA256="${CODE_SERVER_SHA256_AMD64}" ;; \
      arm64) SHA256="${CODE_SERVER_SHA256_ARM64}" ;; \
      *) echo "geen code-server-checksum voor TARGETARCH=${TARGETARCH}" >&2; exit 1 ;; \
    esac \
 && PAKKET="/tmp/code-server_${CODE_SERVER_VERSION}_${TARGETARCH}.deb" \
 && curl -fsSL -o "${PAKKET}" "https://github.com/coder/code-server/releases/download/v${CODE_SERVER_VERSION}/code-server_${CODE_SERVER_VERSION}_${TARGETARCH}.deb" \
 && echo "${SHA256}  ${PAKKET}" | sha256sum -c - \
 && dpkg -i "${PAKKET}" \
 && rm "${PAKKET}"
USER ${NB_UID}

# jupyter-vscode-proxy 0.7 declareert geen dependencies, dus jupyter-server-proxy expliciet erbij.
RUN pip install --no-cache-dir \
      "jupyter-server-proxy==${SERVER_PROXY_VERSION}" \
      "jupyter-vscode-proxy==${VSCODE_PROXY_VERSION}" \
      "jupyter-collaboration==${COLLABORATION_VERSION}"

# Extensies van Open VSX (niet van Microsoft); basedpyright in plaats van Pylance. Geen AI-extensies.
RUN code-server --install-extension "ms-python.python@${PYTHON_EXTENSION_VERSION}" \
 && code-server --install-extension "detachhead.basedpyright@${BASEDPYRIGHT_VERSION}"

# Zet het meegebakken Copilot-chatpaneel van code-server uit.
COPY --chown=${NB_UID}:${NB_GID} code-server-settings.json /home/${NB_USER}/.local/share/code-server/User/settings.json
