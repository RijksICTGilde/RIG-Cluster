import logging
import time
from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from prometheus_client.core import GaugeMetricFamily, Metric
from pydantic import BaseModel, Field, field_validator, model_validator

from opi.api.params import ProjectNamePath
from opi.api.validation import (
    CREATE_PROJECT_DOMAIN_VALIDATORS,
    UPDATE_IMAGE_VALIDATORS,
    validate_api_payload,
)
from opi.core.authz.actions import Action, action
from opi.core.config import settings
from opi.core.metrics import register_metric_source
from opi.http.auth.endpoint_util import (
    require_api_action,
    require_upsert_body_targets,
    validate_api_token,
)
from opi.http.auth.step_up_conditions import deployment_environment_change
from opi.http.component_values_edit import check_values_storable
from opi.http.rate_limiter import IPRateLimiter
from opi.http.task_helpers import (
    task_actor,
)
from opi.manager.clone import CLONE_SOURCE_INCOMPLETE
from opi.manager.project.deployment_upsert import invalid_deployment_name
from opi.manager.project_manager import ProjectManager
from opi.services.catalog.base import CHOICES_PROVIDER_KEY
from opi.services.catalog.image_registries.config_model import (
    REGISTRY_NAME_PATTERN,
    SECRET_NAME_PATTERN,
    UPSTREAM_PATTERN,
)
from opi.services.catalog.publish_on_web.domain_config import DomainFormatId
from opi.services.catalog.publish_on_web.subdomain import (
    BaseDomainValidationError,
    SubdomainNotAvailableError,
    SubdomainValidationError,
)
from opi.services.clone_validation import validate_clone_readiness
from opi.services.component_values import ComponentValuesError, validate_values
from opi.services.persistence.subdomain_registry import create_subdomain_connector
from opi.services.project_environment import Omgeving
from opi.services.project_store import get_project_store
from opi.services.project_utils import generate_self_service_project_yaml
from opi.services.project_validation import validate_component_references
from opi.services.services_enums import ServiceType
from opi.utils.age import encrypt_age_content
from opi.utils.egress_guard import has_direct_clone_source
from opi.utils.patterns import PROJECT_NAME_MAX_LENGTH
from opi.utils.project_names import INVALID_PROJECT_NAME, invalid_new_project_name, validate_project_name
from opi.utils.yaml_util import load_yaml_from_string

logger = logging.getLogger(__name__)

#: The clone is still running when a synchronous call gives up waiting for it. Nothing was
#: lost; the task keeps going and ``GET /api/tasks/{id}`` shows how it ended.
CLONE_STILL_RUNNING = (
    "Het klonen loopt nog en duurt langer dan deze aanvraag kan wachten. "
    "Het gaat door op de achtergrond; vraag de taakstatus op voor het resultaat."
)


subdomain_check_rate_limiter = IPRateLimiter(requests_per_minute=30, burst=10)


def rate_limiter_metrics() -> list[Metric]:
    """The clients the subdomain-check limiter tracks, for the Prometheus scrape."""
    clients = GaugeMetricFamily(
        "opi_rate_limiter_tracked_clients",
        "Number of clients tracked by the rate limiter",
    )
    clients.add_metric([], len(subdomain_check_rate_limiter._tokens))
    return [clients]


register_metric_source(rate_limiter_metrics)


class ProjectRepository(BaseModel):
    url: str
    username: str
    password: str
    branch: str = "main"
    path: str = "."


class ProjectComponent(BaseModel):
    name: str
    inbound: str
    outbound: str


class ProjectDeployment(BaseModel):
    name: str
    cluster: str
    image: str


class ComponentReference(BaseModel):
    reference: str = Field(..., max_length=63, description="Component reference name", examples=["frontend"])
    image: str = Field(..., max_length=512, description="Image URL for this component", examples=["nginx:1.21"])
    env_vars: dict[str, str] | None = Field(
        None,
        description=(
            "Environment variables to set on this component inside this deployment, keyed by name. "
            "The names given are set or replaced and the rest are left as they are, so a pipeline "
            "that sends one variable does not drop the others. The values are stored AGE-encrypted "
            "and cannot be read back; removing a name goes through DELETE on "
            "/api/v2/projects/{project_name}/services/user-env-vars/values/deployment/{deployment_name}/component/{component_name}. "
            "An empty map sets nothing. Writing these asks for `service.write-values` on top of the "
            "right to write the deployment, and on a production deployment for a fresh second factor."
        ),
        examples=[{"DATABASE_TIMEOUT": "30", "FEATURE_X": "on"}],
    )

    @field_validator("env_vars")
    @classmethod
    def _valid_env_vars(cls, values: dict[str, str] | None) -> dict[str, str] | None:
        if values:
            try:
                validate_values(values)
            except ComponentValuesError as error:
                raise ValueError(str(error)) from error
        return values


# The two domain fields recur in three request models, and the choices behind them live on
# the publish-on-web config model, so these descriptions say once where that list is. The
# value set itself is NOT restated here: base-domain is open by design (a domain of your own
# is a legitimate value), and domain-format keeps its enum from ``DomainFormatId``, which is
# where the closed set belongs.
BASE_DOMAIN_DESCRIPTION = (
    "Base domain for URL generation (e.g. 'rijksapp.nl'). Not a closed set: read the domains this "
    "cluster offers from GET /api/v2/projects/{project_name}/clusters ('base-domains'), or write a "
    "domain of your own here -- there is no separate field or marker for that. Only the cluster's "
    "own domain ('default-domain' in that same response) and an empty value take effect immediately; "
    "every other value needs an approval, and until it is granted the deployment runs on the cluster "
    "address."
)
DOMAIN_FORMAT_DESCRIPTION = (
    "URL format template ID that controls how hostnames are generated. Formats containing 'subdomain' "
    "require the subdomain field to be set, and the dotted variants only work on a base domain that "
    "supports separate subdomains. The same choices, per base domain, are on the publish-on-web "
    "deployment config (PUT /api/v2/projects/{project_name}/services/publish-on-web/config/deployment)."
)


class UpsertDeploymentRequest(BaseModel):
    deploymentName: str = Field(..., max_length=63, description="Name of the deployment", examples=["production"])
    components: list[ComponentReference] = Field(
        default_factory=list,
        description=(
            "Components this deployment runs. May be empty: a deployment without components is a "
            "deployment that runs nothing yet, which is what you want while building the parts up "
            "separately. Attach them afterwards with POST "
            "/api/projects/{project_name}/deployments/{deployment_name}/components."
        ),
    )
    environment: Omgeving | None = Field(
        None,
        description=(
            "OTAP-markering van deze deployment: ontwikkeling, test, acceptatie of productie. "
            "Laat het veld weg om de markering te laten staan zoals ze is; een deployment zonder "
            "markering is 'ontwikkeling'."
        ),
        examples=["productie"],
    )
    cloneFrom: str | None = Field(
        None,
        description="Deployment name to clone data from (only on create, or if forceClone is true)",
        examples=["main"],
    )
    forceClone: bool = Field(
        False, description="Force clone even if target resources exist (runtime parameter)", examples=[False]
    )
    domain_format: DomainFormatId | None = Field(
        None,
        description=DOMAIN_FORMAT_DESCRIPTION,
        examples=["component-deployment-subdomain"],
        # The same source of choices as on the publish-on-web config: the same field, so a
        # client reads the same thing about it.
        json_schema_extra={CHOICES_PROVIDER_KEY: "DomainFormatOptionsProvider"},
    )
    subdomain: str | None = Field(
        None,
        description=(
            "Subdomain for URL generation. Required when domain_format contains 'subdomain'. "
            "Must be a valid DNS label: lowercase letters, digits, and hyphens, starting with a letter."
        ),
        examples=["myapp"],
        max_length=63,
    )
    base_domain: str | None = Field(
        None,
        description=BASE_DOMAIN_DESCRIPTION,
        examples=["rijksapp.nl"],
        max_length=255,
        json_schema_extra={CHOICES_PROVIDER_KEY: "ClusterBaseDomainOptionsProvider"},
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "deploymentName": "production",
                "components": [
                    {"reference": "frontend", "image": "ghcr.io/minbzk/amt:pr-597"},
                    {
                        "reference": "backend",
                        "image": "ghcr.io/minbzk/amt-api:v1.2.0",
                        "env_vars": {"DATABASE_TIMEOUT": "30"},
                    },
                ],
                "cloneFrom": "staging",
                "forceClone": False,
                "domain_format": "component-deployment-subdomain",
                "subdomain": "myapp",
                "base_domain": "rijksapp.nl",
            }
        }
    }


async def validate_upsert_deployment_request(
    request: Request,
    project_name: str,
    deployment_data: UpsertDeploymentRequest,
) -> None:
    """The checks both upsert entrances run before the work is handed over.

    Raises HTTPException 400 on a malformed name, a malformed payload or a component
    reference the project does not hold, and lets the authz guards raise their own refusal.
    """
    if not validate_project_name(project_name):
        raise HTTPException(status_code=400, detail=INVALID_PROJECT_NAME)

    refusal = invalid_deployment_name(deployment_data.deploymentName)
    if refusal is not None:
        raise HTTPException(status_code=400, detail=refusal)

    # The deployment name itself is judged by the entrance: the same profile travels as its
    # field map (``UPSERT_DEPLOYMENT_VALIDATORS``). What stays here is the image of every
    # component, which is a list and so has no field of its own in that map.
    for comp in deployment_data.components:
        await validate_api_payload(
            {"newImageUrl": comp.image},
            UPDATE_IMAGE_VALIDATORS,
        )

    # The values travel to storage as KEY=value lines, so a value that would not come back
    # byte for byte is refused here, before anything is written. The message names the key
    # only, never the value.
    for comp in deployment_data.components:
        if comp.env_vars:
            try:
                check_values_storable(ServiceType.USER_ENV_VARS.value, comp.env_vars)
            except ComponentValuesError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error

    # A reference to a component the catalogue does not hold is the caller's mistake and not
    # a failure, so it answers 400 here instead of a task that fails afterwards. The same
    # function the use case runs again when the task starts, so no second wording can appear.
    # When the store does not hold the project the use case does the check, and nothing is
    # invented here.
    project = get_project_store().get(project_name)
    if project is not None and project.data is not None:
        reference_result = validate_component_references(project.data, deployment_data.components, "deployment")
        if not reference_result["success"]:
            raise HTTPException(status_code=400, detail=reference_result["error"])

    # Setting the marking is a right of its own: ops with a step-up. It stands in the BODY and
    # not in the path, so the route gate cannot weigh it.
    if deployment_environment_change(request, project_name=project_name, deployment_data=deployment_data):
        require_api_action(request, project_name, Action.ENVIRONMENT_SET)

    require_upsert_body_targets(request, project_name, deployment_data)


class StorageAction(BaseModel):
    action: str = Field(..., description="Action to perform on the storage (recreate, keep)", examples=["recreate"])


class ServiceReference(BaseModel):
    reference: dict[str, StorageAction] = Field(
        ..., description="Storage references with actions. Key is storage name (e.g., 'data', 'temp')"
    )


class UpdateImageRequest(BaseModel):
    componentName: str = Field(..., description="Name of the component to update", examples=["frontend"])
    newImageUrl: str = Field(..., description="New image URL", examples=["nginx:1.21"])
    registry: str | None = Field(
        None,
        max_length=63,
        examples=["github-registry"],
        description="Registry name to use for pulling this image (must be defined in project registries). "
        "When set, links the deployment component to the registry for imagePullSecret creation.",
    )
    services: dict[str, ServiceReference] | None = Field(
        None,
        description="Service-specific actions for storage recreation. Key is service type (e.g., 'persistent-storage')",
        examples=[{"persistent-storage": {"reference": {"data": {"action": "recreate"}}}}],
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {"componentName": "frontend", "newImageUrl": "nginx:1.21"},
                {
                    "componentName": "frontend",
                    "newImageUrl": "registry.example.com/myorg/frontend:v1.0",
                    "registry": "my-registry",
                },
                {
                    "componentName": "frontend",
                    "newImageUrl": "nginx:1.22",
                    "services": {"persistent-storage": {"reference": {"data": {"action": "recreate"}}}},
                },
            ]
        }
    }


#: A hostname or IP address, without protocol, port or path.
CLONE_HOST_PATTERN = r"^[A-Za-z0-9]([A-Za-z0-9.:-]*[A-Za-z0-9])?$"


async def _encrypt_for_task(secret: str) -> str:
    """A secret from the request stands encrypted in ``async_tasks.payload``."""
    return await encrypt_age_content(secret, settings.SOPS_AGE_PUBLIC_KEY)


class ChiselTunnelConfig(BaseModel):
    """Chisel tunnel configuration, for cloning from a source that is not directly reachable."""

    serverUrl: str = Field(
        ...,
        max_length=512,
        pattern=r"^https://",
        description="Chisel server URL in source cluster",
        examples=["https://chisel.source-cluster.example.com"],
    )
    username: str = Field(..., description="Chisel authentication username", examples=["admin"])
    password: str = Field(..., description="Chisel authentication password", examples=["secret"])
    remoteHost: str = Field(
        ..., description="Remote service hostname in source cluster", examples=["postgres.namespace.svc.cluster.local"]
    )
    remotePort: int = Field(..., ge=1, le=65535, description="Remote service port in source cluster", examples=[5432])

    async def to_task_payload(self) -> dict[str, Any]:
        """The tunnel in the shape the task handlers read, with the password encrypted."""
        return {
            "server_url": self.serverUrl,
            "username": self.username,
            "password": await _encrypt_for_task(self.password),
            "remote_host": self.remoteHost,
            "remote_port": self.remotePort,
        }


class CloneDatabaseFromExternalRequest(BaseModel):
    sourceHost: str | None = Field(
        None,
        max_length=253,
        pattern=CLONE_HOST_PATTERN,
        description="External source database host (not needed if using tunnel)",
        examples=["db.voorbeeld.nl"],
    )
    sourcePort: int | None = Field(
        None,
        ge=1,
        le=65535,
        description="External source database port (not needed if using tunnel)",
        examples=[15432],
    )
    sourceUsername: str = Field(..., description="Username for external source connection", examples=["postgres"])
    sourcePassword: str = Field(..., description="Password for external source connection", examples=["password"])
    sourceDatabase: str = Field(..., description="Source database name", examples=["amt_staging"])
    sourceSchema: str = Field(..., description="Source schema name", examples=["amt_staging"])
    forceClone: bool = Field(
        False, description="If true, drop existing target database before cloning", examples=[True]
    )
    tunnel: ChiselTunnelConfig | None = Field(
        None, description="Optional Chisel tunnel configuration for accessing remote source"
    )

    async def to_task_payload(self) -> dict[str, Any]:
        """The payload in the shape ``handle_clone_database`` reads, with the secrets encrypted."""
        payload: dict[str, Any] = {
            "source_host": self.sourceHost,
            "source_port": self.sourcePort,
            "source_username": self.sourceUsername,
            "source_password": await _encrypt_for_task(self.sourcePassword),
            "source_database": self.sourceDatabase,
            "source_schema": self.sourceSchema,
            "force_clone": self.forceClone,
        }
        if self.tunnel:
            payload["tunnel"] = await self.tunnel.to_task_payload()
        return payload

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "sourceHost": "db.voorbeeld.nl",
                    "sourcePort": 15432,
                    "sourceUsername": "postgres",
                    "sourcePassword": "password",
                    "sourceDatabase": "amt_staging",
                    "sourceSchema": "amt_staging",
                    "forceClone": True,
                },
                {
                    "sourceUsername": "postgres",
                    "sourcePassword": "password",
                    "sourceDatabase": "amt_staging",
                    "sourceSchema": "amt_staging",
                    "forceClone": True,
                    "tunnel": {
                        "serverUrl": "https://chisel.source-cluster.example.com",
                        "username": "admin",
                        "password": "secret",
                        "remoteHost": "postgres.namespace.svc.cluster.local",
                        "remotePort": 5432,
                    },
                },
            ]
        }
    }


class CloneBucketFromExternalRequest(BaseModel):
    sourceHost: str | None = Field(
        None,
        max_length=253,
        pattern=CLONE_HOST_PATTERN,
        description="External source MinIO host (not needed if using tunnel)",
        examples=["minio.voorbeeld.nl"],
    )
    sourcePort: int | None = Field(
        None,
        ge=1,
        le=65535,
        description="External source MinIO port (not needed if using tunnel)",
        examples=[19000],
    )
    sourceAccessKey: str = Field(..., description="Access key for external source connection", examples=["minioadmin"])
    sourceSecretKey: str = Field(..., description="Secret key for external source connection", examples=["minioadmin"])
    sourceBucket: str = Field(..., description="Source bucket name", examples=["amt-staging"])
    sourceSecure: bool = Field(False, description="Whether source uses HTTPS", examples=[False])
    forceClone: bool = Field(False, description="If true, overwrite existing target bucket", examples=[True])
    tunnel: ChiselTunnelConfig | None = Field(
        None, description="Optional Chisel tunnel configuration for accessing remote source"
    )

    async def to_task_payload(self) -> dict[str, Any]:
        """The payload in the shape ``handle_clone_bucket`` reads, with the secrets encrypted."""
        payload: dict[str, Any] = {
            "source_host": self.sourceHost,
            "source_port": self.sourcePort,
            "source_access_key": self.sourceAccessKey,
            "source_secret_key": await _encrypt_for_task(self.sourceSecretKey),
            "source_bucket": self.sourceBucket,
            "source_secure": self.sourceSecure,
            "force_clone": self.forceClone,
        }
        if self.tunnel:
            payload["tunnel"] = await self.tunnel.to_task_payload()
        return payload

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "sourceHost": "minio.voorbeeld.nl",
                    "sourcePort": 19000,
                    "sourceAccessKey": "minioadmin",
                    "sourceSecretKey": "minioadmin",
                    "sourceBucket": "amt-staging",
                    "sourceSecure": False,
                    "forceClone": True,
                },
                {
                    "sourceAccessKey": "minioadmin",
                    "sourceSecretKey": "minioadmin",
                    "sourceBucket": "amt-staging",
                    "sourceSecure": False,
                    "forceClone": True,
                    "tunnel": {
                        "serverUrl": "https://chisel.source-cluster.example.com",
                        "username": "admin",
                        "password": "secret",
                        "remoteHost": "minio.namespace.svc.cluster.local",
                        "remotePort": 9000,
                    },
                },
            ]
        }
    }


class SelfServiceComponent(BaseModel):
    type: str = Field(..., max_length=32)  # "deployment", "cronjob", "daemonset"
    port: int | None = Field(None, ge=1, le=65535)
    image: str = Field(..., max_length=512)
    path: str = Field("/", max_length=256)  # Publication path for ingress routing (e.g., "/", "/api", "/aanleverapi")
    cpu_limit: str | None = Field(None, max_length=16)  # e.g., "100m", "1000m"
    memory_limit: str | None = Field(None, max_length=16)  # e.g., "128Mi", "1Gi"
    env_vars: str | None = Field(
        None,
        max_length=65536,
        description="User env vars in KEY=value format, newline-separated (will be encrypted). "
        "Example: 'DB_HOST=localhost\\nAPI_KEY=secret123'",
    )
    aliases: str | None = Field(
        None,
        max_length=4096,
        examples=["DATABASE_URL: $POSTGRES_HOST:$POSTGRES_PORT/$POSTGRES_DATABASE"],
        description="YAML string of alias definitions, newline-separated. "
        "Example: 'DATABASE_URL: $HOST:$PORT/$DB_NAME\\nS3: $OBJECT_STORE_URL'",
    )
    services: list[str] | None = None  # ["keycloak", "postgres", "minio"]
    root: bool = False  # Whether this component receives the root path in nice-url mode


#: The description for ``url`` on both registry endpoints below; the rule itself comes
#: from the image-registries config model, so a caller is judged like every other writer.
_REGISTRY_URL_DESCRIPTION = "Registry host without protocol, optionally with a path (lowercase, no tag or digest)"


class AddRegistryBySecretRequest(BaseModel):
    """Request to add a registry that references a pre-existing Kubernetes secret."""

    name: str = Field(..., max_length=63, pattern=REGISTRY_NAME_PATTERN, description="Unique registry identifier")
    url: str = Field(..., max_length=512, pattern=UPSTREAM_PATTERN, description=_REGISTRY_URL_DESCRIPTION)
    secret_name: str = Field(
        ...,
        max_length=253,
        pattern=SECRET_NAME_PATTERN,
        alias="secretName",
        description="Name of existing K8s dockerconfigjson secret",
    )


class AddRegistryByCredentialsRequest(BaseModel):
    """Request to add a registry with username/password credentials."""

    name: str = Field(..., max_length=63, pattern=REGISTRY_NAME_PATTERN, description="Unique registry identifier")
    url: str = Field(..., max_length=512, pattern=UPSTREAM_PATTERN, description=_REGISTRY_URL_DESCRIPTION)
    username: str | None = Field(
        None,
        max_length=256,
        description=(
            "Registry username or token name. Optional: what it means differs per registry "
            "(ghcr.io ignores it, Docker Hub wants the account name, Quay the robot name). Leave "
            "it out and it stays out of the project file; the pull secret gets a placeholder."
        ),
    )
    password: str = Field(..., max_length=4096, description="Registry password or token (will be AGE-encrypted)")


class AddComponentRequest(BaseModel):
    """Request to add a new component definition to an existing project."""

    name: str = Field(..., max_length=63, description="Component name (must be K8s-compliant)", examples=["frontend"])
    description: str | None = Field(
        None,
        max_length=500,
        examples=["API voor de zoekfunctie, leest uit de gedeelde database"],
        description="Free text saying what this component is and does. Optional.",
    )
    type: str = Field(
        "single",
        max_length=32,
        description="Component type (e.g. 'single', 'frontend', 'backend')",
        examples=["single"],
    )
    image: str | None = Field(
        None,
        max_length=512,
        examples=["ghcr.io/rijksictgilde/mijn-app:1.4.0"],
        description=(
            "Container image URL. Only needed when the component is attached to a deployment, "
            "because that is where the image is stored: the component definition itself never "
            "carries one. Required as soon as 'deployment_names' is non-empty."
        ),
    )
    port: int | None = Field(
        None,
        ge=1,
        le=65535,
        examples=[8080],
        description="Single inbound port (convenience alias; omit for background workers). Use 'ports' for multiple; 'ports' takes precedence.",
    )
    ports: list[Annotated[int, Field(ge=1, le=65535)]] | None = Field(
        None,
        examples=[[8443, 9443]],
        description="Inbound ports as an array, e.g. [8443, 9443]. Use either 'port' or 'ports', not both. The first port is used for the ingress.",
    )
    path: str = Field(
        "/",
        max_length=256,
        examples=["/", "/api"],
        description=(
            "Ingress path (only relevant with publish-on-web service). The component gets its own "
            "hostname, and this is the path prefix it answers on there. A non-root path is passed "
            "to the application unchanged: with path '/api' the request https://<host>/api/status "
            "reaches the container as /api/status, and anything outside the prefix (https://<host>/status) "
            "has no rule and answers 404. Use '/' unless the application itself serves the prefix, "
            "or set 'rewrite' to strip the prefix before the request reaches the container."
        ),
    )
    rewrite: str | None = Field(
        None,
        max_length=256,
        examples=["/"],
        description=(
            "Path the ingress rewrites 'path' to before the request reaches the container. With "
            "path '/api' and rewrite '/' the request https://<host>/api/status arrives as /status, "
            "which is what an application that listens on the root needs. Leave it out to pass the "
            "path on unchanged; there is no default, so existing components keep their behaviour."
        ),
    )
    services: list[str] | None = Field(
        None,
        examples=[["postgresql-database", "persistent-storage"]],
        description="Component services list (e.g. ['postgresql-database']), bare names only. NOT inherited from "
        "project. Per-service config is set separately via "
        "PUT /api/v2/projects/{project}/services/{service}/config/component/{component}.",
    )
    cpu_limit: str | None = Field(None, max_length=16, description="CPU limit, e.g. '500m'", examples=["500m"])
    memory_limit: str | None = Field(None, max_length=16, description="Memory limit, e.g. '512Mi'", examples=["512Mi"])
    env_vars: str | None = Field(
        None,
        max_length=65536,
        examples=["DB_HOST=localhost\\nAPI_KEY=secret123"],
        description="User env vars in KEY=value format, newline-separated (will be encrypted). Example: 'DB_HOST=localhost\\nAPI_KEY=secret123'",
    )
    aliases: str | None = Field(
        None,
        max_length=4096,
        examples=["DATABASE_URL: $POSTGRES_HOST:$POSTGRES_PORT/$POSTGRES_DATABASE"],
        description="YAML string of alias definitions, newline-separated. Example: 'DATABASE_URL: $HOST:$PORT/$DB_NAME\\nS3: $OBJECT_STORE_URL'",
    )
    root: bool = Field(
        False,
        description="Mark as root component for nice-url mode (receives bare subdomain traffic)",
        examples=[False],
    )
    deployment_names: list[str] = Field(
        default_factory=list,
        examples=[["main"]],
        description=(
            "Deployments to add this component to (must already exist). Leave it out to define the "
            "component without attaching it anywhere; couple it later with POST "
            "/api/projects/{project_name}/deployments/{deployment_name}/components. A component that "
            "no deployment references is a definition that nothing runs yet, which is a valid state."
        ),
    )

    @model_validator(mode="after")
    def _ports_mutually_exclusive(self) -> AddComponentRequest:
        if self.port is not None and self.ports is not None:
            raise ValueError("Provide either 'port' or 'ports', not both")
        return self

    @model_validator(mode="after")
    def _image_needed_to_attach(self) -> AddComponentRequest:
        """An image is required exactly when the component is being attached.

        Checked here rather than made unconditionally required, because the image is
        written onto the deployment reference and nowhere else. Demanding one while
        attaching to nothing would accept a value that is then silently discarded.
        """
        if self.deployment_names and not self.image:
            raise ValueError("'image' is required when 'deployment_names' is set: the image is stored per deployment")
        return self


class AddComponentToDeploymentRequest(BaseModel):
    """Request to add an existing component to a deployment that doesn't yet include it."""

    component_name: str = Field(
        ..., max_length=63, description="Name of an existing component in the project", examples=["frontend"]
    )
    image: str = Field(
        ...,
        max_length=512,
        description="Container image URL for this deployment",
        examples=["ghcr.io/rijksictgilde/mijn-app:1.4.0"],
    )


class AddServiceRequest(BaseModel):
    """Request to add a service to an existing project."""

    service: str = Field(
        ..., max_length=63, description="Service name (e.g. 'postgresql-database')", examples=["postgresql-database"]
    )
    components: list[str] | None = Field(
        None,
        examples=[["frontend"]],
        description="Optional list of component names whose services list should also be updated. "
        "If omitted/empty, the service is only added at the project level.",
    )


class SelfServiceProjectRequest(BaseModel):
    project_name: str = Field(..., max_length=PROJECT_NAME_MAX_LENGTH)  # Generated technical name
    display_name: str = Field(..., max_length=128)  # User-friendly name from form (maps to name="display-name")
    project_description: str | None = Field(None, max_length=1024)  # Maps to name="project-description"
    cluster: str = Field(..., max_length=63)  # Maps to name="cluster"
    deployment_name: str = Field("main", max_length=63)  # Name for the deployment (defaults to "main")

    domain_format: DomainFormatId | None = Field(
        None,
        description=DOMAIN_FORMAT_DESCRIPTION,
        examples=["component-deployment-project"],
    )
    subdomain: str | None = Field(
        None,
        max_length=63,
        description=(
            "Subdomain for URL generation. Required when domain_format contains 'subdomain' "
            "(e.g., 'component-deployment-subdomain'). Must be a valid DNS label: lowercase letters, "
            "digits, and hyphens, starting with a letter."
        ),
        examples=["myapp"],
    )

    base_domain: str | None = Field(
        None,
        max_length=255,
        description=BASE_DOMAIN_DESCRIPTION,
        examples=["rijks.app"],
    )
    issuer: str | None = Field(
        None,
        max_length=64,
        description="TLS certificate issuer: 'letsencrypt', 'letsencrypt-staging', or a custom issuer name",
        examples=["letsencrypt"],
    )
    contact_email: str | None = Field(
        None,
        max_length=254,
        description="Contact email for Let's Encrypt certificate notifications (overrides cluster default)",
        examples=["team@example.com"],
    )

    user_email: list[str] | None = None  # Maps to name="user-email[]"
    user_roles: list[str] | None = None  # Maps to name="user-role[]"

    services: list[str] | None = None  # Maps to name="services[]"

    components: list[SelfServiceComponent] | None = None


api_router: APIRouter = APIRouter(
    prefix="/api",
    tags=["v1 (deprecated)"],
    responses={404: {"description": "Not found"}},
    default_response_class=JSONResponse,
)


def upsert_task_payload(
    request: Request, project_name: str, deployment_data: UpsertDeploymentRequest, *, rollout: bool = True
) -> dict[str, Any]:
    """The task payload both upsert entrances build, so neither can leave a field out."""
    return {
        "project_name": project_name,
        "deployment_name": deployment_data.deploymentName,
        "components": [c.model_dump() for c in deployment_data.components],
        "cloneFrom": deployment_data.cloneFrom,
        "forceClone": deployment_data.forceClone,
        "domain_format": deployment_data.domain_format,
        "subdomain": deployment_data.subdomain,
        "base_domain": deployment_data.base_domain,
        "environment": deployment_data.environment,
        "actor": task_actor(request),
        "rollout": rollout,
    }


class UpdateComponentRequest(BaseModel):
    """Partial update of an existing component. Only provided fields are changed."""

    description: str | None = Field(
        None,
        max_length=500,
        examples=["API voor de zoekfunctie, leest uit de gedeelde database"],
        description="Free text saying what this component is and does.",
    )
    image: str | None = Field(
        None, max_length=512, description="Container image URL", examples=["ghcr.io/rijksictgilde/mijn-app:1.4.0"]
    )
    port: int | None = Field(
        None,
        ge=1,
        le=65535,
        examples=[8080],
        description="Single inbound port (alias; use 'ports' for multiple, which takes precedence).",
    )
    ports: list[Annotated[int, Field(ge=1, le=65535)]] | None = Field(
        None,
        examples=[[8443, 9443]],
        description="Inbound ports as an array; replaces the component's inbound ports (use [] to clear). Use either 'port' or 'ports', not both.",
    )
    path: str | None = Field(
        None, max_length=256, description="Ingress path (only relevant with publish-on-web).", examples=["/", "/api"]
    )
    rewrite: str | None = Field(
        None,
        max_length=256,
        examples=["/"],
        description=(
            "Path the ingress rewrites 'path' to before the request reaches the container "
            "(e.g. '/' to strip an '/api' prefix). Leaving it out keeps the component's current "
            "rewrite; the path's 'match' and 'rewrite' can be updated independently."
        ),
    )
    services: list[str] | None = Field(
        None,
        examples=[["postgresql-database", "persistent-storage"]],
        description=(
            "Component services list (replaces the named set), bare names only. Services already on the "
            "component keep their configuration; a name left out is removed with its config. To add or "
            "remove a single service without naming the rest, use 'add_services' / 'remove_services' "
            "instead. Per-service config is set separately via "
            "PUT /api/v2/projects/{project}/services/{service}/config/component/{component}."
        ),
    )
    add_services: list[str] | None = Field(
        None,
        examples=[["persistent-storage"]],
        description=(
            "Services to add to this component, bare names only. Appended to the existing list; the rest of "
            "the list is left untouched, and a service that is already present is skipped. Mutually "
            "exclusive with 'services'."
        ),
    )
    remove_services: list[str] | None = Field(
        None,
        examples=[["temp-storage"]],
        description=(
            "Services to remove from this component, bare names only. Only the named entries leave this "
            "component's list (with their config); the project-level selection and every other entry stay. "
            "Mutually exclusive with 'services'."
        ),
    )
    cpu_limit: str | None = Field(None, max_length=16, description="CPU limit, e.g. '500m'.", examples=["500m"])
    memory_limit: str | None = Field(None, max_length=16, description="Memory limit, e.g. '512Mi'.", examples=["512Mi"])

    @model_validator(mode="after")
    def _ports_mutually_exclusive(self) -> UpdateComponentRequest:
        if self.port is not None and self.ports is not None:
            raise ValueError("Provide either 'port' or 'ports', not both")
        return self

    @model_validator(mode="after")
    def _service_fields_mutually_exclusive(self) -> UpdateComponentRequest:
        if self.services is not None and (self.add_services is not None or self.remove_services is not None):
            raise ValueError("Provide either 'services' or 'add_services'/'remove_services', not both")
        if self.add_services is not None and self.remove_services is not None:
            overlap = sorted(set(self.add_services) & set(self.remove_services))
            if overlap:
                raise ValueError(f"Services in both 'add_services' and 'remove_services': {overlap}")
        return self


def validate_clone_source_reachable(
    clone_data: CloneDatabaseFromExternalRequest | CloneBucketFromExternalRequest,
) -> None:
    """Refuse a direct clone source that names no host or no port, before anything runs.

    Raises:
        HTTPException: 400, naming the two fields that belong together.
    """
    if clone_data.tunnel is None and not has_direct_clone_source(clone_data.sourceHost, clone_data.sourcePort):
        raise HTTPException(status_code=400, detail=CLONE_SOURCE_INCOMPLETE)


@api_router.post("/projects/{project_name}/deployments/{deployment_name}/:validate-clone")
@action(Action.CLONE_VALIDATE)
@validate_api_token
async def validate_clone_configuration(
    request: Request, project_name: ProjectNamePath, deployment_name: str
) -> JSONResponse:
    """Validate clone configuration without executing the clone.

    Performs pre-flight checks:
    - Clone configuration validity
    - Remote source existence (if remote-source type)
    - Source/target connectivity (if applicable)
    - Credentials verification
    - Resource existence checks

    Example:
    ```bash
    curl -X POST "http://localhost:9595/api/projects/amt/deployments/production/:validate-clone" \
      -H "Content-Type: application/json" \
      -H "X-API-Key: your-api-key"
    ```
    """
    project_manager = None
    try:
        logger.info(f"Clone validation request for: {project_name}/{deployment_name}")

        project_manager = ProjectManager(project_file_relative_path=f"projects/{project_name}.yaml")

        project_data = await project_manager.get_contents()

        validation_result = validate_clone_readiness(project_data=project_data, deployment_name=deployment_name)

        if validation_result.get("validation", {}).get("passed"):
            status_code = 200
            message = f"Clone configuration for {deployment_name} is valid and ready"
        else:
            status_code = 422  # Unprocessable Entity
            message = f"Clone validation failed for {deployment_name}"

        content = {
            "status": "valid" if validation_result.get("validation", {}).get("passed") else "invalid",
            "message": message,
            "project": project_name,
            "deployment": deployment_name,
            "validation": validation_result.get("validation", {}),
        }

        logger.info(
            f"Clone validation completed for {project_name}/{deployment_name}: "
            f"passed={validation_result.get('validation', {}).get('passed')}"
        )
        return JSONResponse(content=content, status_code=status_code)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Controleren van de kloonconfiguratie mislukt")
        raise HTTPException(
            status_code=500,
            detail="De kloonconfiguratie kon niet worden gecontroleerd. Probeer het over een minuut opnieuw.",
        ) from e
    finally:
        if project_manager:
            await project_manager.close()


async def create_self_service_project(
    request: Request, project_data: SelfServiceProjectRequest = Body(...)
) -> JSONResponse:
    """Create a new project from the self-service portal form.

    This endpoint processes the comprehensive self-service form that includes:
    - Project details
    - Team members with roles
    - Multiple components with resource limits
    - Service integrations

    Example curl command:
    ```
    curl -X POST "http://localhost:9595/api/projects/self-service" \
      -H "Content-Type: application/json" \
      -d '{
        "project_name": "my-project",
        "project_description": "Test project",
        "cluster": "local",
        "user_email": ["user@example.com"],
        "user_roles": ["Developer"],
        "services": ["service-web", "service-sso"],
        "components": [{
          "type": "deployment",
          "port": 8080,
          "image": "nginx:latest"
        }]
      }'
    ```
    """
    start_time = time.time()
    project_manager = None
    subdomain_registered = False  # Track if we actually registered a subdomain for rollback
    subdomain_connector = None  # Connector for subdomain operations
    try:
        logger.info(f"Creating self-service project: {project_data.project_name}")

        refusal = invalid_new_project_name(project_data.project_name)
        if refusal is not None:
            raise HTTPException(status_code=400, detail=refusal)

        if project_data.domain_format:
            await validate_api_payload(
                {
                    "domain_format": project_data.domain_format,
                    "subdomain": project_data.subdomain,
                    "base_domain": project_data.base_domain,
                    "deployment_name": project_data.deployment_name,
                },
                CREATE_PROJECT_DOMAIN_VALIDATORS,
            )

        yaml_content = await generate_self_service_project_yaml(project_data)

        # Overwrite guard through the store, which owns the projects repo. reconcile()
        # first so a project created by another cluster is seen; it costs one
        # ls-remote when nothing changed.
        project_file_path = f"projects/{project_data.project_name}.yaml"
        store = get_project_store()
        await store.reconcile()
        if await store.read_path(project_file_path) is not None and not settings.ALLOW_PROJECTFILES_OVERWRITE:
            raise RuntimeError(
                f"Project '{project_data.project_name}' already exists. "
                f"Set ALLOW_PROJECTFILES_OVERWRITE=True to allow overwriting existing projects."
            )

        # Persist through the single validated save path so the self-service API
        # uses the same chokepoint as the UI and the other API endpoints: schema +
        # structural validation before the commit, canonical dumper, cache refresh.

        # No connector injected: ProjectManager then reads through the store's warm
        # copy, which has the commit this handler is about to make. An injected
        # clone predates that write and made process_project_from_git fail.
        project_manager = ProjectManager(project_file_relative_path=project_file_path)
        project_dict = load_yaml_from_string(yaml_content)
        if not project_dict:
            raise HTTPException(
                status_code=400,
                detail=f"Kon de projectconfiguratie voor '{project_data.project_name}' niet inlezen",
            )
        await project_manager.save_and_commit_project(
            project_dict, f"Create project {project_data.project_name} (self-service)"
        )

        logger.info(f"Self-service project file created successfully: {project_file_path}")

        processing_result = await project_manager.process_project_from_git(project_file_path)

        if processing_result:
            elapsed_time = time.time() - start_time
            logger.info(
                f"Self-service project creation completed successfully: {project_data.project_name} (took {elapsed_time:.2f} seconds)"
            )

            content = {
                "status": "success",
                "message": f"Self-service project '{project_data.project_name}' created and processed successfully",
                "project": {
                    "name": project_data.project_name,
                    "file_path": project_file_path,
                    "components": len(project_data.components) if project_data.components else 1,
                    "team_members": len(project_data.user_email) if project_data.user_email else 0,
                },
                "processing": {
                    "status": "completed",
                    "message": "Project resources created successfully",
                    "elapsed_time": f"{elapsed_time:.2f} seconds",
                },
            }
            return JSONResponse(content=content, status_code=200)
        else:
            # Processing failed, so a subdomain registered for it is given back.
            if subdomain_registered and project_data.subdomain and project_data.base_domain:
                await _rollback_subdomain_registration(
                    project_data.project_name,
                    project_data.deployment_name,
                    project_data.subdomain,
                    project_data.base_domain,
                )

            elapsed_time = time.time() - start_time
            logger.warning(
                f"Self-service project creation partially completed: {project_data.project_name} (took {elapsed_time:.2f} seconds)"
            )

            processing_error = project_manager.get_processing_error()
            content = {
                "status": "partial_success",
                "message": f"Self-service project '{project_data.project_name}' created but processing failed",
                "project": {"name": project_data.project_name, "file_path": project_file_path},
                "processing": {
                    "status": "failed",
                    "message": processing_error or "Failed to process project resources",
                    "elapsed_time": f"{elapsed_time:.2f} seconds",
                },
            }
            return JSONResponse(content=content, status_code=207)  # 207 Multi-Status

    except HTTPException:
        raise
    except (SubdomainNotAvailableError, SubdomainValidationError, BaseDomainValidationError) as e:
        # Note: subdomain_registered will be False since registration failed
        elapsed_time = time.time() - start_time
        logger.warning(f"Subdomain error creating self-service project: {e!s} (took {elapsed_time:.2f} seconds)")
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        if subdomain_registered and project_data.subdomain and project_data.base_domain:
            await _rollback_subdomain_registration(
                project_data.project_name,
                project_data.deployment_name,
                project_data.subdomain,
                project_data.base_domain,
            )

        elapsed_time = time.time() - start_time
        logger.exception("Aanmaken van het self-serviceproject mislukt na %.2f seconden", elapsed_time)
        raise HTTPException(
            status_code=500, detail="Het project kon niet worden aangemaakt. Probeer het over een minuut opnieuw."
        ) from e
    finally:
        if project_manager:
            await project_manager.close()


async def _rollback_subdomain_registration(
    project_name: ProjectNamePath, deployment_name: str, subdomain: str, base_domain: str
) -> None:
    """Rollback a subdomain registration after project creation failure.

    This is a best-effort cleanup - errors are logged but not raised.
    """
    try:
        connector = create_subdomain_connector()
        deleted = await connector.delete_by_deployment(project_name, deployment_name)
        if deleted:
            logger.info(
                f"Rolled back subdomain registration '{subdomain}.{base_domain}' for failed project '{project_name}'"
            )
        else:
            logger.debug(f"No subdomain registration to rollback for '{project_name}/{deployment_name}'")
    except Exception as rollback_error:  # noqa: BLE001  # best-effort rollback; it must not hide the failure it follows
        # Best effort: a rollback that fails may not hide the failure it follows.
        logger.error(f"Failed to rollback subdomain registration for '{project_name}': {rollback_error}")


class SubdomainRegistration(BaseModel):
    """Subdomain registration details."""

    id: int = Field(..., description="Registration ID")
    subdomain: str = Field(..., description="The subdomain", examples=["myapp"])
    base_domain: str = Field(..., description="The base domain", examples=["rijks.app"])
    project_name: str = Field(..., description="Project that owns this subdomain", examples=["my-project"])
    deployment_name: str = Field(..., description="Deployment using this subdomain", examples=["prod"])
    cluster: str = Field(..., description="Cluster where deployed", examples=["odcn-production"])
    created_at: str | None = Field(None, description="Registration timestamp")
    created_by: str | None = Field(None, description="Who created the registration")


class SubdomainListResponse(BaseModel):
    """Paginated response for subdomain registrations."""

    items: list[SubdomainRegistration] = Field(..., description="List of subdomain registrations")
    total: int = Field(..., description="Total count of matching registrations")
    limit: int = Field(..., description="Maximum items returned per page")
    offset: int = Field(..., description="Number of items skipped")


@api_router.get(
    "/subdomains",
    response_model=SubdomainListResponse,
    responses={
        200: {"description": "Paginated list of subdomain registrations"},
    },
)
@action(Action.SUBDOMAIN_READ)
@validate_api_token
async def list_subdomains(
    request: Request,
    project_name: str = Query(..., description="Project name matching the API key"),
    limit: int = 100,
    offset: int = 0,
) -> SubdomainListResponse:
    """List subdomain registrations with pagination support.

    ``project_name`` is required and is checked against the API key, so leaving it out can
    only produce ``401 Missing project_name parameter``.

    Example:
    ```bash
    # First page for a project
    curl "http://localhost:9595/api/subdomains?project_name=my-project&limit=50&offset=0" \\
      -H "X-API-Key: your-api-key"

    # Second page
    curl "http://localhost:9595/api/subdomains?project_name=my-project&limit=50&offset=50" \\
      -H "X-API-Key: your-api-key"
    ```
    """
    # Capped, so one request cannot ask for the whole table.
    if limit < 1:
        limit = 1
    elif limit > 1000:
        limit = 1000

    if offset < 0:
        offset = 0

    try:
        connector = create_subdomain_connector()

        if project_name:
            # Per project the whole list is read and sliced; only the full list pages in the
            # database.
            all_registrations = await connector.get_by_project(project_name)
            total = len(all_registrations)
            registrations = all_registrations[offset : offset + limit]
        else:
            registrations = await connector.list_all(limit=limit, offset=offset)
            total = await connector.count_all()

        items = []
        for reg in registrations:
            reg_dict = dict(reg)
            if reg_dict.get("created_at"):
                reg_dict["created_at"] = reg_dict["created_at"].isoformat()
            items.append(reg_dict)

        return SubdomainListResponse(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
        )
    except Exception as e:
        logger.exception("Opvragen van de subdomeinen mislukt")
        raise HTTPException(
            status_code=500,
            detail="De lijst met subdomeinen kon niet worden opgehaald. Probeer het over een minuut opnieuw.",
        ) from e
