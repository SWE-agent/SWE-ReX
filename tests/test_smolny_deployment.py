from unittest.mock import AsyncMock, MagicMock

import pytest

from swerex.deployment.config import SmolnyDeploymentConfig, get_deployment
from swerex.deployment.smolny import SmolnyDeployment
from swerex.exceptions import DeploymentNotStartedError
from swerex.runtime.abstract import IsAliveResponse


def test_smolny_config_defaults():
    cfg = SmolnyDeploymentConfig()
    assert cfg.type == "smolny"
    assert cfg.template == "ubuntu-microvm"
    assert cfg.port == 8000
    dep = get_deployment(cfg)
    assert isinstance(dep, SmolnyDeployment)


async def test_smolny_not_started_raises():
    dep = SmolnyDeployment(api_key="test-token")
    with pytest.raises(DeploymentNotStartedError):
        await dep.is_alive()
    with pytest.raises(DeploymentNotStartedError):
        _ = dep.runtime


async def test_smolny_lifecycle_and_checkpoints(monkeypatch):
    fake_client = MagicMock()
    fake_client.create_microvm.return_value = {"name": "swerex-test", "status": "running"}
    fake_client.exec_microvm.return_value = {"exit_code": 0, "stdout": "", "stderr": ""}
    fake_client.create_microvm_preview_link.return_value = {"url": "https://preview.smolny.tech/test"}
    fake_client.get_microvm.return_value = {"name": "swerex-test", "status": "running"}
    fake_client.snapshot_microvm.return_value = {"id": "snap-123"}
    fake_client.resume_microvm.return_value = {"status": "running"}

    dep = SmolnyDeployment(api_key="test-token", name="swerex-test")
    monkeypatch.setattr(dep, "_init_client", lambda: setattr(dep, "_client", fake_client))

    fake_runtime = MagicMock()
    fake_runtime.is_alive = AsyncMock(return_value=IsAliveResponse(is_alive=True))
    fake_runtime.close = AsyncMock()
    monkeypatch.setattr("swerex.deployment.smolny.RemoteRuntime", lambda **_: fake_runtime)

    await dep.start()
    assert (await dep.is_alive()).is_alive is True
    assert dep.checkpoint("clean")["id"] == "snap-123"
    assert dep.rollback("snap-123")["status"] == "running"

    await dep.stop()
    fake_client.delete_microvm.assert_called_once_with("swerex-test")
    fake_runtime.close.assert_awaited_once()
