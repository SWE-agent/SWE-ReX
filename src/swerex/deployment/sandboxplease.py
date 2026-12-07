import asyncio
import logging
import uuid
from typing import Any

from sandboxplease import (
    AsyncSandbox,
    AsyncSandboxPlease,
    NoEligibleProviderError,
    ProviderPreferences,
    SandboxEndedError,
)
from typing_extensions import Self

from swerex import PACKAGE_NAME, REMOTE_EXECUTABLE_NAME, __version__
from swerex.deployment.abstract import AbstractDeployment
from swerex.deployment.config import SandboxPleaseDeploymentConfig
from swerex.deployment.hooks.abstract import CombinedDeploymentHook, DeploymentHook
from swerex.exceptions import DeploymentNotStartedError
from swerex.runtime.abstract import IsAliveResponse
from swerex.runtime.remote import RemoteRuntime
from swerex.utils.log import get_logger
from swerex.utils.wait import _wait_until_alive


class SandboxPleaseDeployment(AbstractDeployment):
    def __init__(self, *, logger: logging.Logger | None = None, **kwargs: Any):
        self._config = SandboxPleaseDeploymentConfig(**kwargs)
        self._runtime: RemoteRuntime | None = None
        self._sandbox: AsyncSandbox | None = None
        self._client: AsyncSandboxPlease | None = None
        self._lock = asyncio.Lock()
        self._hooks = CombinedDeploymentHook()
        self.logger = logger or get_logger("rex-deploy")

    def add_hook(self, hook: DeploymentHook):
        self._hooks.add_hook(hook)

    @classmethod
    def from_config(cls, config: SandboxPleaseDeploymentConfig) -> Self:
        return cls(**config.model_dump())

    async def start(self):
        """Start the runtime in a SandboxPlease sandbox."""
        async with self._lock:
            if self._runtime is not None:
                return
            await self._stop()
            client = self._client = AsyncSandboxPlease()
            provider: ProviderPreferences = {"require": ["ports", "internet", "background_processes"]}
            try:
                try:
                    self._sandbox = await client.sandboxes.create(
                        provider=provider, template=self._config.image, timeout=self._config.container_timeout
                    )
                except NoEligibleProviderError:
                    if self._config.image is None:
                        raise
                    self.logger.warning(
                        "No eligible provider for image %s. Using the default template.", self._config.image
                    )
                    self._sandbox = await client.sandboxes.create(
                        provider=provider, timeout=self._config.container_timeout
                    )

                sandbox = self._sandbox
                self.logger.info("Created SandboxPlease sandbox %s on %s", sandbox.id, sandbox.provider)
                token = uuid.uuid4().hex
                await sandbox.exec(
                    "set -e\n"
                    f"server=$(command -v {REMOTE_EXECUTABLE_NAME} || true)\n"
                    'if [ -z "$server" ]; then\n'
                    "    venv=$(mktemp -d)\n"
                    '    python3 -m venv "$venv"\n'
                    f'    "$venv/bin/python" -m pip install {PACKAGE_NAME}=={__version__}\n'
                    f'    server="$venv/bin/{REMOTE_EXECUTABLE_NAME}"\n'
                    "fi\n"
                    f'nohup "$server" --port {self._config.port} --auth-token {token} '
                    "</dev/null >/tmp/swerex-remote.log 2>&1 &",
                    check=True,
                    timeout=self._config.container_timeout,
                )
                host = await sandbox.ports.url(self._config.port)
                runtime = RemoteRuntime(
                    host=host.rstrip("/"), port=None, auth_token=token, timeout=5.0, logger=self.logger
                )
                await _wait_until_alive(
                    runtime.is_alive,
                    timeout=self._config.startup_timeout,
                    function_timeout=min(5.0, self._config.startup_timeout),
                )
                self._runtime = runtime
            except (Exception, asyncio.CancelledError):
                try:
                    await self._stop()
                except Exception:
                    self.logger.exception("Failed to clean up SandboxPlease deployment")
                raise

    async def is_alive(self, *, timeout: float | None = None) -> IsAliveResponse:
        return await self.runtime.is_alive(timeout=timeout)

    async def stop(self):
        """Remove the SandboxPlease sandbox."""
        async with self._lock:
            await self._stop()

    async def _stop(self):
        self._runtime = None
        if self._sandbox is not None:
            try:
                await self._sandbox.kill()
            except SandboxEndedError:
                pass
            self.logger.info("Removed SandboxPlease sandbox %s", self._sandbox.id)
            self._sandbox = None
        if self._client is not None:
            await self._client.close()
            self._client = None

    @property
    def runtime(self) -> RemoteRuntime:
        if self._runtime is None:
            raise DeploymentNotStartedError()
        return self._runtime
