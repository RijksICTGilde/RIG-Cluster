"""Tests for the tenant baseline NetworkPolicy.

Regression coverage for a HIGH tenant-isolation finding: OPI used to write an
allow-all NetworkPolicy (podSelector {}, ingress [{}], egress [{}]) into every
tenant namespace, which defeated egress containment platform-wide and nullified
any later default-deny.

The replacement is a permissive-by-default baseline that nonetheless blocks
cross-tenant traffic: it allows the deployment's own pods to talk to each
other, the platform/operations namespace, the backup destination, and the
ingress controller, plus internet egress (without restriction beyond blocking
the cloud-metadata IP). It is emitted ONCE per deployment, selecting pods via
the `deployment: <name>` label so multiple components share one policy. Pods
zonder dat label (helm, helmfile) krijgen een tweede render van hetzelfde
template; zie tests/test_namespace_network_policies.py.

The wider test suite fails at collection on this interpreter (pre-existing
Python 3.14 beta + pydantic + fastapi import break). This module deliberately
avoids importing FastAPI: it renders the template directly and inspects the
project_manager source, so it runs in isolation via
`pytest tests/test_tenant_baseline_netpol.py --noconftest`.
"""

import os

from opi.core.cluster_config import get_ops_egress
from opi.generation.manifests import render_template
from ruamel.yaml import YAML
from tests import project_manager_sources

MANIFESTS_DIR = os.path.join(os.path.dirname(__file__), "..", "manifests")


def _render_baseline(**overrides):
    values = {
        "name": "myapp-tenant-baseline-network-policy",
        "namespace": "rig-myproject",
        "deployment_selector": "myapp",
        "ops_namespace": "rig-system",
        "backup_namespace": "rig-backup-destination",
        "ingress_controller_selector": {
            "namespace": "ingress-nginx",
            "pod_labels": {},
        },
        "project_infra_namespace": "rig-myproject-infrastructure",
        "ops_egress": get_ops_egress("odcn-production"),
        "cluster_cidrs": None,
    }
    values.update(overrides)
    result = render_template("tenant-baseline-network-policy.yaml.jinja", values)
    return result, YAML().load(result)


def _has_empty_allow_all_rule(rules) -> bool:
    """An allow-all rule is an empty mapping or one with only empty selectors.

    Kubernetes treats `- {}` (and a rule whose only key is an empty
    namespaceSelector) as "allow everything", which is exactly what this fix
    must never emit.
    """
    for rule in rules or []:
        if rule in (None, {}):
            return True
        # `- from: [{}]` / `- to: [{}]` also means allow-all.
        for direction in ("from", "to"):
            peers = rule.get(direction)
            if peers is not None:
                for peer in peers:
                    if peer in (None, {}):
                        return True
    return False


class TestAllowAllTemplateRemoved:
    def test_allow_all_template_file_is_gone(self):
        path = os.path.join(MANIFESTS_DIR, "allow-all-network-policy.yaml.jinja")
        assert not os.path.exists(path), "the unrestricted allow-all NetworkPolicy template must be deleted"

    def test_project_manager_no_longer_renders_allow_all(self):
        source = project_manager_sources.source_text()
        # The render/manifest-list strings must be gone. Comments may mention
        # the term historically, so match the template filename specifically.
        assert "allow-all-network-policy.yaml.jinja" not in source
        assert source.count("tenant-baseline-network-policy.yaml.jinja") >= 2, (
            "both call sites (infrastructure namespace + per-deployment) must emit the baseline template"
        )

    def test_elk_renderpunt_geeft_de_ops_egress_mee(self):
        """Een vergeten ``ops_egress`` of ``cluster_cidrs`` valt niet op in de uitvoer.

        Jinja staat op de standaard Undefined, dus een vergeten lijst rendert als een lege
        lus: geen egress naar de gedeelde services, en geen except op de internetregel,
        beide zonder foutmelding. Daarom telt deze test de aanroepen.
        """
        source = project_manager_sources.source_text()
        # deployment_selector komt alleen in de variabelen van deze template voor, dus het
        # aantal ervan is het aantal renderpunten.
        renderpunten = source.count('"deployment_selector":')
        assert renderpunten >= 2, "beide renderpunten van de baseline moeten hun variabelen zetten"
        for sleutel in ("ops_egress", "cluster_cidrs"):
            assert source.count(f'"{sleutel}": get_{sleutel}(') >= renderpunten, (
                f"elk renderpunt van de baseline moet {sleutel} meegeven, anders rendert de "
                f"template die regel stil als leeg"
            )

    def test_per_component_emission_is_removed(self):
        """The per-component emission caused file collisions (last write wins).
        The baseline must now be emitted ONCE per deployment, not per component.
        """
        source = project_manager_sources.source_text()
        # The old branch-on-manifest-name is gone.
        assert 'if manifest_name == "tenant-baseline-network-policy":' not in source

    def test_deployment_baseline_uses_per_deployment_name(self):
        """The emitted resource/file name must be prefixed with the deployment
        so two deployments in the same namespace don't collide on disk or in
        the cluster.
        """
        source = project_manager_sources.source_text()
        assert 'f"{deployment_name}-tenant-baseline"' in source, (
            "per-deployment baseline emission must namespace its resource name with the deployment"
        )


class TestPerDeploymentBaseline:
    def test_renders_valid_yaml_networkpolicy(self):
        _, doc = _render_baseline()
        assert doc["kind"] == "NetworkPolicy"
        assert doc["metadata"]["name"] == "myapp-tenant-baseline-network-policy"
        assert doc["metadata"]["namespace"] == "rig-myproject"
        assert set(doc["spec"]["policyTypes"]) == {"Ingress", "Egress"}

    def test_selector_targets_only_this_deployment(self):
        """Per-deployment scope: select pods carrying `deployment: <name>`.
        Other deployments in the same namespace and helm/helmfile pods (no
        such label) are intentionally not selected.
        """
        _, doc = _render_baseline(deployment_selector="myapp")
        sel = doc["spec"]["podSelector"]
        assert sel == {"matchLabels": {"deployment": "myapp"}}

    def test_no_empty_allow_all_egress(self):
        raw, doc = _render_baseline()
        assert "egress:\n    - {}" not in raw
        assert "egress: [{}]" not in raw
        assert not _has_empty_allow_all_rule(doc["spec"]["egress"]), (
            "egress must not contain an empty allow-all rule (the core of the vulnerability)"
        )

    def test_no_empty_allow_all_ingress(self):
        raw, doc = _render_baseline()
        assert "ingress:\n    - {}" not in raw
        assert "ingress: [{}]" not in raw
        assert not _has_empty_allow_all_rule(doc["spec"]["ingress"])

    def test_dns_egress_is_present(self):
        _, doc = _render_baseline()
        dns_rules = [rule for rule in doc["spec"]["egress"] if any(p.get("port") == 53 for p in rule.get("ports", []))]
        assert dns_rules, "DNS egress (port 53) must be allowed or nothing resolves"
        protocols = {p["protocol"] for rule in dns_rules for p in rule["ports"]}
        assert {"UDP", "TCP"} <= protocols

    def test_intra_deployment_ingress_uses_label_selector(self):
        """Pods of the same deployment talk to each other via the deployment
        label, not via a namespace-wide podSelector {} that would also expose
        unrelated deployments sharing the namespace.
        """
        _, doc = _render_baseline(deployment_selector="myapp")
        ingress = doc["spec"]["ingress"]
        assert any(
            any(peer == {"podSelector": {"matchLabels": {"deployment": "myapp"}}} for peer in rule.get("from", []))
            for rule in ingress
        )

    def test_platform_namespaces_are_allow_listed(self):
        """Operations (OPI / shared datastores / Keycloak), backup, and the
        ingress controller must always be reachable from a deployment pod.
        Cluster-specific names flow in via cluster_config.
        """
        _, doc = _render_baseline(
            ops_namespace="rig-prd-operations",
            backup_namespace="rig-prd-backup",
            ingress_controller_selector={
                "namespace": "openshift-ingress",
                "pod_labels": {
                    "ingresscontroller.operator.openshift.io/deployment-ingresscontroller": "rig",
                },
            },
        )
        ingress_targets = {
            peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]
            for rule in doc["spec"]["ingress"]
            for peer in rule.get("from", [])
            if peer.get("namespaceSelector", {}).get("matchLabels")
        }
        egress_targets = {
            peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]
            for rule in doc["spec"]["egress"]
            for peer in rule.get("to", [])
            if peer.get("namespaceSelector", {}).get("matchLabels")
        }
        assert {"rig-prd-operations", "openshift-ingress", "rig-prd-backup"} <= ingress_targets
        assert {"rig-prd-operations", "rig-prd-backup"} <= egress_targets

    def test_internet_egress_is_permissive(self):
        """De baseline laat HTTP/HTTPS egress open zodat tenant-apps externe
        APIs kunnen aanroepen. Strikter beleid is een latere stap.
        """
        _, doc = _render_baseline()
        ip_rules = [
            rule for rule in doc["spec"]["egress"] if any(peer.get("ipBlock") for peer in rule.get("to", []) or [])
        ]
        assert ip_rules, "must allow generic internet egress for HTTP/HTTPS"
        flat_ports = {p["port"] for rule in ip_rules for p in rule.get("ports", [])}
        assert 443 in flat_ports
        assert 80 in flat_ports

    def test_project_infra_namespace_included_when_distinct(self):
        """When the project has its own infrastructure namespace (dedicated
        CNPG), it gets an explicit egress allow-list entry."""
        _, doc = _render_baseline(project_infra_namespace="rig-myproject-infrastructure")
        egress_targets = {
            peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]
            for rule in doc["spec"]["egress"]
            for peer in rule.get("to", [])
            if peer.get("namespaceSelector", {}).get("matchLabels")
        }
        assert "rig-myproject-infrastructure" in egress_targets

    def test_project_infra_namespace_skipped_when_equals_ops(self):
        """Avoid emitting a redundant duplicate rule when the project's infra
        namespace would equal the ops namespace (e.g. shared-only projects).
        """
        _, doc = _render_baseline(
            ops_namespace="rig-prd-operations",
            project_infra_namespace="rig-prd-operations",
        )
        # Alleen de namespace-brede regels: de ops-egress noemt dezelfde namespace per
        # service, en die regels zijn juist bedoeld om naast elkaar te bestaan.
        namespace_wide = [
            peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]
            for rule in doc["spec"]["egress"]
            for peer in rule.get("to", [])
            if peer.get("namespaceSelector", {}).get("matchLabels") and "podSelector" not in peer
        ]
        assert namespace_wide.count("rig-prd-operations") == 0


class TestInfrastructureNamespaceVariant:
    """The infrastructure-namespace call site renders the same template but
    without a deployment selector (it covers the CNPG operator + cluster pods).
    """

    def test_renders_with_namespace_wide_selector(self):
        _, doc = _render_baseline(
            deployment_selector=None,
            allowed_ingress_namespaces=["rig-myproject"],
        )
        # No matchLabels: applies to the whole namespace.
        assert doc["spec"]["podSelector"] == {}

    def test_allowed_ingress_namespaces_are_emitted(self):
        _, doc = _render_baseline(
            deployment_selector=None,
            allowed_ingress_namespaces=["rig-myproject", "rig-myproject-staging"],
        )
        ingress_targets = {
            peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]
            for rule in doc["spec"]["ingress"]
            for peer in rule.get("from", [])
            if peer.get("namespaceSelector", {}).get("matchLabels")
        }
        assert {"rig-myproject", "rig-myproject-staging"} <= ingress_targets


def _ingress_namespaces(doc) -> set[str]:
    return {
        peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]
        for rule in doc["spec"]["ingress"]
        for peer in rule.get("from", [])
        if peer.get("namespaceSelector", {}).get("matchLabels")
    }


class TestCnpgOperatorIngress:
    """The CNPG operator must reach the dedicated cluster's pods (RC-17): without an
    ingress allowance for its namespace the operator cannot extract instance status,
    the Cluster never becomes Ready and its ArgoCD health stays Unknown.
    """

    def test_infra_namespace_allows_the_operator_namespace(self):
        _, doc = _render_baseline(deployment_selector=None, database_operator_namespace="cnpg-system")
        assert "cnpg-system" in _ingress_namespaces(doc)

    def test_regular_namespace_does_not_allow_the_operator_namespace(self):
        # A per-deployment (regular app) policy hosts no CNPG cluster, so it must NOT
        # open ingress from the operator namespace.
        _, doc = _render_baseline(deployment_selector="myapp", database_operator_namespace=None)
        assert "cnpg-system" not in _ingress_namespaces(doc)


class TestDeploymentLabelOnPods:
    """Pods need the `deployment: <name>` label or the per-deployment selector
    selects nothing.
    """

    def test_deployment_template_carries_deployment_label(self):
        """Op het gerenderde manifest, niet op de sjabloontekst: de labelwaarde gaat
        door een filter, dus de letterlijke vorm in het sjabloon zegt niets meer."""
        rendered = render_template(
            "deployment.yaml.jinja",
            {
                "name": "myapp-web",
                "deployment_name": "myapp",
                "namespace": "rig-myproject",
                "project": {"name": "myproject"},
                "cluster": "sandboxed-local",
                "pod_replacement_mode": "RollingUpdate",
                "replicas": 1,
                "application_port": 8080,
                "imageURL": "ghcr.io/org/web:1",
                "imagePullPolicy": "IfNotPresent",
            },
        )
        pod_labels = YAML().load(rendered)["spec"]["template"]["metadata"]["labels"]
        assert pod_labels["deployment"] == "myapp", (
            "pod template metadata must include a `deployment` label so the NetworkPolicy selector matches"
        )


class TestExterneEgressBlijftBeperktTot443En80:
    """De mailrelay leunt op deze eigenschap, dus hij wordt hier vastgepind.

    De upstream mailserver authenticeert niet en vertrouwt op ons uitgaande IP
    (gemeten 17-08-2026, zie docs/operations/ron-koppeling.md). Daardoor is dit baseline-beleid
    het enige dat een tenant dwingt via de relay te mailen: kan een pod
    145.21.161.201:25 bereiken, dan mailt hij namens onze organisatie zonder limiet,
    zonder From-policy, zonder DKIM en zonder log.

    Vandaag kan dat niet, want de enige egressregel richting buiten staat hier
    hardgecodeerd op 443 en 80. Dat is een stilzwijgende eigenschap waar iemand over
    een jaar in een enkele regel een poort aan toevoegt zonder te weten waar het op
    rust. Deze test is die waarschuwing.
    """

    @staticmethod
    def _externe_egresspoorten(doc) -> set:
        """Poorten van elke egressregel die naar een ipBlock buiten het cluster wijst."""
        poorten = set()
        for rule in doc["spec"].get("egress") or []:
            for peer in rule.get("to") or []:
                if "ipBlock" in peer:
                    for port in rule.get("ports") or []:
                        poorten.add((port.get("protocol"), port.get("port")))
        return poorten

    def test_alleen_443_en_80_gaan_naar_buiten(self):
        _, doc = _render_baseline()
        assert self._externe_egresspoorten(doc) == {("TCP", 443), ("TCP", 80)}

    def test_smtp_poorten_staan_er_niet_bij(self):
        """Expliciet, zodat een faalmelding meteen zegt waar het over gaat."""
        _, doc = _render_baseline()
        poorten = {poort for _, poort in self._externe_egresspoorten(doc)}
        for smtp in (25, 465, 587):
            assert smtp not in poorten, (
                f"poort {smtp} naar buiten maakt de mailrelay omzeilbaar: een tenant kan dan "
                "rechtstreeks bij de upstream mailserver, die niet authenticeert. "
                "Zie docs/operations/ron-koppeling.md."
            )

    def test_geen_ongelimiteerde_externe_egress(self):
        """Een ipBlock-regel zonder poorten betekent alle poorten."""
        _, doc = _render_baseline()
        for rule in doc["spec"].get("egress") or []:
            if any("ipBlock" in peer for peer in rule.get("to") or []):
                assert rule.get("ports"), "een externe egressregel zonder poortenlijst opent alles"


class TestOpsEgressPerService:
    """De egress naar de operations-namespace is per service, niet per namespace.

    Een regel op de hele namespace opende ook ArgoCD, Prometheus en de interne poorten
    van OPI en Keycloak voor elke tenant-pod.
    """

    @staticmethod
    def _ops_rules(doc, ops_namespace: str = "rig-system") -> list:
        return [
            rule
            for rule in doc["spec"]["egress"]
            for peer in rule.get("to") or []
            if peer.get("namespaceSelector", {}).get("matchLabels", {}).get("kubernetes.io/metadata.name")
            == ops_namespace
        ]

    def test_geen_namespace_brede_regel_naar_de_ops_namespace(self):
        _, doc = _render_baseline()
        for rule in self._ops_rules(doc):
            for peer in rule["to"]:
                assert peer.get("podSelector"), "een regel naar de ops-namespace zonder podSelector opent alles"
            assert rule.get("ports"), "een regel naar de ops-namespace zonder poorten opent elke poort"

    def test_elke_dienst_krijgt_zijn_eigen_labels_en_poort(self):
        _, doc = _render_baseline()
        gerenderd = {
            (
                tuple(sorted(peer["podSelector"]["matchLabels"].items())),
                tuple(port["port"] for port in rule["ports"]),
            )
            for rule in self._ops_rules(doc)
            for peer in rule["to"]
        }
        verwacht = {
            (tuple(sorted(service["pod_labels"].items())), tuple(service["ports"]))
            for service in get_ops_egress("odcn-production")
        }
        assert gerenderd == verwacht


class TestElkDatabaseEndpointHeeftEenOpsEgressRegel:
    """Een app die de gedeelde database bereikt moet een regel hebben voor de pods die
    hij echt aanspreekt.

    Issue #116 zet een CNPG Pooler voor rig-db. Die pods dragen ``cnpg.io/poolerName``
    en niet ``cnpg.io/cluster``, dus een regel op alleen de cluster-labels sluit apps
    die de pooler gebruiken buiten. Zodra er een sleutel ``database_pooler`` in
    cluster_config komt, valt deze test om tot er ook een ops_egress-regel voor is.
    """

    #: Keys in cluster_config naming a database endpoint, beside postgres_servers, which
    #: names one per major version.
    ENDPOINT_KEYS = ("database_pooler",)

    def test_elk_cluster_dekt_zijn_database_endpoints(self):
        from opi.core.cluster_config import CLUSTER_CONFIG, get_ops_egress

        for cluster_name, config in CLUSTER_CONFIG.items():
            covered = {service["endpoint"] for service in get_ops_egress(cluster_name)}
            expected = [f"postgres_{version}" for version in config["postgres_servers"]]
            expected += [key for key in self.ENDPOINT_KEYS if key in config]
            for endpoint in expected:
                assert endpoint in covered, (
                    f"cluster '{cluster_name}' heeft '{endpoint}' maar geen ops_egress-regel ervoor: "
                    "een app die dat endpoint gebruikt komt er niet bij"
                )


class TestDeInternetregelSluitHetClusterUit:
    """0.0.0.0/0 dekt ook elk pod-IP in het cluster, dus de pod- en service-CIDR horen
    in de except. Zonder cluster_cidrs blijft de regel zoals hij was.
    """

    @staticmethod
    def _ipblocks(doc) -> list[dict]:
        return [peer["ipBlock"] for rule in doc["spec"]["egress"] for peer in rule.get("to") or [] if "ipBlock" in peer]

    def test_zonder_cluster_cidrs_verandert_er_niets(self):
        _, doc = _render_baseline(cluster_cidrs=None)
        assert self._ipblocks(doc) == [{"cidr": "0.0.0.0/0"}, {"cidr": "::/0"}]

    def test_de_cidrs_komen_in_de_except_van_hun_eigen_adresfamilie(self):
        _, doc = _render_baseline(
            cluster_cidrs={"ipv4": ["10.244.0.0/16", "10.96.0.0/16"], "ipv6": ["fd00:10:244::/56"]}
        )
        assert self._ipblocks(doc) == [
            {"cidr": "0.0.0.0/0", "except": ["10.244.0.0/16", "10.96.0.0/16"]},
            {"cidr": "::/0", "except": ["fd00:10:244::/56"]},
        ]

    def test_een_adresfamilie_zonder_cidrs_houdt_zijn_blok_ongewijzigd(self):
        """Sandboxed-local is single-stack: alleen het IPv4-blok krijgt een except."""
        _, doc = _render_baseline(cluster_cidrs={"ipv4": ["10.244.0.0/16"]})
        assert self._ipblocks(doc)[1] == {"cidr": "::/0"}
