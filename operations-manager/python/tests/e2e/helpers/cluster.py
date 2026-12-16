"""Live-cluster verification helpers for sandbox E2E tests.

Thin ``kubectl`` wrappers used to prove that a project's services were actually
provisioned into the cluster (namespace secrets, PVCs, ingress, sidecars, ...),
not just declared in the project YAML.

kubectl talks to whatever context is active unless the caller names one with
``context`` (the sandbox is a local Kind cluster, context ``kind-rig-sandbox``).
When kubectl is not installed or cannot reach a cluster, ``kubectl_available()``
returns False so the caller can skip cleanly - these checks only make sense on
the machine that runs the sandbox.
"""

from __future__ import annotations

import base64
import contextlib
import datetime
import json
import logging
import re
import shlex
import socket
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from functools import lru_cache
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Generator

logger = logging.getLogger(__name__)


class KubectlTimeout(subprocess.SubprocessError):
    """Een kubectl-aanroep die zijn tijd niet haalde, zonder het commando in de melding.

    ``subprocess.TimeoutExpired`` zet de hele argv in zijn tekst, en pytest schrijft de tekst
    van een uitzondering in het verslag. Erft van ``SubprocessError``, zodat
    ``kubectl_available`` hem blijft vangen zoals hij de time-out eerst ving.
    """


def _run(
    args: list[str], *, timeout: float = 30.0, invoer: str | None = None, context: str | None = None
) -> subprocess.CompletedProcess[str]:
    """kubectl met deze argumenten. ``invoer`` gaat over stdin naar het proces.

    Die stdin is er voor ``_run_psql_once``: het wachtwoord gaat daarlangs in plaats van via
    de argv. ``context`` noemt het cluster expliciet, in plaats van de huidige context te
    nemen die een andere sessie ondertussen kan omzetten.
    """
    try:
        return subprocess.run(
            ["kubectl", *(["--context", context] if context else []), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            input=invoer,
        )
    except subprocess.TimeoutExpired:
        # `from None` en niet `from fout`: een gekoppelde uitzondering wordt in de traceback
        # gewoon afgedrukt, argv en al. De eerste argumenten benoemen de aanroep; de rest
        # blijft eruit, zodat een aanroeper die er ooit een waarde in zet hem hier niet
        # alsnog opschrijft.
        raise KubectlTimeout(f"kubectl {' '.join(args[:4])} haalde {timeout:.0f}s niet") from None


@lru_cache(maxsize=4)
def kubectl_available(context: str | None = None) -> bool:
    """True if kubectl is installed and can reach this cluster (the current one by default)."""
    try:
        return _run(["get", "namespaces"], timeout=15.0, context=context).returncode == 0
    except FileNotFoundError:
        return False
    except subprocess.SubprocessError:
        return False


def namespace_exists(namespace: str) -> bool:
    return _run(["get", "namespace", namespace]).returncode == 0


def get_json(kind: str, namespace: str) -> dict[str, Any]:
    """Return the parsed ``kubectl get <kind> -n <namespace> -o json`` output."""
    result = _run(["get", kind, "-n", namespace, "-o", "json"])
    if result.returncode != 0:
        return {"items": []}
    return json.loads(result.stdout or '{"items": []}')


def get_json_strict(*args: str, timeout: float = 60.0, context: str | None = None) -> dict[str, Any]:
    """``kubectl get <args> -o json``, waarbij een mislukte lezing een FOUT is.

    ``get_json`` hierboven geeft bij een fout ``{"items": []}`` terug, en voor een toets die
    op afwezigheid meet is dat precies verkeerd: een kubectl die niet kon lezen ziet er dan
    uit als een cluster waar het gezochte niet staat. Neemt een vrije argumentenlijst, zodat
    ook een enkel object (``get secret <naam> -n <ns>``) te lezen is.
    """
    result = _run([*args, "-o", "json"], timeout=timeout, context=context)
    if result.returncode != 0:
        raise RuntimeError(
            f"kubectl {' '.join(args)} mislukte (exit {result.returncode}): {result.stderr.strip()[:300]}"
        )
    return json.loads(result.stdout)


def secret_values(namespace: str, name: str) -> dict[str, str]:
    """De ontcijferde ``data`` van een secret."""
    data = get_json_strict("get", "secret", name, "-n", namespace).get("data") or {}
    return {sleutel: base64.b64decode(waarde).decode() for sleutel, waarde in data.items()}


def deployment_database_secret(project: str, deployment: str) -> dict[str, str]:
    """Het databasesecret van een deployment, ontcijferd.

    De naam wordt opgezocht in plaats van samengesteld: hij volgt uit de secretnaamgeving
    van OPI en niet uit de deploymentnaam alleen.
    """
    namespace = f"rig-{project}"
    namen = [
        item["metadata"]["name"]
        for item in get_json_strict("get", "secrets", "-n", namespace)["items"]
        if deployment in item["metadata"]["name"] and "database" in item["metadata"]["name"].lower()
    ]
    assert namen, f"geen databasesecret voor deployment '{deployment}' in {namespace}"
    return secret_values(namespace, namen[0])


#: Laatste regel van elk statement dat via ``run_psql`` loopt. Komt hij niet terug, dan heeft
#: de pod de uitvoer van psql niet doorgegeven en is er niets gemeten.
PSQL_SLUITSTUK = "psql-uitvoer-compleet"


def run_psql(
    sql: str,
    *,
    host: str,
    user: str,
    database: str,
    password: str,
    namespace: str = "rig-system",
    timeout: float = 300.0,
    pogingen: int = 3,
) -> tuple[int, str]:
    """SQL tegen een databaseserver op het cluster, in een eigen pod.

    De herhaling is geen ruimte voor toeval maar voor de pod. ``kubectl run --rm -i`` hangt
    aan een container die nog moet starten, en op een druk cluster haalt hij die soms niet:
    dan komt hij terug met exitcode NUL en alleen zijn eigen opruimregel, en is alles wat
    psql schreef weg. Dat is de vorm die rood gaf op werk dat gewoon gelukt was, en erger:
    op een SCHRIJFactie staat een kale ``assert code == 0`` dan groen terwijl er niets
    geschreven is. Daarom moet ``PSQL_SLUITSTUK`` echt terugkomen voordat een uitkomst
    geldig is. Een echte SQL-fout draagt ``ERROR:`` en gaat meteen terug, zodat een fout in
    het statement niet achter een herhaling verdwijnt.

    Die herhaling stelt een eis aan de aanroeper: bij een verloren uitvoer is het statement
    wel UITGEVOERD, dus elk statement dat hier doorheen gaat moet een tweede keer kunnen.
    Zet dus ``DROP TABLE IF EXISTS`` voor een ``CREATE TABLE``, en een ``ON CONFLICT`` op
    een INSERT die niet mag verdubbelen.

    Het statement en het wachtwoord gaan over stdin, zie ``_run_psql_once``. Wat daar wel als
    ARGUMENT van de pod meegaat, loopt langs de variabele-expansie van Kubernetes: die leest
    ``$$`` als een ontsnapte ``$``, en postgres antwoordt dan ``syntax error at or near "$"``.

    Geeft (exitcode, uitvoer) terug, met de sluitstukregel eruit gefilterd. De uitvoer is
    stdout en stderr aan elkaar: ``kubectl run --rm`` schrijft zijn eigen "pod ... deleted"
    daar tussendoor.
    """
    code, uit = 1, ""
    for poging in range(1, pogingen + 1):
        code, uit = _run_psql_once(
            f"{sql.rstrip().rstrip(';')}; SELECT '{PSQL_SLUITSTUK}';",
            host=host,
            user=user,
            database=database,
            password=password,
            namespace=namespace,
            timeout=timeout,
        )
        if "ERROR:" in uit:
            return code, uit
        if PSQL_SLUITSTUK in uit:
            schoon = "\n".join(regel for regel in uit.splitlines() if regel.strip() != PSQL_SLUITSTUK)
            return code, schoon.strip()
        logger.warning("psql-pod gaf niets terug (exit %d, poging %d): %s", code, poging, uit[:200])
    return code or 1, uit


def _run_psql_once(
    sql: str,
    *,
    host: str,
    user: str,
    database: str,
    password: str,
    namespace: str,
    timeout: float,
) -> tuple[int, str]:
    """Een pod die het statement uitvoert, met het wachtwoord over STDIN.

    Het wachtwoord stond hier eerst als ``--env PGPASSWORD=<waarde>`` in de argv van
    ``kubectl run``, en dat is drie keer een lek voor een wachtwoord dat langs deze weg het
    SUPERUSER-wachtwoord van de gedeelde sandbox-database kan zijn: kubectl zet zo'n ``--env``
    in klare tekst in ``spec.containers[].env[].value`` (leesbaar met ``kubectl get pod -o
    yaml`` zolang de pod leeft, in etcd, en in de body van het create-verzoek), een time-out
    schrijft de hele argv in het pytest-verslag, en de argv staat in de procestabel van de
    machine die de suite draait.

    Daarom is de argv van de pod ``sh -s`` en komt het script over stdin. Dat is ook wat
    ``opi/connectors/postgres.py`` doet, en om dezelfde reden: "Connection parameters are
    passed via the environment, never via the command line". Binnen de pod staat het
    wachtwoord in de omgeving van psql en niet in zijn argv.
    """
    script = (
        f"export PGPASSWORD={shlex.quote(password)}\n"
        f"exec psql -h {shlex.quote(host)} -U {shlex.quote(user)} -d {shlex.quote(database)}"
        f" -v ON_ERROR_STOP=1 -tAc {shlex.quote(sql)}\n"
    )
    result = _run(
        [
            "-n",
            namespace,
            "run",
            f"psql-e2e-{uuid.uuid4().hex[:8]}",
            "--rm",
            "-i",
            "--restart=Never",
            "--image=postgres:16-alpine",
            "--command",
            "--",
            "sh",
            "-s",
        ],
        timeout=timeout,
        invoer=script,
    )
    return result.returncode, (result.stdout + result.stderr).strip()


def resource_names(kind: str, namespace: str) -> list[str]:
    return [item["metadata"]["name"] for item in get_json(kind, namespace).get("items", [])]


def resource_names_by_label(kind: str, namespace: str, label_selector: str) -> list[str]:
    """Names of ``kind`` in ``namespace`` matching a ``key=value`` label selector."""
    result = _run(["get", kind, "-n", namespace, "-l", label_selector, "-o", "name"])
    if result.returncode != 0:
        return []
    return [line.split("/", 1)[-1] for line in result.stdout.split() if line.strip()]


def _project_namespaces(project_name: str) -> list[str]:
    """OPI-created namespaces belonging to a project (main + any infra namespace).

    Matches on the ``created-by=operations-manager`` label and the project name in
    the namespace name, so it catches ``rig-<project>`` and any infra-namespace
    variant without hard-coding the cluster prefix.
    """
    result = _run(["get", "namespaces", "-l", "created-by=operations-manager", "-o", "name"])
    if result.returncode != 0:
        return []
    names = [line.split("/", 1)[-1] for line in result.stdout.split() if line.strip()]
    return [ns for ns in names if project_name in ns]


def wait_for_project_apps_healthy(project_name: str, *, timeout: float, interval: float = 5.0) -> bool:
    """Wait until the project's ArgoCD app(s) exist and report health ``Healthy``.

    This is the same condition ``create_project`` blocks on, so a create fixture
    that waits for it no longer returns (and tears down) while the async
    create_project task is still provisioning - which would otherwise delete the
    app out from under the running task and jam the worker.

    Best-effort: returns True immediately when kubectl is unavailable (so tests in
    a kubectl-less environment keep their previous behaviour) and False on timeout
    (the caller proceeds either way - this only paces teardown, it is not an
    assertion).
    """
    if not kubectl_available():
        return True

    def _healthy() -> bool:
        result = _run(["get", "applications", "-n", "rig-system", "-l", f"project={project_name}", "-o", "json"])
        if result.returncode != 0:
            return False
        items = json.loads(result.stdout or '{"items": []}').get("items", [])
        if not items:
            return False
        return all((app.get("status", {}).get("health", {}).get("status") == "Healthy") for app in items)

    return wait_for(_healthy, timeout=timeout, interval=interval)


def force_cleanup_project(project_name: str) -> None:
    """Best-effort teardown net: remove any namespace / ArgoCD app the project
    delete left behind. Never raises - teardown must not fail a test.

    DIT RUIMT HET CLUSTER OP EN NIET HET PROJECTBESTAND. Staat het bestand nog in
    zad-projects, dan leest de app-of-apps het en maakt de ArgoCD-applicaties er binnen
    seconden opnieuw uit aan. Voor een halve aanmaak is dit dus geen opruiming; zie
    ``lifecycle.ruim_mislukte_aanmaak_op``.

    The project delete only drops the namespace once the ArgoCD app deletion is
    *confirmed*; on a busy sandbox that confirmation often times out, orphaning the
    (now empty) namespace and a dangling ``Unknown`` ArgoCD app. Left unchecked
    these accumulate across runs and starve the cluster, which in turn makes the
    provisioning-wait tests time out. This reclaims them directly.
    """
    if not kubectl_available():
        return
    try:
        _force_cleanup_project(project_name)
    except KubectlTimeout as too_slow:
        logger.warning("Force cleanup of '%s' hit a kubectl timeout; leftovers stay: %s", project_name, too_slow)


def _force_cleanup_project(project_name: str) -> None:
    argo_ns = "rig-system"
    # ArgoCD apps for this project: mark for deletion, then clear the finalizer so the
    # delete completes instead of hanging on ArgoCD pruning a namespace we remove below.
    for app in resource_names_by_label("applications", argo_ns, f"project={project_name}"):
        _run(["delete", "application", app, "-n", argo_ns, "--ignore-not-found", "--wait=false"])
        clear_finalizers("application", app, argo_ns)
    # The per-project ArgoCD AppProject.
    _run(["delete", "appproject", project_name, "-n", argo_ns, "--ignore-not-found", "--wait=false"])
    # The project namespaces (main + any infra). --wait=false so a slow drain does
    # not stall teardown; the namespace finalizer completes asynchronously.
    for namespace in _project_namespaces(project_name):
        _run(["delete", "namespace", namespace, "--ignore-not-found", "--wait=false"])


def clear_finalizers(kind: str, name: str, namespace: str, *, context: str | None = None) -> None:
    """Empty the finalizers of this resource so a pending delete completes.

    An empty list and not null: a null in a merge patch is ignored. Needed for an ArgoCD
    Application, whose ``resources-finalizer`` otherwise hangs on pruning resources that are
    already gone.
    """
    _run(
        ["patch", kind, name, "-n", namespace, "--type", "merge", "-p", '{"metadata":{"finalizers":[]}}'],
        context=context,
    )


def apply_manifest(manifest: str, *, timeout: float = 60.0) -> None:
    """``kubectl apply -f -`` with the manifest on stdin; a failed apply is an error."""
    result = _run(["apply", "-f", "-"], timeout=timeout, invoer=manifest)
    if result.returncode != 0:
        raise RuntimeError(f"kubectl apply mislukte (exit {result.returncode}): {result.stderr.strip()[:300]}")


def kubectl(*args: str, timeout: float = 60.0) -> str:
    """``kubectl <args>``: stdout on success, an error naming the first arguments on failure."""
    result = _run(list(args), timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(
            f"kubectl {' '.join(args[:3])} mislukte (exit {result.returncode}): {result.stderr.strip()[:300]}"
        )
    return result.stdout


def delete_resource(*args: str, timeout: float = 60.0, context: str | None = None) -> None:
    """``kubectl delete <args>``, tolerant: cleaning up must never fail a measurement."""
    _run(["delete", *args, "--ignore-not-found"], timeout=timeout, context=context)


def wait_for(predicate, *, timeout: float, interval: float = 5.0) -> bool:
    """Poll ``predicate()`` until true or timeout. Returns the final truthiness."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def pod_container_names(namespace: str) -> list[str]:
    """All container names across all pods in the namespace (incl. sidecars)."""
    names: list[str] = []
    for pod in get_json("pods", namespace).get("items", []):
        names.extend(container["name"] for container in pod.get("spec", {}).get("containers", []))
    return names


def cnpg_cluster_names(namespace: str) -> list[str]:
    """CNPG ``postgresql.cnpg.io/Cluster`` names in the namespace (dedicated
    namespace-postgres databases)."""
    return resource_names("clusters.postgresql.cnpg.io", namespace)


def deployment_pod_annotations(namespace: str) -> dict[str, str]:
    """Merged pod-template annotations across the namespace's deployments."""
    annotations: dict[str, str] = {}
    for deploy in get_json("deployments", namespace).get("items", []):
        annotations.update(deploy.get("spec", {}).get("template", {}).get("metadata", {}).get("annotations", {}) or {})
    return annotations


def running_pod_names(namespace: str, name_prefix: str) -> list[str]:
    """Running pod names in the namespace whose name starts with ``name_prefix``.

    Used to find a component's application pod (named after its deployment),
    excluding db/infra pods that live in other namespaces.
    """
    names: list[str] = []
    for pod in get_json("pods", namespace).get("items", []):
        if pod.get("status", {}).get("phase") != "Running":
            continue
        name = pod.get("metadata", {}).get("name", "")
        if name.startswith(name_prefix):
            names.append(name)
    return names


def _free_local_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.contextmanager
def port_forward(namespace: str, pod: str, remote_port: int, *, ready_timeout: float = 30.0) -> Generator[str]:
    """A ``kubectl port-forward`` that stays up for the length of the block.

    The subprocess lifecycle lives here and nowhere else: ``http_get_via_port_forward``
    below is this block plus a GET. A BROWSER needs the forward to outlive that first
    request - it loads the page, posts a form and reads the answer, all against the same
    address. Yields the base URL to point it at.

    Waits until the local port actually accepts a connection before yielding, so a failure
    inside the block is about the page and not about a forward that was not up yet.
    """
    local_port = _free_local_port()
    proc = subprocess.Popen(
        ["kubectl", "port-forward", "-n", namespace, f"pod/{pod}", f"{local_port}:{remote_port}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.time() + ready_timeout
        while time.time() < deadline:
            if proc.poll() is not None:
                stderr = proc.stderr.read() if proc.stderr else ""
                raise RuntimeError(f"port-forward exited early: {stderr.strip()}")
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", local_port), timeout=2.0):
                break
            time.sleep(0.5)
        else:
            raise RuntimeError(f"port-forward to {pod}:{remote_port} was not up within {ready_timeout:.0f}s")
        yield f"http://127.0.0.1:{local_port}"
    finally:
        proc.terminate()
        with contextlib.suppress(subprocess.SubprocessError):
            proc.wait(timeout=5)


def http_get_via_port_forward(
    namespace: str,
    pod: str,
    remote_port: int,
    path: str,
    *,
    timeout: float = 30.0,
    headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    """GET ``path`` from a pod's ``remote_port`` over a temporary ``kubectl
    port-forward``.

    This reaches the application container directly, bypassing any ingress and
    the authorization-wall sidecar (which would otherwise gate the request behind
    OIDC). The workload image is distroless, so ``kubectl exec`` + curl is not an
    option - port-forward is the deterministic path. Returns (status_code, body).

    ``timeout`` bounds each of the two waits: first the forward coming up, then the GET
    succeeding. The retry on the GET stays, because a forward that accepts a connection
    does not mean the app inside the pod is already serving.
    """
    with port_forward(namespace, pod, remote_port, ready_timeout=timeout) as base_url:
        url = f"{base_url}{path}"
        request = urllib.request.Request(url, headers=headers or {})  # noqa: S310 (fixed localhost)
        deadline = time.time() + timeout
        last_error: Exception | None = None
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(request, timeout=5.0) as resp:  # noqa: S310 (fixed localhost)
                    return resp.status, resp.read().decode()
            except urllib.error.HTTPError as exc:
                # A response with a non-2xx status (e.g. ?strict=1 -> 503) still
                # carries the JSON body we want to assert on.
                return exc.code, exc.read().decode()
            except (urllib.error.URLError, ConnectionError, OSError) as exc:
                last_error = exc
                time.sleep(1.0)
        raise RuntimeError(f"GET {url} did not succeed within {timeout:.0f}s: {last_error}")


#: OPI's own deployment on the sandbox. Both the metric reads and the log reads below need
#: it, so it is named here instead of in every test that measures OPI itself.
OPI_NAMESPACE = "rig-system"
OPI_DEPLOYMENT = "operations-manager"


def opi_pod() -> str:
    pods = running_pod_names(OPI_NAMESPACE, OPI_DEPLOYMENT)
    assert pods, f"no running pod with prefix '{OPI_DEPLOYMENT}' in {OPI_NAMESPACE}"
    return pods[0]


def opi_port() -> int:
    """The port OPI itself serves on, read from its deployment instead of pinned here."""
    deployment = get_json_strict("get", "deployment", OPI_DEPLOYMENT, "-n", OPI_NAMESPACE)
    for container in deployment["spec"]["template"]["spec"]["containers"]:
        if container["name"] in (OPI_DEPLOYMENT, "app"):
            return int(container["ports"][0]["containerPort"])
    raise AssertionError(f"no container port on deployment/{OPI_DEPLOYMENT}")


def opi_metric(name: str, labels: dict[str, str] | None = None) -> float | None:
    """One metric from OPI's own /metrics, or None when the series is absent.

    /metrics demands the scrape token Prometheus also sends, and it is in the cluster. The
    port-forward goes past the ingress and the authorization sidecar.
    """
    token = secret_values(OPI_NAMESPACE, "prometheus-metrics-auth")["token"]
    status, body = http_get_via_port_forward(
        OPI_NAMESPACE,
        opi_pod(),
        opi_port(),
        "/metrics",
        timeout=60.0,
        headers={"Authorization": f"Bearer {token}"},
    )
    assert status == 200, f"/metrics answered {status}"
    selector = ""
    if labels:
        selector = "{" + ",".join(f'{key}="{value}"' for key, value in sorted(labels.items())) + "}"
    found = re.search(rf"^{re.escape(name + selector)}\s+([0-9.e+-]+)$", body, re.MULTILINE)
    return float(found.group(1)) if found else None


def opi_log_since(moment: str) -> str:
    """Everything OPI logged since ``moment`` (an RFC3339 timestamp)."""
    result = _run(
        ["logs", f"deployment/{OPI_DEPLOYMENT}", "-n", OPI_NAMESPACE, f"--since-time={moment}", "--tail=-1"],
        timeout=120.0,
    )
    assert result.returncode == 0, f"reading the OPI log failed: {result.stderr}"
    return result.stdout


def now_rfc3339() -> str:
    """Now as kubectl's ``--since-time`` wants it."""
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


#: The annotation the ArgoCD CMP plugin stamps on every pod template: a hash over all
#: Secrets and ConfigMaps in the Application. It is what makes a pod restart when only the
#: CONTENT of a secret changes, and it is injected at render time -- so it appears on the
#: cluster and in no template under ``manifests/``. Pinned here as a literal because the
#: producer is a shell/yq filter in bootstrap/rig-system/kustomize/configmap-sops-plugin.yaml
#: that cannot be imported.
CONFIG_HASH_ANNOTATION = "checksum/config"


def probe_in_pod(namespace: str, pod: str, script: str, *, probe: str, target: str = "app") -> str | None:
    """Run a shell snippet against the target container's process and return its output.

    ``kubectl exec`` is not an option here: the application images are distroless, so they
    carry no shell and no coreutils, and every exec fails with "executable file not found".
    An ephemeral debug container that shares the target's process namespace does have a
    shell, and reaches the target through ``/proc/1`` -- its environment as the process
    actually received it, and its filesystem as the container actually sees it.

    That distinction is the whole point of these measurements: ``envFrom`` is injected once
    at container start and a ``subPath`` mount is a one-time copy, so a value read this way
    is proof of what the RUNNING container got, not of what the cluster currently holds.

    Returns None when the probe could not be run or produced nothing.
    """
    started = _run(
        [
            "debug",
            pod,
            "-n",
            namespace,
            "--image=busybox:1.36",
            f"--target={target}",
            "-q",
            "--attach=false",
            "-c",
            probe,
            "--",
            "sh",
            "-c",
            script,
        ],
        timeout=120.0,
    )
    if started.returncode != 0:
        return None
    if not wait_for(
        lambda: (
            _run(
                [
                    "get",
                    "pod",
                    pod,
                    "-n",
                    namespace,
                    "-o",
                    f'jsonpath={{.status.ephemeralContainerStatuses[?(@.name=="{probe}")].state.terminated.reason}}',
                ],
            ).stdout.strip()
            == "Completed"
        ),
        timeout=120,
        interval=3,
    ):
        return None
    logs = _run(["logs", pod, "-n", namespace, "-c", probe], timeout=60.0)
    return logs.stdout.strip() if logs.returncode == 0 else None


def read_file_in_pod(namespace: str, pod: str, path: str, *, probe: str) -> str | None:
    """Read one file out of the target container, through its own process view."""
    return probe_in_pod(namespace, pod, f"cat /proc/1/root{path} 2>/dev/null", probe=probe)


def env_in_pod(namespace: str, pod: str, name: str, *, probe: str) -> str | None:
    """Read one environment variable as the target process actually received it."""
    output = probe_in_pod(namespace, pod, f'tr "\\0" "\\n" < /proc/1/environ | grep "^{name}="', probe=probe)
    return output.split("=", 1)[1] if output and "=" in output else None
