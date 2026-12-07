import os
from unittest.mock import AsyncMock, Mock

import pytest
from sandboxplease import NoEligibleProviderError

from swerex.deployment import get_deployment
from swerex.deployment.config import SandboxPleaseDeploymentConfig
from swerex.deployment.sandboxplease import SandboxPleaseDeployment
from swerex.exceptions import DeploymentNotStartedError
from swerex.runtime.abstract import Command


async def test_sandboxplease_falls_back_to_default_template_and_cleans_up_on_failure(monkeypatch):
    sandbox = Mock(exec=AsyncMock(side_effect=RuntimeError("Could not start server")), kill=AsyncMock())
    create = AsyncMock(side_effect=[NoEligibleProviderError(400, "no_eligible_provider", "No provider"), sandbox])
    client = Mock(sandboxes=Mock(create=create), close=AsyncMock())
    monkeypatch.setattr("swerex.deployment.sandboxplease.AsyncSandboxPlease", lambda: client)
    deployment = get_deployment(SandboxPleaseDeploymentConfig(image="python:3.11-slim", container_timeout=300))
    assert isinstance(deployment, SandboxPleaseDeployment)

    with pytest.raises(RuntimeError, match="Could not start server"):
        await deployment.start()

    assert create.await_args_list[0].kwargs["template"] == "python:3.11-slim"
    assert create.await_args_list[1].kwargs == {
        "provider": {"require": ["ports", "internet", "background_processes"]},
        "timeout": 300,
    }
    sandbox.kill.assert_awaited_once()
    client.close.assert_awaited_once()
    with pytest.raises(DeploymentNotStartedError):
        await deployment.is_alive()


@pytest.mark.cloud
@pytest.mark.skipif(not os.environ.get("SANDBOXPLEASE_API_KEY"), reason="SANDBOXPLEASE_API_KEY is required")
async def test_sandboxplease_deployment():
    deployment = SandboxPleaseDeployment(container_timeout=300)
    try:
        await deployment.start()
        assert await deployment.is_alive()
        response = await deployment.runtime.execute(Command(command=["echo", "hello"], check=True))
        assert response.stdout.strip() == "hello"
    finally:
        await deployment.stop()
