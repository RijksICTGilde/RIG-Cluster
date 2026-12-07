"""Where the vault sits on a cluster, derived from the cluster config in one place.

The address OPI dials, the address the init container dials, the NetworkPolicy peer a
project's pods are allowed to reach and the link on the project page all come out of this
one derivation, so they cannot drift apart.
"""

from __future__ import annotations

from dataclasses import dataclass

from opi.core.cluster_config import get_namespace, get_openbao_config


@dataclass(frozen=True)
class VaultEndpoint:
    """The vault of one cluster, as everything above this needs it."""

    #: What a client dials, in-cluster. Plain HTTP: the hop stays inside the cluster and
    #: the sidecar-less OpenBao pods carry no certificate of their own.
    address: str
    #: Namespace OpenBao runs in, for the NetworkPolicy peer.
    namespace: str
    #: Pod labels of the OpenBao pods, so the peer is that workload and not the whole
    #: operations namespace (which also holds the database and OPI itself).
    pod_labels: dict[str, str]
    #: The port, for the egress rule.
    port: int
    #: The ``iss`` claim this cluster puts in a service-account token, which the JWT mount
    #: is bound to. Per cluster: Kind and OpenShift do not issue the same string.
    token_issuer: str
    #: The URL a person opens, which answers through the authorization wall.
    ui_url: str


#: Pod label the OpenBao Deployment carries. Change it in the component's manifests and
#: change it here: a NetworkPolicy peer that matches nothing fails as a connect timeout.
OPENBAO_POD_LABELS = {"app": "openbao"}


def vault_endpoint(cluster: str) -> VaultEndpoint | None:
    """The vault on *cluster*, or None when that cluster has none."""
    config = get_openbao_config(cluster)
    if config is None:
        return None
    port = int(config["port"])
    return VaultEndpoint(
        address=f"http://{config['host']}:{port}",
        namespace=get_namespace(cluster),
        pod_labels=OPENBAO_POD_LABELS,
        port=port,
        token_issuer=str(config["token_issuer"]),
        ui_url=f"https://{config['ui_host']}",
    )
