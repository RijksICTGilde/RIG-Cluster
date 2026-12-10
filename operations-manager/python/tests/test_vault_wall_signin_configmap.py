"""The sign-in card of the vault's authorization wall, generated into the bootstrap (RC-567).

The wall used to get this ConfigMap from OPI at startup, so a wall pod could not start
before OPI had run: on the sandbox that left the new pod in ``ContainerCreating`` and the
old one serving the default page of oauth2-proxy. It is a file in git now, rendered from the
SAME template as the authorization wall of a project, so there is one source for the card a
member sees. This gate fails when the file and that template drift apart; the task
``render-vault-wall-signin`` writes it.
"""

from __future__ import annotations

import yaml
from opi.tools.render_vault_wall_signin import GENERATED_PATH, WALL_DEPLOYMENT_NAME, render, repository_root


class TestTheGeneratedFileMatchesTheTemplate:
    def test_the_file_is_byte_identical_to_a_fresh_rendering(self) -> None:
        generated = (repository_root() / GENERATED_PATH).read_text()

        assert generated == render(), "draai `task render-vault-wall-signin`"

    def test_the_name_is_the_one_the_wall_deployment_mounts(self) -> None:
        """The template builds the name from the Deployment's, and the manifest of the wall
        names the ConfigMap in its volume: three places that have to agree."""
        document = yaml.safe_load((repository_root() / GENERATED_PATH).read_text())
        wall = yaml.safe_load((repository_root() / GENERATED_PATH.parent / "wall-deployment.yaml").read_text())
        mounted = {
            volume["configMap"]["name"]
            for volume in wall["spec"]["template"]["spec"]["volumes"]
            if "configMap" in volume
        }

        assert document["metadata"]["name"] == f"{WALL_DEPLOYMENT_NAME}-oauth2-signin"
        assert document["metadata"]["name"] in mounted

    def test_it_carries_the_sign_in_card_and_the_error_page(self) -> None:
        document = yaml.safe_load((repository_root() / GENERATED_PATH).read_text())

        assert set(document["data"]) == {"sign_in.html", "error.html"}
