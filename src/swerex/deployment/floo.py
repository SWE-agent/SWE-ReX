import asyncio
import logging
import os
import time
import uuid
from typing import Any

import floo_sandbox
from typing_extensions import Self

from swerex import PACKAGE_NAME, REMOTE_EXECUTABLE_NAME
from swerex.deployment.abstract import AbstractDeployment
from swerex.deployment.config import FlooDeploymentConfig
from swerex.deployment.hooks.abstract import CombinedDeploymentHook, DeploymentHook
from swerex.exceptions import DeploymentNotStartedError
from swerex.runtime.abstract import IsAliveResponse
from swerex.runtime.remote import RemoteRuntime
from swerex.utils.log import get_logger
from swerex.utils.wait import _wait_until_alive

__all__ = ["FlooDeployment"]


class FlooDeployment(AbstractDeployment):
    """Deployment on [Floo](https://getfloo.com) sandboxes.

    Floo runs isolated code-execution sandboxes through its API. The
    `floo-sandbox` Python SDK exposes the same `App`/`Image`/`Sandbox`
    surface as Modal's SDK, so this deployment closely mirrors
    `ModalDeployment`. The deployment will only start when the `start`
    method is being called.
    """

    def __init__(
        self,
        *,
        logger: logging.Logger | None = None,
        **kwargs: Any,
    ):
        self._config = FlooDeploymentConfig(**kwargs)
        self._runtime: RemoteRuntime | None = None
        self._sandbox: floo_sandbox.Sandbox | None = None
        self._app: floo_sandbox.App | None = None
        self._port = self._config.port
        self.logger = logger or get_logger("rex-deploy")
        self._hooks = CombinedDeploymentHook()

    def add_hook(self, hook: DeploymentHook):
        self._hooks.add_hook(hook)

    @classmethod
    def from_config(cls, config: FlooDeploymentConfig) -> Self:
        return cls(**config.model_dump())

    def _init_floo(self):
        """Point the floo-sandbox SDK at the configured API key.

        The SDK reads its key from the `FLOO_API_KEY` environment variable;
        SWE-ReX configs follow the `FLOO_KEY` convention used by other Floo
        integrations, so an explicitly configured key is bridged over here.
        """
        if self._config.api_key:
            os.environ["FLOO_API_KEY"] = self._config.api_key

    def _get_image(self) -> floo_sandbox.Image:
        if isinstance(self._config.image, floo_sandbox.Image):
            return self._config.image
        image = floo_sandbox.Image.from_registry(str(self._config.image))
        if self._config.install_pipx:
            image = image.apt_install("pipx").run_commands("pipx ensurepath")
        return image

    def _get_token(self) -> str:
        return str(uuid.uuid4())

    def _start_swerex_cmd(self, token: str) -> str:
        """Start swerex-remote on the remote. If swerex is not installed already,
        install pipx and then run swerex-remote with pipx run.
        """
        rex_args = f"--port {self._port} --auth-token {token}"
        return f"{REMOTE_EXECUTABLE_NAME} {rex_args} || pipx run {PACKAGE_NAME} {rex_args}"

    async def is_alive(self, *, timeout: float | None = None) -> IsAliveResponse:
        """Checks if the runtime is alive. The return value can be
        tested with bool().

        Raises:
            DeploymentNotStartedError: If the deployment was not started.
        """
        if self._runtime is None or self._sandbox is None:
            raise DeploymentNotStartedError()
        exit_code = await self._sandbox.poll.aio()
        if exit_code is not None:
            msg = "Container process terminated."
            output = "stdout:\n" + await self._sandbox.stdout.read.aio()  # type: ignore
            output += "\nstderr:\n" + await self._sandbox.stderr.read.aio()  # type: ignore
            msg += "\n" + output
            raise RuntimeError(msg)
        return await self._runtime.is_alive(timeout=timeout)

    async def _wait_until_alive(self, timeout: float = 10.0):
        assert self._runtime is not None
        return await _wait_until_alive(self.is_alive, timeout=timeout, function_timeout=self._runtime._config.timeout)

    async def start(self):
        """Starts the runtime in a Floo sandbox."""
        if self._runtime is not None and self._sandbox is not None:
            self.logger.warning("Deployment is already started. Ignoring duplicate start() call.")
            return

        self._init_floo()
        self.logger.info("Starting Floo sandbox")
        self._hooks.on_custom_step("Starting Floo sandbox")
        t0 = time.time()
        token = self._get_token()
        self._app = await floo_sandbox.App.lookup.aio("swe-rex", create_if_missing=True)
        self._sandbox = await floo_sandbox.Sandbox.create.aio(
            "/usr/bin/env",
            "bash",
            "-c",
            self._start_swerex_cmd(token),
            image=self._get_image(),
            timeout=int(self._config.deployment_timeout),
            encrypted_ports=[self._port],
            app=self._app,
            **self._config.floo_sandbox_kwargs,
        )
        tunnels = await self._sandbox.tunnels.aio()
        tunnel = tunnels[self._port]
        elapsed_sandbox_creation = time.time() - t0
        self.logger.info(f"Sandbox ({self._sandbox.object_id}) created in {elapsed_sandbox_creation:.2f}s")
        await asyncio.sleep(1)
        self.logger.info(f"Starting runtime at {tunnel.url}")
        self._hooks.on_custom_step("Starting runtime")
        self._runtime = RemoteRuntime(
            host=tunnel.url, timeout=self._config.runtime_timeout, auth_token=token, logger=self.logger
        )
        remaining_startup_timeout = max(0, self._config.startup_timeout - elapsed_sandbox_creation)
        t1 = time.time()
        await self._wait_until_alive(timeout=remaining_startup_timeout)
        self.logger.info(f"Runtime started in {time.time() - t1:.2f}s")

    async def stop(self):
        """Stops the runtime and terminates the Floo sandbox."""
        if self._runtime is not None:
            await self._runtime.close()
            self._runtime = None
        if self._sandbox is not None:
            # Check if the sandbox is still running
            exit_code = await self._sandbox.poll.aio()

            # If exit_code is None, the process is still active -> Terminate it
            if exit_code is None:
                self.logger.info(f"Terminating sandbox {self._sandbox.object_id}...")
                await self._sandbox.terminate.aio()
        self._sandbox = None
        self._app = None

    @property
    def runtime(self) -> RemoteRuntime:
        """Returns the runtime if running.

        Raises:
            DeploymentNotStartedError: If the deployment was not started.
        """
        if self._runtime is None:
            raise DeploymentNotStartedError()
        return self._runtime

    @property
    def sandbox(self) -> floo_sandbox.Sandbox:
        """Returns the Floo sandbox

        Raises:
            DeploymentNotStartedError: If the deployment was not started.
        """
        if self._sandbox is None:
            raise DeploymentNotStartedError()
        return self._sandbox
