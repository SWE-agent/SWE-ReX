import logging
import os
import time
import uuid
from typing import Any

from typing_extensions import Self

from swerex import PACKAGE_NAME, REMOTE_EXECUTABLE_NAME
from swerex.deployment.abstract import AbstractDeployment
from swerex.deployment.config import SmolnyDeploymentConfig
from swerex.deployment.hooks.abstract import CombinedDeploymentHook, DeploymentHook
from swerex.exceptions import DeploymentNotStartedError
from swerex.runtime.abstract import IsAliveResponse
from swerex.runtime.remote import RemoteRuntime
from swerex.utils.log import get_logger
from swerex.utils.wait import _wait_until_alive


class SmolnyDeployment(AbstractDeployment):
    """Deployment backed by a Smolny Firecracker microVM."""

    def __init__(
        self,
        *,
        logger: logging.Logger | None = None,
        **kwargs: Any,
    ):
        self._config = SmolnyDeploymentConfig(**kwargs)
        self._runtime: RemoteRuntime | None = None
        self._client: Any = None
        self._vm_name: str | None = None
        self._auth_token: str | None = None
        self.logger = logger or get_logger("rex-deploy")
        self._hooks = CombinedDeploymentHook()

    def add_hook(self, hook: DeploymentHook):
        self._hooks.add_hook(hook)

    @classmethod
    def from_config(cls, config: SmolnyDeploymentConfig) -> Self:
        return cls(**config.model_dump())

    def _init_client(self):
        """Initialize the Smolny ProviderClient lazily so `smolny-provider-client` stays optional."""
        try:
            from smolny_provider import ProviderClient
        except ImportError as e:
            msg = "Install `swe-rex[smolny]` (or `pip install smolny-provider-client`) to use SmolnyDeployment."
            raise ImportError(msg) from e

        token = self._config.api_key or os.environ.get("SMOLNY_PROVIDER_TOKEN") or os.environ.get("SMOLNY_API_KEY", "")
        if not token:
            msg = "Smolny API token is required (pass `api_key` or set `SMOLNY_PROVIDER_TOKEN`)."
            raise ValueError(msg)
        api_url = (self._config.api_url or os.environ.get("SMOLNY_PROVIDER_URL") or "https://api.smolny.tech").rstrip(
            "/"
        )
        self._client = ProviderClient(api_url, token)

    def _get_token(self) -> str:
        return str(uuid.uuid4())

    def _get_command(self, *, token: str) -> str:
        main_command = f"{REMOTE_EXECUTABLE_NAME} --port {self._config.port} --auth-token {token}"
        fallback_commands = [
            "apt-get update -y",
            "apt-get install -y pipx",
            "pipx ensurepath",
            f"pipx run {PACKAGE_NAME} --port {self._config.port} --auth-token {token}",
        ]
        fallback_script = " && ".join(fallback_commands)
        inner_command = f"{main_command} || ( {fallback_script} )"
        return f"nohup timeout {int(self._config.container_timeout)}s bash -lc '{inner_command}' >/tmp/swerex-remote.log 2>&1 &"

    async def is_alive(self, *, timeout: float | None = None) -> IsAliveResponse:
        if self._runtime is None or self._client is None or self._vm_name is None:
            raise DeploymentNotStartedError()

        info = self._client.get_microvm(self._vm_name)
        status = str(info.get("status", "")).lower()
        if status and status not in ("running", "ready", "started"):
            msg = f"Smolny microVM {self._vm_name!r} is not running (status={status!r})"
            raise RuntimeError(msg)

        return await self._runtime.is_alive(timeout=timeout)

    async def _wait_until_alive(self, timeout: float):
        return await _wait_until_alive(self.is_alive, timeout=timeout, function_timeout=self._config.container_timeout)

    async def start(self):
        """Provision a Smolny Firecracker microVM and start `swerex-remote` inside it."""
        self._init_client()
        assert self._client is not None

        self._vm_name = self._config.name or f"swerex-{uuid.uuid4().hex[:10]}"
        self.logger.info(f"Creating Smolny Firecracker microVM {self._vm_name!r}...")
        self._client.create_microvm(
            self._vm_name,
            template=self._config.template,
            vcpu=self._config.vcpu,
            memory_mib=self._config.memory_mib,
        )

        self._auth_token = self._get_token()
        command = self._get_command(token=self._auth_token)
        self.logger.info("Starting swerex-remote in Smolny microVM...")
        res = self._client.exec_microvm(self._vm_name, ["/bin/bash", "-lc", command], timeout=30)
        if int(res.get("exit_code", 0)) != 0:
            err = res.get("stderr") or res.get("stdout") or "unknown error"
            await self.stop()
            msg = f"Failed to start SWE-ReX server in Smolny microVM: {err}"
            raise RuntimeError(msg)

        link = self._client.create_microvm_preview_link(
            self._vm_name,
            self._config.port,
            ttl_seconds=int(self._config.container_timeout),
        )
        host = str(link.get("url") or link.get("href") or "")
        if not host:
            await self.stop()
            msg = f"Smolny preview link did not return a URL: {link!r}"
            raise RuntimeError(msg)

        self._runtime = RemoteRuntime(host=host, port=None, auth_token=self._auth_token, logger=self.logger)

        t0 = time.time()
        await self._wait_until_alive(timeout=self._config.runtime_timeout)
        self.logger.info(f"Smolny runtime started in {time.time() - t0:.2f}s")

    def checkpoint(self, snapshot_name: str | None = None) -> dict[str, Any]:
        """Take a live Firecracker checkpoint (RAM + XFS reflink disk) without stopping the VM."""
        if self._client is None or self._vm_name is None:
            raise DeploymentNotStartedError()
        return self._client.snapshot_microvm(self._vm_name, snapshot_name=snapshot_name, keep_running=True)

    def rollback(self, snapshot_id: str) -> dict[str, Any]:
        """Restore the microVM to a previous Firecracker checkpoint."""
        if self._client is None or self._vm_name is None:
            raise DeploymentNotStartedError()
        return self._client.resume_microvm(self._vm_name, snapshot_id=snapshot_id)

    async def stop(self):
        """Stop the runtime and delete the Smolny Firecracker microVM."""
        if self._runtime is not None:
            await self._runtime.close()
            self._runtime = None

        if self._client is not None and self._vm_name is not None:
            try:
                self.logger.info(f"Deleting Smolny microVM {self._vm_name!r}...")
                self._client.delete_microvm(self._vm_name)
            except Exception as e:
                self.logger.error(f"Failed to delete Smolny microVM {self._vm_name!r}: {e}")

        self._vm_name = None
        self._auth_token = None

    @property
    def runtime(self) -> RemoteRuntime:
        if self._runtime is None:
            raise DeploymentNotStartedError()
        return self._runtime
