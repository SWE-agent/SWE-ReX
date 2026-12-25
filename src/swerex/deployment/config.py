import re
from pathlib import PurePath
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from swerex.deployment.abstract import AbstractDeployment

_RUNCRATE_DEFAULT_API_BASE_URL = "https://www.runcrate.ai"
_RUNCRATE_ALLOWED_GPU_COUNTS = frozenset({0, 1, 2, 4, 8})
_RUNCRATE_SSH_USER_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_RUNCRATE_CANONICAL_GPU_TYPES: tuple[str, ...] = (
    "B300",
    "B200",
    "H200",
    "H200_nvl",
    "H100",
    "GH200",
    "A100_80G",
    "A100",
    "L40S",
    "L40",
    "RTXPro6000",
    "RTX6000Ada",
    "RTX5090",
    "RTX4090",
    "A40",
    "A6000",
    "A10",
    "A4000",
    "V100",
    "V100_32G",
    "MI355X",
    "MI350X",
    "MI300X",
    "MI250X",
    "MI210",
    "CPU",
)
_RUNCRATE_GPU_ALIASES: dict[str, str] = {
    **{re.sub(r"[^a-z0-9]+", "", code.lower()): code for code in _RUNCRATE_CANONICAL_GPU_TYPES},
    "h200sxm": "H200",
    "h200sxm5": "H200",
    "h200141g": "H200",
    "h200141gb": "H200",
    "h100sxm": "H100",
    "h100sxm5": "H100",
    "h100pcie": "H100",
    "h10080g": "H100",
    "h10080gb": "H100",
    "a10080gb": "A100_80G",
    "a100sxm80g": "A100_80G",
    "a100sxm80gb": "A100_80G",
    "a100pcie80g": "A100_80G",
    "a100pcie80gb": "A100_80G",
    "a10040g": "A100",
    "a10040gb": "A100",
    "rtxpro6000blackwell": "RTXPro6000",
    "rtxa6000ada": "RTX6000Ada",
    "6000ada": "RTX6000Ada",
    "5090": "RTX5090",
    "4090": "RTX4090",
    "rtxa6000": "A6000",
    "rtxa4000": "A4000",
    "v10016g": "V100",
    "v10016gb": "V100",
    "v10032gb": "V100_32G",
}
_RUNCRATE_VENDOR_PREFIXES: tuple[str, ...] = ("nvidia", "geforce", "amd", "instinct", "tesla", "radeon")


def _normalize_runcrate_gpu_type(value: str | None) -> str | None:
    """Normalize a Runcrate GPU type or common alias to its canonical code."""
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    compact = re.sub(r"[^a-z0-9]+", "", stripped.lower())
    if compact in _RUNCRATE_GPU_ALIASES:
        return _RUNCRATE_GPU_ALIASES[compact]
    trimmed = compact
    changed = True
    while changed:
        changed = False
        for prefix in _RUNCRATE_VENDOR_PREFIXES:
            if trimmed.startswith(prefix) and len(trimmed) > len(prefix):
                trimmed = trimmed[len(prefix) :]
                changed = True
                if trimmed in _RUNCRATE_GPU_ALIASES:
                    return _RUNCRATE_GPU_ALIASES[trimmed]
    return stripped


class LocalDeploymentConfig(BaseModel):
    """Configuration for running locally."""

    type: Literal["local"] = "local"
    """Discriminator for (de)serialization/CLI. Do not change."""

    model_config = ConfigDict(extra="forbid")

    def get_deployment(self) -> AbstractDeployment:
        from swerex.deployment.local import LocalDeployment

        return LocalDeployment.from_config(self)


class DockerDeploymentConfig(BaseModel):
    """Configuration for running locally in a Docker or Podman container."""

    image: str = "python:3.11"
    """The name of the container image to use."""
    port: int | None = None
    """The port that the container connects to. If None, a free port is found."""
    docker_args: list[str] = []
    """Additional arguments to pass to the container run command. If --platform is specified here, it will be moved to the platform field."""
    startup_timeout: float = 180.0
    """The time to wait for the runtime to start."""
    pull: Literal["never", "always", "missing"] = "missing"
    """When to pull container images."""
    remove_images: bool = False
    """Whether to remove the image after it has stopped."""
    python_standalone_dir: str | None = None
    """The directory to use for the python standalone."""
    platform: str | None = None
    """The platform to use for the container image."""
    remove_container: bool = True
    """Whether to remove the container after it has stopped."""
    container_runtime: Literal["docker", "podman"] = "docker"
    """The container runtime to use (docker or podman)."""
    exec_shell: list[str] = ["/bin/sh", "-c"]
    """The shell executable and arguments to use for running commands."""
    docker_internal_host: str = "http://127.0.0.1"
    """The host to use for connecting to the runtime.
    In most cases you can leave this as-is, however for docker-in-docker
    setups you might have to set it to http://host.docker.internal/ 
    (see https://github.com/SWE-agent/SWE-ReX/issues/253 for more information).
    """

    type: Literal["docker"] = "docker"
    """Discriminator for (de)serialization/CLI. Do not change."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    def validate_platform_args(cls, data: dict) -> dict:
        if not isinstance(data, dict):
            return data

        docker_args = data.get("docker_args", [])
        platform = data.get("platform")

        platform_arg_idx = next((i for i, arg in enumerate(docker_args) if arg.startswith("--platform")), -1)

        if platform_arg_idx != -1:
            if platform is not None:
                msg = "Cannot specify platform both via 'platform' field and '--platform' in docker_args"
                raise ValueError(msg)
            # Extract platform value from --platform argument
            if "=" in docker_args[platform_arg_idx]:
                # Handle case where platform is specified as --platform=value
                data["platform"] = docker_args[platform_arg_idx].split("=", 1)[1]
                data["docker_args"] = docker_args[:platform_arg_idx] + docker_args[platform_arg_idx + 1 :]
            elif platform_arg_idx + 1 < len(docker_args):
                data["platform"] = docker_args[platform_arg_idx + 1]
                # Remove the --platform and its value from docker_args
                data["docker_args"] = docker_args[:platform_arg_idx] + docker_args[platform_arg_idx + 2 :]
            else:
                msg = "--platform argument must be followed by a value"
                raise ValueError(msg)

        return data

    def get_deployment(self) -> AbstractDeployment:
        from swerex.deployment.docker import DockerDeployment

        return DockerDeployment.from_config(self)


class ModalDeploymentConfig(BaseModel):
    """Configuration for running on Modal."""

    image: str | PurePath = "python:3.11"
    """Image to use for the deployment."""

    startup_timeout: float = 180.0
    """The time to wait for the runtime to start."""

    runtime_timeout: float = 60.0
    """Runtime timeout (default timeout for all runtime requests)
    """

    deployment_timeout: float = 3600.0
    """Kill deployment after this many seconds no matter what.
    This is a useful killing switch to ensure that you don't spend too 
    much money on modal.
    """

    modal_sandbox_kwargs: dict[str, Any] = {}
    """Additional arguments to pass to `modal.Sandbox.create`"""

    type: Literal["modal"] = "modal"
    """Discriminator for (de)serialization/CLI. Do not change."""

    install_pipx: bool = True
    """Whether to install pipx with apt in the container.
    This is enabled by default so we can fall back to installing swe-rex
    with pipx if the image does not have it. However, depending on your image,
    installing pipx might fail (or be slow).
    """

    model_config = ConfigDict(extra="forbid")

    def get_deployment(self) -> AbstractDeployment:
        from swerex.deployment.modal import ModalDeployment

        return ModalDeployment.from_config(self)


class FargateDeploymentConfig(BaseModel):
    """Configuration for running on AWS Fargate."""

    image: str = "python:3.11"
    port: int = 8880
    cluster_name: str = "swe-rex-cluster"
    execution_role_prefix: str = "swe-rex-execution-role"
    task_definition_prefix: str = "swe-rex-task"
    log_group: str | None = "/ecs/swe-rex-deployment"
    security_group_prefix: str = "swe-rex-deployment-sg"
    fargate_args: dict[str, str] = {}
    container_timeout: float = 60 * 15
    runtime_timeout: float = 60

    type: Literal["fargate"] = "fargate"
    """Discriminator for (de)serialization/CLI. Do not change."""

    model_config = ConfigDict(extra="forbid")

    def get_deployment(self) -> AbstractDeployment:
        from swerex.deployment.fargate import FargateDeployment

        return FargateDeployment.from_config(self)


class RemoteDeploymentConfig(BaseModel):
    """Configuration for `RemoteDeployment`, a wrapper around `RemoteRuntime` that can be used to connect to any
    swerex server.
    """

    auth_token: str
    """The token to use for authentication."""
    host: str = "http://127.0.0.1"
    """The host to connect to."""
    port: int | None = None
    """The port to connect to."""
    timeout: float = 0.15

    type: Literal["remote"] = "remote"
    """Discriminator for (de)serialization/CLI. Do not change."""

    model_config = ConfigDict(extra="forbid")

    def get_deployment(self) -> AbstractDeployment:
        from swerex.deployment.remote import RemoteDeployment

        return RemoteDeployment.from_config(self)


class DummyDeploymentConfig(BaseModel):
    """Configuration for `DummyDeployment`, a deployment that is used for testing."""

    type: Literal["dummy"] = "dummy"
    """Discriminator for (de)serialization/CLI. Do not change."""

    model_config = ConfigDict(extra="forbid")

    def get_deployment(self) -> AbstractDeployment:
        from swerex.deployment.dummy import DummyDeployment

        return DummyDeployment.from_config(self)


class DaytonaDeploymentConfig(BaseModel):
    """Configuration for Daytona deployment."""

    api_key: str = Field(default="", description="Daytona API key for authentication")
    target: str = Field(default="us", description="Daytona target region (us, eu, etc.)")
    port: int = Field(default=8000, description="Port to expose for the SWE Rex server")
    container_timeout: float = Field(default=60 * 15, description="Timeout for the container")
    runtime_timeout: float = Field(default=60, description="Timeout for the runtime")
    image: str = Field(default="python:3.11", description="Image to use for the sandbox")

    def get_deployment(self) -> AbstractDeployment:
        from swerex.deployment.daytona import DaytonaDeployment

        return DaytonaDeployment.from_config(self)


class RuncrateDeploymentConfig(BaseModel):
    """Configuration for running on Runcrate, an AI cloud."""

    image: str | None = "python:3.11"
    """Docker container image to run on the Runcrate VM. Set to None to run swerex-remote directly on the VM."""
    gpu_type: str | None = None
    """Canonical Runcrate GPU type or alias (e.g. 'H100', 'A100_80G', 'L40S', 'MI300X', 'CPU')."""
    gpu_count: int = Field(default=0, ge=0)
    """Number of GPUs to request: 0 for a CPU VM, or one of 1, 2, 4, 8."""
    instance_type_id: str | None = None
    """Explicit Runcrate instance type ID from /api/v1/instances/types."""
    region: str | None = None
    """Optional Runcrate region code (omitted when None, blank, or 'global')."""
    cpu_cores: int | None = Field(default=None, ge=1)
    """Minimum number of vCPUs required when selecting an instance type."""
    memory_gb: int | None = Field(default=None, ge=1)
    """Minimum RAM in GiB required when selecting an instance type."""
    storage_gb: int | None = Field(default=None, ge=1)
    """Minimum disk size in GiB required when selecting an instance type."""
    template: str = "ubuntu-devbox"
    """Runcrate VM image template."""
    api_key: str | None = Field(default=None, repr=False)
    """Runcrate API key. Falls back to the RUNCRATE_API_KEY environment variable when unset."""
    api_base_url: str = _RUNCRATE_DEFAULT_API_BASE_URL
    """Runcrate API base URL. Falls back to RUNCRATE_API_BASE_URL when left at the default."""
    ssh_key_id: str | None = None
    """Optional existing Runcrate SSH key ID to use instead of generating an ephemeral key."""
    ssh_private_key_path: str | None = None
    """Path to the local private key matching ssh_key_id."""
    ssh_user: str = "root"
    """SSH username for connecting to the VM."""
    strict_host_key_checking: Literal["accept-new", "yes", "no"] = "accept-new"
    """OpenSSH StrictHostKeyChecking option for VM connections and tunnel."""
    known_hosts_path: str | None = None
    """Optional path to an OpenSSH known_hosts file (required when strict_host_key_checking='yes')."""
    port: int = Field(default=8000, ge=1, le=65535)
    """Loopback port on the Runcrate VM where swerex-remote listens."""
    local_port: int | None = Field(default=None, ge=1, le=65535)
    """Local loopback port for the SSH tunnel. If None, a free port is chosen automatically."""
    docker_args: list[str] = Field(default_factory=list)
    """Additional arguments passed to `docker run` when `image` is set."""
    pass_gpus: bool = True
    """Pass VM GPUs through to the Docker container when running on a GPU VM."""
    include_community: bool = False
    """Include community host offers in addition to datacenter offers."""
    include_spot: bool = False
    """Include spot offers that may be reclaimed with notice."""
    eea_only: bool = False
    """Restrict provisioning to hosts registered in the European Economic Area."""
    max_runtime_minutes: int | None = Field(default=None, ge=1)
    """Optional server-side auto-stop runtime cap in minutes."""
    startup_timeout: float = Field(default=600.0, gt=0)
    """Total time budget in seconds for provisioning the VM and starting the runtime."""
    runtime_timeout: float = Field(default=60.0, gt=0)
    """Default request timeout in seconds for RemoteRuntime calls."""
    ssh_connect_timeout: float = Field(default=180.0, gt=0)
    """Maximum seconds to wait for SSH readiness after the VM reports running."""

    type: Literal["runcrate"] = "runcrate"
    """Discriminator for (de)serialization/CLI. Do not change."""

    model_config = ConfigDict(extra="forbid")

    @field_validator("image")
    @classmethod
    def validate_image(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            msg = "image must be a non-empty string or None"
            raise ValueError(msg)
        return value.strip() if value is not None else None

    @field_validator("gpu_type", mode="before")
    @classmethod
    def validate_gpu_type(cls, value: Any) -> Any:
        if isinstance(value, str):
            return _normalize_runcrate_gpu_type(value)
        return value

    @field_validator("gpu_count")
    @classmethod
    def validate_gpu_count(cls, value: int) -> int:
        if value not in _RUNCRATE_ALLOWED_GPU_COUNTS:
            msg = f"gpu_count must be 0 (CPU) or one of 1, 2, 4, 8; got {value}"
            raise ValueError(msg)
        return value

    @field_validator("api_key")
    @classmethod
    def validate_api_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("instance_type_id", "ssh_key_id", "ssh_private_key_path", "known_hosts_path")
    @classmethod
    def validate_optional_non_empty(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            msg = "field must be a non-empty string or None"
            raise ValueError(msg)
        return stripped

    @field_validator("template")
    @classmethod
    def validate_template(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            msg = "template must be a non-empty string"
            raise ValueError(msg)
        return stripped

    @field_validator("ssh_user")
    @classmethod
    def validate_ssh_user(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped or not _RUNCRATE_SSH_USER_PATTERN.fullmatch(stripped):
            msg = f"ssh_user must be a valid POSIX username (got {value!r})"
            raise ValueError(msg)
        return stripped

    @field_validator("region")
    @classmethod
    def validate_region(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("api_base_url")
    @classmethod
    def validate_api_base_url(cls, value: str) -> str:
        stripped = value.strip().rstrip("/")
        parsed = urlparse(stripped)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            msg = f"api_base_url must be a valid http(s) URL; got {value!r}"
            raise ValueError(msg)
        return stripped

    @model_validator(mode="after")
    def validate_cross_fields(self) -> "RuncrateDeploymentConfig":
        if self.gpu_type is not None:
            if self.gpu_type.upper() == "CPU":
                if self.gpu_count != 0:
                    msg = f"gpu_count must be 0 when gpu_type is 'CPU'; got {self.gpu_count}"
                    raise ValueError(msg)
            elif self.gpu_count == 0:
                if "gpu_count" in self.model_fields_set:
                    msg = f"gpu_count cannot be 0 when gpu_type={self.gpu_type!r} is set; use 1, 2, 4, or 8"
                    raise ValueError(msg)
                self.gpu_count = 1
        if bool(self.ssh_key_id) != bool(self.ssh_private_key_path):
            msg = "ssh_key_id and ssh_private_key_path must both be set together, or both omitted"
            raise ValueError(msg)
        if self.strict_host_key_checking == "yes" and self.known_hosts_path is None:
            msg = "known_hosts_path is required when strict_host_key_checking='yes'"
            raise ValueError(msg)
        if self.image is None and self.docker_args:
            msg = "docker_args cannot be set when image is None"
            raise ValueError(msg)
        for index, raw_arg in enumerate(self.docker_args):
            arg = raw_arg.strip()
            is_short_publish = (
                arg.startswith("-")
                and not arg.startswith("--")
                and len(arg) >= 2
                and ("p" in arg[1:].split("=", 1)[0] or "P" in arg[1:].split("=", 1)[0])
            )
            if (
                arg in {"-p", "-P", "--publish", "--publish-all", "--name"}
                or arg.startswith(("--publish=", "--publish-all=", "--name="))
                or is_short_publish
            ):
                msg = f"docker_args cannot override container port publishing or container name (got {raw_arg!r})"
                raise ValueError(msg)
            if arg in {"--network=host", "--net=host"} or (
                arg in {"--network", "--net"}
                and index + 1 < len(self.docker_args)
                and self.docker_args[index + 1].strip() == "host"
            ):
                msg = "docker_args cannot use host networking because swerex-remote binds strictly to loopback"
                raise ValueError(msg)
        return self

    def get_deployment(self) -> AbstractDeployment:
        from swerex.deployment.runcrate import RuncrateDeployment

        return RuncrateDeployment.from_config(self)


DeploymentConfig = (
    LocalDeploymentConfig
    | DockerDeploymentConfig
    | ModalDeploymentConfig
    | FargateDeploymentConfig
    | RemoteDeploymentConfig
    | DummyDeploymentConfig
    | DaytonaDeploymentConfig
    | RuncrateDeploymentConfig
)
"""Union of all deployment configurations. Useful for type hints."""


def get_deployment(
    config: DeploymentConfig,
) -> AbstractDeployment:
    return config.get_deployment()
