"""The bootstrap step that applies OpenBao's platform settings on every sync (RC-567).

The self-initialization of OpenBao runs ONCE, so anything it sets never reaches a cluster
that was already initialized: that is what made the management policy of OPI a step by hand
at RC-561 and again at RC-563. The settings live in ``bootstrap-configmap.yaml`` now and a
Deployment applies them repeatedly, so these gates hold that split in place: the
self-initialization sets no more than the login that step comes in on, and that step's own
right is no wider than the paths it writes.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from tests.test_openbao_self_init_placeholders import opi_policy
from tests.test_vault_policies import _capabilities

_REPO_ROOT = Path(__file__).resolve().parents[3]
_BASE = _REPO_ROOT / "infrastructure/bootstrap/infrastructure/openbao/controller/base"

#: Every request the self-initialization may make: the JWT mount the bootstrap step logs in
#: on, and that step's own policy and role. Nothing else, because nothing else would ever
#: reach a cluster that is already initialized.
EXPECTED_SELF_INIT_REQUESTS = {"enable_jwt", "config_jwt", "policy_bootstrap", "role_bootstrap"}

#: The paths the bootstrap step writes, each measured on OpenBao 2.7.2, and why it needs it:
#: the config of the JWT mount (so a changed issuer reaches an existing cluster), the login
#: role of OPI, the management policy of OPI, and the parent namespace of the projects.
EXPECTED_BOOTSTRAP_PATHS = {
    "auth/jwt/config",
    "auth/jwt/role/zad-operations-manager",
    "sys/policies/acl/zad-operations-manager",
    "sys/namespaces/zad",
}


def _self_init_config() -> str:
    return yaml.safe_load((_BASE / "configmap.yaml").read_text())["data"]["config.hcl"]


def _bootstrap_settings() -> dict[str, str]:
    return yaml.safe_load((_BASE / "bootstrap-configmap.yaml").read_text())["data"]


def _bootstrap_policy() -> str:
    """The policy the self-initialization gives the bootstrap step."""
    block = _self_init_config().split("policy = <<-HCL", 1)[1]
    return block.split("HCL", 1)[0]


class TestTheSelfInitializationSetsOnlyTheBootstrapLogin:
    def test_it_makes_exactly_the_requests_that_cannot_wait_for_the_bootstrap_step(self) -> None:
        requests = set(re.findall(r'request "([a-z_]+)"', _self_init_config()))

        assert requests == EXPECTED_SELF_INIT_REQUESTS

    def test_it_no_longer_writes_the_things_the_bootstrap_step_applies(self) -> None:
        """A second copy here would drift, and the copy here is the one that never updates.
        The paths of OPI DO appear in the block, but only as what the bootstrap step may
        write, never as a request of its own."""
        requested = set(re.findall(r'path      = "([^"]+)"', _self_init_config()))

        assert requested == {
            "sys/auth/jwt",
            "auth/jwt/config",
            "sys/policies/acl/openbao-bootstrap",
            "auth/jwt/role/openbao-bootstrap",
        }

    def test_the_bootstrap_policy_carries_the_role_it_binds(self) -> None:
        assert 'token_policies          = ["openbao-bootstrap"]' in _self_init_config()

    def test_the_bootstrap_policy_is_out_of_reach_of_opi(self) -> None:
        """Without the ``zad-`` prefix: OPI may rewrite every ``zad-`` policy, so a bootstrap
        policy with that prefix would let OPI widen its own right."""
        assert _capabilities(opi_policy(), "sys/policies/acl/openbao-bootstrap") == []
        assert not _self_init_config().count("acl/zad-openbao-bootstrap")


class TestTheBootstrapStepMayWriteNoMoreThanItApplies:
    def test_the_policy_opens_exactly_the_measured_paths(self) -> None:
        paths = set(re.findall(r'path "([^"]+)"', _bootstrap_policy()))

        assert paths == EXPECTED_BOOTSTRAP_PATHS

    def test_it_never_gains_delete_on_the_parent_namespace(self) -> None:
        """Deleting it would take the vault of every project in one call."""
        assert "delete" not in _capabilities(_bootstrap_policy(), "sys/namespaces/zad")

    def test_the_script_writes_nothing_the_policy_does_not_open(self) -> None:
        """The two are what makes this step auditable: the paths in the script and the paths
        in its policy have to be the same set, or one of them is wrong."""
        written = _written_paths(_bootstrap_settings()["apply.sh"])

        assert written == EXPECTED_BOOTSTRAP_PATHS


def _written_paths(script: str) -> set[str]:
    """The paths the ``bao`` calls in the script write, with the env vars filled in."""
    substitutions = {
        "${JWT_MOUNT}": "jwt",
        "${NAMESPACE_PARENT}": "zad",
        "${OPI_POLICY}": "zad-operations-manager",
        "${OPI_ROLE}": "zad-operations-manager",
    }
    found: set[str] = set()
    for line in script.splitlines():
        stripped = line.strip()
        match = re.match(r'bao (?:write(?: -f)?|policy write) "?([^" ]+)"?', stripped)
        if not match:
            continue
        path = match.group(1)
        for name, value in substitutions.items():
            path = path.replace(name, value)
        if stripped.startswith("bao policy write"):
            path = f"sys/policies/acl/{path}"
        found.add(path)
    return found


class TestTheResetRefusesAnyOtherCluster:
    def test_the_guard_names_sandboxed_local_in_the_body_and_not_only_in_preconditions(self) -> None:
        """``task --force`` skips preconditions, and this task throws away every project's
        vault, so the check has to be in the commands too."""
        task = yaml.safe_load((_REPO_ROOT / "Taskfile.yaml").read_text())["tasks"]["sandbox:reset-vault"]

        assert any('[ "{{.CLUSTER_TYPE}}" = "sandboxed-local" ]' in str(c["sh"]) for c in task["preconditions"])
        assert any('{{.CLUSTER_TYPE}}" != "sandboxed-local"' in str(cmd) for cmd in task["cmds"])
