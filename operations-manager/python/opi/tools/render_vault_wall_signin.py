"""Render the sign-in card of the vault's authorization wall into the bootstrap.

The wall in front of the vault used to get this ConfigMap from OPI at startup, so the wall
could not start before OPI had run. It is a generated file in git now, out of the SAME
template as the authorization wall of a project, so there is still one source for the card
a member sees.

Usage, from ``operations-manager/python``::

    uv run python -m opi.tools.render_vault_wall_signin            # print the rendering
    uv run python -m opi.tools.render_vault_wall_signin --write    # write the file

``tests/test_vault_wall_signin_configmap.py`` fails when the file and this rendering differ.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from opi.generation.manifests import render_template
from opi.manager.vault_manager import WALL_DEPLOYMENT_NAME

#: The namespace in the bootstrap base. Every overlay sets its own cluster's namespace.
BASE_NAMESPACE = "rig-system"

#: Where the rendering lives, relative to the repository root.
GENERATED_PATH = Path("infrastructure/bootstrap/infrastructure/openbao/controller/base/wall-signin-configmap.yaml")

_HEADER = (
    "# Gegenereerd uit manifests/sidecar-authorization-wall.yaml.jinja. Niet met de hand\n"
    "# wijzigen: `task render-vault-wall-signin` werkt dit bestand bij, en een toets faalt\n"
    "# als het van het sjabloon afwijkt.\n"
)


def repository_root() -> Path:
    """The repository root, found from this file's own place in it."""
    return Path(__file__).resolve().parents[4]


def render() -> str:
    """The ConfigMap as it belongs in the bootstrap, header included."""
    manifest = render_template(
        "sidecar-authorization-wall.yaml.jinja",
        {
            "section": "configmap",
            "name": WALL_DEPLOYMENT_NAME,
            "namespace": BASE_NAMESPACE,
            "authorization_wall": {},
        },
    )
    return _HEADER + manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="write the file instead of printing it")
    arguments = parser.parse_args()
    rendered = render()
    if not arguments.write:
        print(rendered, end="")
        return
    target = repository_root() / GENERATED_PATH
    target.write_text(rendered)
    print(f"geschreven: {target}")


if __name__ == "__main__":
    main()
