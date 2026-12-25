import base64
import hashlib
import io
import json
import logging
import subprocess
from pathlib import Path
from typing import Any, NoReturn
from unittest.mock import AsyncMock, MagicMock

import pytest
import requests
from pydantic import TypeAdapter, ValidationError

from swerex.deployment.config import DeploymentConfig, RuncrateDeploymentConfig
from swerex.deployment.hooks.abstract import DeploymentHook
from swerex.deployment.runcrate import (
    RuncrateDeployment,
    _RuncrateAPIClient,
    _RuncrateAPIError,
    _ssh_public_key_fingerprint,
    normalize_gpu_type,
)
from swerex.exceptions import DeploymentNotStartedError, DeploymentStartupError
from swerex.runtime.abstract import IsAliveResponse

_SAMPLE_KEY_BLOB = base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00 " + b"A" * 32).decode("ascii")
_SAMPLE_PUBLIC_KEY = f"ssh-ed25519 {_SAMPLE_KEY_BLOB} swerex-test"
_SAMPLE_FINGERPRINT = "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(_SAMPLE_KEY_BLOB)).digest()).decode(
    "ascii"
).rstrip("=")


def _make_response(
    status_code: int,
    payload: Any = None,
    *,
    text: str | None = None,
    headers: dict[str, str] | None = None,
) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    if headers:
        resp.headers.update(headers)
    if payload is not None:
        resp._content = json.dumps(payload).encode("utf-8")
        resp.headers.setdefault("Content-Type", "application/json")
    elif text is not None:
        resp._content = text.encode("utf-8")
    else:
        resp._content = b""
    return resp


def _fail_unexpected(label: str, *parts: Any) -> NoReturn:
    pytest.fail(f"Unexpected {label}: " + " ".join(str(p) for p in parts))


class _RecordingHook(DeploymentHook):
    def __init__(self) -> None:
        self.steps: list[str] = []

    def on_custom_step(self, message: str) -> None:
        self.steps.append(message)


class _FakeTunnelProcess:
    def __init__(self, *, exit_code: int | None = None, stderr: bytes = b"") -> None:
        self._exit_code = exit_code
        self.stdout = io.BytesIO(b"")
        self.stderr = io.BytesIO(stderr)
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return self._exit_code

    def terminate(self) -> None:
        self.terminated = True
        self._exit_code = 0

    def kill(self) -> None:
        self.killed = True
        self._exit_code = -9

    def wait(self, timeout: float | None = None) -> int:
        return 0 if self._exit_code is None else self._exit_code


# --- Config & GPU Normalization Tests ---


def test_config_defaults_and_discriminator():
    cfg = RuncrateDeploymentConfig()
    assert cfg.type == "runcrate"
    assert cfg.image == "python:3.11"
    assert cfg.gpu_type is None
    assert cfg.gpu_count == 0
    assert cfg.template == "ubuntu-devbox"
    assert cfg.api_base_url == "https://www.runcrate.ai"
    assert cfg.ssh_user == "root"
    assert cfg.strict_host_key_checking == "accept-new"
    assert cfg.port == 8000
    assert cfg.local_port is None
    assert cfg.pass_gpus is True

    # Deserializes through the DeploymentConfig union using the type discriminator.
    parsed = TypeAdapter(DeploymentConfig).validate_python({"type": "runcrate", "gpu_type": "a100-80gb"})
    assert isinstance(parsed, RuncrateDeploymentConfig)
    assert parsed.gpu_type == "A100_80G"
    assert parsed.gpu_count == 1


def test_config_forbids_extra_fields():
    with pytest.raises(ValidationError):
        RuncrateDeploymentConfig(unknown_option="nope")


def test_config_hides_api_key_in_repr_but_preserves_in_from_config():
    secret = "rc_live_super_secret_token_987654"
    cfg = RuncrateDeploymentConfig(api_key=secret)
    assert secret not in repr(cfg)
    assert secret not in str(cfg)
    deployment = RuncrateDeployment.from_config(cfg)
    assert deployment._config.api_key == secret


@pytest.mark.parametrize("invalid_count", [-1, 3, 5, 6, 7, 16])
def test_config_rejects_invalid_gpu_counts(invalid_count: int):
    with pytest.raises(ValidationError):
        RuncrateDeploymentConfig(gpu_count=invalid_count)


@pytest.mark.parametrize("valid_count", [0, 1, 2, 4, 8])
def test_config_accepts_valid_gpu_counts(valid_count: int):
    cfg = RuncrateDeploymentConfig(gpu_count=valid_count)
    assert cfg.gpu_count == valid_count


def test_config_gpu_type_and_count_cross_validation():
    # Non-CPU gpu_type auto-defaults gpu_count to 1 when gpu_count is omitted.
    auto_gpu = RuncrateDeploymentConfig(gpu_type="h100")
    assert auto_gpu.gpu_type == "H100"
    assert auto_gpu.gpu_count == 1

    # Explicit gpu_count=0 with non-CPU gpu_type is rejected.
    with pytest.raises(ValidationError, match="gpu_count cannot be 0"):
        RuncrateDeploymentConfig(gpu_type="H100", gpu_count=0)

    # CPU with gpu_count=0 succeeds; CPU with gpu_count>0 is rejected.
    cpu_cfg = RuncrateDeploymentConfig(gpu_type="cpu")
    assert cpu_cfg.gpu_type == "CPU"
    assert cpu_cfg.gpu_count == 0
    with pytest.raises(ValidationError, match="gpu_count must be 0"):
        RuncrateDeploymentConfig(gpu_type="CPU", gpu_count=1)


def test_config_ssh_key_pair_validation_and_urls():
    with pytest.raises(ValidationError, match="ssh_key_id and ssh_private_key_path"):
        RuncrateDeploymentConfig(ssh_key_id="key-1")
    with pytest.raises(ValidationError, match="ssh_key_id and ssh_private_key_path"):
        RuncrateDeploymentConfig(ssh_private_key_path="/tmp/id_ed25519")

    valid_ssh = RuncrateDeploymentConfig(ssh_key_id="key-1", ssh_private_key_path="/tmp/id_ed25519")
    assert valid_ssh.ssh_key_id == "key-1"

    with pytest.raises(ValidationError, match="api_base_url"):
        RuncrateDeploymentConfig(api_base_url="ftp://www.runcrate.ai")

    trimmed = RuncrateDeploymentConfig(api_base_url="https://api.example.com/")
    assert trimmed.api_base_url == "https://api.example.com"

    with pytest.raises(ValidationError, match="image"):
        RuncrateDeploymentConfig(image="   ")
    assert RuncrateDeploymentConfig(image=None).image is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("B300", "B300"),
        ("b200", "B200"),
        ("H200", "H200"),
        ("h200 nvl", "H200_nvl"),
        ("H200-NVL", "H200_nvl"),
        ("NVIDIA H100 SXM", "H100"),
        ("gh200", "GH200"),
        ("a100-80gb", "A100_80G"),
        ("A100_80G", "A100_80G"),
        ("a100", "A100"),
        ("l40s", "L40S"),
        ("l40", "L40"),
        ("rtx-pro-6000", "RTXPro6000"),
        ("RTX 6000 Ada", "RTX6000Ada"),
        ("NVIDIA GeForce RTX 5090", "RTX5090"),
        ("rtx 4090", "RTX4090"),
        ("a40", "A40"),
        ("RTX A6000", "A6000"),
        ("a10", "A10"),
        ("rtx-a4000", "A4000"),
        ("Tesla V100", "V100"),
        ("v100 32gb", "V100_32G"),
        ("AMD Instinct MI355X", "MI355X"),
        ("mi350x", "MI350X"),
        ("amd mi300x", "MI300X"),
        ("MI250X", "MI250X"),
        ("mi210", "MI210"),
        ("cpu", "CPU"),
        ("FutureGPU_X1", "FutureGPU_X1"),
        ("   ", None),
        (None, None),
    ],
)
def test_normalize_gpu_type(raw: str | None, expected: str | None):
    assert normalize_gpu_type(raw) == expected


# --- API Client Tests ---


async def test_api_client_rejects_redirects_and_quotes_path_ids(monkeypatch: pytest.MonkeyPatch):
    client = _RuncrateAPIClient(api_key="rc_key", base_url="https://www.runcrate.ai")
    calls: list[dict[str, Any]] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> requests.Response:
        calls.append({"method": method, "url": url, **kwargs})
        if url.endswith("/redirect"):
            return _make_response(302, headers={"Location": "https://evil.example"})
        return _make_response(204)

    monkeypatch.setattr(client._session, "request", fake_request)

    with pytest.raises(_RuncrateAPIError) as exc_info:
        await client._request("GET", "/redirect")
    assert exc_info.value.status_code == 302
    assert exc_info.value.outcome_unknown is False
    assert calls[0]["allow_redirects"] is False

    await client.delete_ssh_key("key/with?special#chars")
    assert calls[1]["url"] == "https://www.runcrate.ai/api/v1/ssh-keys/key%2Fwith%3Fspecial%23chars"
    assert calls[1]["allow_redirects"] is False
    await client.close()


async def test_api_client_list_types_query_params(monkeypatch: pytest.MonkeyPatch):
    client = _RuncrateAPIClient(api_key="rc_key")
    recorded: list[dict[str, Any]] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> requests.Response:
        recorded.append({"method": method, "url": url, "params": kwargs.get("params")})
        return _make_response(200, {"data": []})

    monkeypatch.setattr(client._session, "request", fake_request)

    # CPU / global omits gpu_count and region
    await client.list_instance_types(gpu_type=None, gpu_count=0, region="global")
    assert recorded[0]["params"] is None

    # GPU + region + community/spot flags
    await client.list_instance_types(
        gpu_type="a100-80gb",
        gpu_count=2,
        region="us-east",
        include_community=True,
        include_spot=True,
    )
    assert recorded[1]["params"] == {
        "gpu_type": "A100_80G",
        "gpu_count": "2",
        "region": "us-east",
        "include_community": "true",
        "include_spot": "true",
    }
    await client.close()


async def test_api_client_ssh_key_409_reuses_matching_fingerprint(monkeypatch: pytest.MonkeyPatch):
    client = _RuncrateAPIClient(api_key="rc_key")

    def fake_request(method: str, url: str, **kwargs: Any) -> requests.Response:
        if method == "POST" and url.endswith("/api/v1/ssh-keys"):
            return _make_response(409, {"error": {"code": "conflict", "message": "already exists"}})
        if method == "GET" and url.endswith("/api/v1/ssh-keys"):
            return _make_response(
                200,
                {
                    "data": [
                        {"id": "other-key", "fingerprint": "SHA256:different"},
                        {"id": "matched-key", "fingerprint": _SAMPLE_FINGERPRINT},
                    ]
                },
            )
        _fail_unexpected("call", method, url)

    monkeypatch.setattr(client._session, "request", fake_request)

    assert _ssh_public_key_fingerprint(_SAMPLE_PUBLIC_KEY) == _SAMPLE_FINGERPRINT
    key_id, created_by_us = await client.create_ssh_key(name="swerex-test", public_key=_SAMPLE_PUBLIC_KEY)
    assert key_id == "matched-key"
    assert created_by_us is False
    await client.close()


async def test_api_client_ssh_key_409_without_matching_fingerprint_raises(monkeypatch: pytest.MonkeyPatch):
    client = _RuncrateAPIClient(api_key="rc_key")

    def fake_request(method: str, url: str, **kwargs: Any) -> requests.Response:
        if method == "POST" and url.endswith("/api/v1/ssh-keys"):
            return _make_response(409, {"error": {"code": "conflict", "message": "duplicate name"}})
        if method == "GET" and url.endswith("/api/v1/ssh-keys"):
            return _make_response(200, {"data": [{"id": "other-key", "fingerprint": "SHA256:different"}]})
        _fail_unexpected("call", method, url)

    monkeypatch.setattr(client._session, "request", fake_request)

    with pytest.raises(_RuncrateAPIError, match="no existing key matched fingerprint") as exc_info:
        await client.create_ssh_key(name="swerex-test", public_key=_SAMPLE_PUBLIC_KEY)
    assert exc_info.value.status_code == 409
    await client.close()


@pytest.mark.parametrize(
    "failure",
    [
        requests.Timeout("read timed out"),
        requests.ConnectionError("connection reset"),
        _make_response(502, text="<html>Bad Gateway</html>"),
        _make_response(504, text=""),
    ],
)
async def test_api_client_create_instance_recovers_on_ambiguous_failure(
    monkeypatch: pytest.MonkeyPatch,
    failure: requests.Response | Exception,
):
    client = _RuncrateAPIClient(api_key="rc_key")
    seen_urls: list[tuple[str, str, Any]] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> requests.Response:
        seen_urls.append((method, url, kwargs.get("params")))
        if method == "POST" and url.endswith("/api/v1/instances"):
            if isinstance(failure, Exception):
                raise failure
            return failure
        if method == "GET" and url.endswith("/api/v1/instances"):
            return _make_response(
                200,
                {
                    "data": [
                        {"id": "inst-other", "name": "swerex-abc123-extra", "status": "running"},
                        {"id": "inst-recovered", "name": "swerex-abc123", "status": "starting"},
                    ]
                },
            )
        _fail_unexpected("call", method, url)

    monkeypatch.setattr(client._session, "request", fake_request)

    result = await client.create_instance(
        name="swerex-abc123",
        instance_type_id="vm-h100-1",
        ssh_key_id="key-1",
        expected_hourly_rate=2.45,
        region="global",
    )
    assert result["id"] == "inst-recovered"
    assert seen_urls[1] == ("GET", "https://www.runcrate.ai/api/v1/instances", {"search": "swerex-abc123"})
    await client.close()


async def test_api_client_create_instance_unmatched_recovery_reraises(monkeypatch: pytest.MonkeyPatch):
    client = _RuncrateAPIClient(api_key="rc_key")

    def fake_request(method: str, url: str, **kwargs: Any) -> requests.Response:
        if method == "POST" and url.endswith("/api/v1/instances"):
            msg = "gateway timeout"
            raise requests.Timeout(msg)
        if method == "GET" and url.endswith("/api/v1/instances"):
            return _make_response(200, {"data": []})
        _fail_unexpected("call", method, url)

    monkeypatch.setattr(client._session, "request", fake_request)

    with pytest.raises(_RuncrateAPIError) as exc_info:
        await client.create_instance(
            name="swerex-missing",
            instance_type_id="vm-h100-1",
            ssh_key_id="key-1",
        )
    assert exc_info.value.outcome_unknown is True
    await client.close()


async def test_api_client_create_instance_structured_502_does_not_recover(monkeypatch: pytest.MonkeyPatch):
    client = _RuncrateAPIClient(api_key="rc_key")
    call_count = 0

    def fake_request(method: str, url: str, **kwargs: Any) -> requests.Response:
        nonlocal call_count
        call_count += 1
        return _make_response(
            502,
            {"error": {"code": "launch_refused", "message": "Launch refused by provider"}},
        )

    monkeypatch.setattr(client._session, "request", fake_request)

    with pytest.raises(_RuncrateAPIError) as exc_info:
        await client.create_instance(
            name="swerex-deterministic",
            instance_type_id="vm-h100-1",
            ssh_key_id="key-1",
        )
    assert exc_info.value.status_code == 502
    assert exc_info.value.code == "launch_refused"
    assert exc_info.value.outcome_unknown is False
    assert call_count == 1
    await client.close()


# --- Offer Selection & Command Builder Tests ---


def test_select_offer_filters_vm_only_and_picks_cheapest():
    offers = [
        {
            "id": "cheap-container",
            "gpu_type": "H100",
            "gpu_count": 1,
            "cpu_cores": 16,
            "memory_gb": 128,
            "storage_gb": 500,
            "deployment_type": "container",
            "term_only": False,
            "port_mapped": False,
            "hourly_rate": 1.0,
        },
        {
            "id": "cheap-term-only",
            "gpu_type": "H100",
            "gpu_count": 1,
            "cpu_cores": 16,
            "memory_gb": 128,
            "storage_gb": 500,
            "deployment_type": "vm",
            "term_only": True,
            "port_mapped": False,
            "hourly_rate": 1.1,
        },
        {
            "id": "cheap-port-mapped",
            "gpu_type": "H100",
            "gpu_count": 1,
            "cpu_cores": 16,
            "memory_gb": 128,
            "storage_gb": 500,
            "deployment_type": "vm",
            "term_only": False,
            "port_mapped": True,
            "hourly_rate": 1.2,
        },
        {
            "id": "vm-small-ram",
            "gpu_type": "H100",
            "gpu_count": 1,
            "cpu_cores": 16,
            "memory_gb": 32,
            "storage_gb": 500,
            "deployment_type": "vm",
            "term_only": False,
            "port_mapped": False,
            "hourly_rate": 1.5,
        },
        {
            "id": "vm-expensive",
            "gpu_type": "H100",
            "gpu_count": 1,
            "cpu_cores": 16,
            "memory_gb": 128,
            "storage_gb": 500,
            "deployment_type": "vm",
            "term_only": False,
            "port_mapped": False,
            "hourly_rate": 3.5,
        },
        {
            "id": "vm-cheapest-eligible",
            "gpu_type": "H100",
            "gpu_count": 1,
            "cpu_cores": 16,
            "memory_gb": 128,
            "storage_gb": 500,
            "deployment_type": "vm",
            "term_only": False,
            "port_mapped": False,
            "hourly_rate": 2.4,
        },
    ]

    dep = RuncrateDeployment(gpu_type="h100", cpu_cores=8, memory_gb=64, storage_gb=200)
    picked = dep._select_offer(offers)
    assert picked["id"] == "vm-cheapest-eligible"


def test_select_offer_explicit_instance_type_rejects_ineligible():
    offers = [
        {
            "id": "mapped-vm",
            "gpu_type": "CPU",
            "gpu_count": 0,
            "deployment_type": "vm",
            "term_only": False,
            "port_mapped": True,
            "hourly_rate": 0.2,
        }
    ]
    dep = RuncrateDeployment(instance_type_id="mapped-vm")
    with pytest.raises(DeploymentStartupError, match="not an eligible direct-SSH"):
        dep._select_offer(offers)


def test_build_remote_start_commands_container_and_bare_vm():
    token = "tok_secret_xyz"

    # CPU Docker container
    cpu_dep = RuncrateDeployment(image="python:3.11", port=8000, docker_args=["--shm-size=2g"])
    cpu_dep._container_name = "swerex-c1"
    cpu_cmd = cpu_dep._build_remote_start_cmd(token=token, gpu_type="CPU", gpu_count=0)
    assert "docker run -d --rm -p 127.0.0.1:8000:8000" in cpu_cmd
    assert "--shm-size=2g" in cpu_cmd
    assert "--gpus" not in cpu_cmd
    assert "/dev/kfd" not in cpu_cmd
    assert "--host 0.0.0.0 --port 8000 --auth-token tok_secret_xyz" in cpu_cmd
    assert "pipx run --spec swe-rex swerex-remote" in cpu_cmd

    # NVIDIA GPU Docker container
    nv_dep = RuncrateDeployment(image="pytorch/pytorch:latest", gpu_type="H100", port=8123)
    nv_dep._container_name = "swerex-nv1"
    nv_cmd = nv_dep._build_remote_start_cmd(token=token, gpu_type="H100", gpu_count=1)
    assert "-p 127.0.0.1:8123:8123 --gpus all" in nv_cmd
    assert "/dev/kfd" not in nv_cmd

    # AMD ROCm GPU Docker container
    amd_dep = RuncrateDeployment(image="rocm/pytorch:latest", gpu_type="MI300X")
    amd_dep._container_name = "swerex-amd1"
    amd_cmd = amd_dep._build_remote_start_cmd(token=token, gpu_type="MI300X", gpu_count=1)
    assert "--device /dev/kfd --device /dev/dri" in amd_cmd
    assert "--gpus" not in amd_cmd

    # pass_gpus=False omits GPU flags
    no_gpu_dep = RuncrateDeployment(image="python:3.11", gpu_type="H100", pass_gpus=False)
    no_gpu_dep._container_name = "swerex-nogpu"
    no_gpu_cmd = no_gpu_dep._build_remote_start_cmd(token=token, gpu_type="H100", gpu_count=1)
    assert "--gpus" not in no_gpu_cmd
    assert "/dev/kfd" not in no_gpu_cmd

    # Bare VM mode (image=None) binds strictly to 127.0.0.1
    bare_dep = RuncrateDeployment(image=None, port=8050)
    bare_cmd = bare_dep._build_remote_start_cmd(token=token, gpu_type="CPU", gpu_count=0)
    assert bare_cmd.startswith("nohup /bin/sh -c ")
    assert "--host 127.0.0.1 --port 8050 --auth-token tok_secret_xyz" in bare_cmd
    assert "docker run" not in bare_cmd


# --- Deployment Lifecycle, Tunnel, and Cleanup Tests ---


async def test_deployment_not_started_and_missing_api_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("RUNCRATE_API_KEY", raising=False)
    dep = RuncrateDeployment()
    with pytest.raises(DeploymentNotStartedError):
        _ = dep.runtime
    with pytest.raises(DeploymentNotStartedError):
        await dep.is_alive()
    with pytest.raises(DeploymentStartupError, match="RUNCRATE_API_KEY"):
        await dep.start()
    # stop() before start() is a clean no-op
    await dep.stop()


def test_api_base_url_env_fallback_and_explicit_override(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("RUNCRATE_API_BASE_URL", "https://env.runcrate.ai/")
    env_dep = RuncrateDeployment(api_key="rc_key")
    assert env_dep._resolve_api_base_url() == "https://env.runcrate.ai"

    explicit_dep = RuncrateDeployment(api_key="rc_key", api_base_url="https://custom.runcrate.ai/")
    assert explicit_dep._resolve_api_base_url() == "https://custom.runcrate.ai"


async def test_full_lifecycle_start_alive_stop_ephemeral_key(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("RUNCRATE_API_KEY", "rc_env_key")
    monkeypatch.setenv("RUNCRATE_API_BASE_URL", "https://staging.runcrate.ai/")

    api_calls: list[tuple[str, str, dict[str, Any] | None]] = []
    status_polls = 0
    ssh_commands: list[list[str]] = []
    tunnel_cmds: list[list[str]] = []
    fake_tunnel = _FakeTunnelProcess()
    created_runtime_kwargs: dict[str, Any] = {}

    def fake_session_request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        nonlocal status_polls
        api_calls.append((method, url, kwargs.get("json")))
        if method == "GET" and url == "https://staging.runcrate.ai/api/v1/instances/types":
            return _make_response(
                200,
                {
                    "data": [
                        {
                            "id": "vm-cpu-small",
                            "gpu_type": "CPU",
                            "gpu_count": 0,
                            "cpu_cores": 4,
                            "memory_gb": 16,
                            "storage_gb": 100,
                            "deployment_type": "vm",
                            "term_only": False,
                            "port_mapped": False,
                            "hourly_rate": 0.15,
                        }
                    ]
                },
            )
        if method == "POST" and url == "https://staging.runcrate.ai/api/v1/ssh-keys":
            return _make_response(201, {"data": {"id": "ssh-ephemeral-1", "fingerprint": _SAMPLE_FINGERPRINT}})
        if method == "POST" and url == "https://staging.runcrate.ai/api/v1/instances":
            return _make_response(
                201, {"data": {"id": "inst-123", "name": kwargs["json"]["name"], "status": "starting"}}
            )
        if method == "GET" and url == "https://staging.runcrate.ai/api/v1/instances/inst-123/status":
            status_polls += 1
            status = "starting" if status_polls == 1 else "running"
            return _make_response(200, {"data": {"id": "inst-123", "status": status, "ip": "203.0.113.10"}})
        if method == "GET" and url == "https://staging.runcrate.ai/api/v1/instances/inst-123":
            return _make_response(
                200,
                {
                    "data": {
                        "id": "inst-123",
                        "status": "running",
                        "ip": "203.0.113.10",
                        "ssh_host": "203.0.113.10",
                        "ssh_port": 2222,
                        "gpu_type": "CPU",
                        "gpu_count": 0,
                    }
                },
            )
        if method == "DELETE" and url == "https://staging.runcrate.ai/api/v1/instances/inst-123":
            return _make_response(204)
        if method == "DELETE" and url == "https://staging.runcrate.ai/api/v1/ssh-keys/ssh-ephemeral-1":
            return _make_response(204)
        _fail_unexpected("HTTP call", method, url)

    def fake_subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "ssh-keygen":
            key_path = Path(cmd[cmd.index("-f") + 1])
            key_path.write_text("PRIVATE KEY", encoding="utf-8")
            key_path.with_suffix(".pub").write_text(_SAMPLE_PUBLIC_KEY + "\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "ssh":
            ssh_commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")
        _fail_unexpected("subprocess.run", cmd)

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeTunnelProcess:
        tunnel_cmds.append(cmd)
        return fake_tunnel

    fake_runtime = MagicMock()
    fake_runtime.is_alive = AsyncMock(return_value=IsAliveResponse(is_alive=True))
    fake_runtime.close = AsyncMock()

    def fake_remote_runtime(**kwargs: Any) -> MagicMock:
        created_runtime_kwargs.update(kwargs)
        return fake_runtime

    monkeypatch.setattr(requests.Session, "request", fake_session_request)
    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr("swerex.deployment.runcrate.find_free_port", lambda: 45123)
    monkeypatch.setattr("swerex.deployment.runcrate.RemoteRuntime", fake_remote_runtime)

    dep = RuncrateDeployment(image="python:3.11", max_runtime_minutes=30)
    dep._poll_interval = 0.0
    dep._ssh_poll_interval = 0.0
    hook = _RecordingHook()
    dep.add_hook(hook)

    await dep.start()
    # Duplicate start() is a no-op.
    await dep.start()

    temp_dir = dep._temp_dir
    assert temp_dir is not None and temp_dir.is_dir()
    assert (temp_dir.stat().st_mode & 0o777) == 0o700
    assert dep.instance_id == "inst-123"
    assert dep.container_name is not None
    assert dep.runtime is fake_runtime

    # Verify auth token was passed to RemoteRuntime and NEVER logged
    auth_token = created_runtime_kwargs["auth_token"]
    assert created_runtime_kwargs["host"] == "http://127.0.0.1"
    assert created_runtime_kwargs["port"] == 45123
    assert auth_token not in caplog.text

    # Verify SSH tunnel arguments
    assert len(tunnel_cmds) == 1
    assert "-N" in tunnel_cmds[0]
    assert "ExitOnForwardFailure=yes" in tunnel_cmds[0]
    assert "127.0.0.1:45123:127.0.0.1:8000" in tunnel_cmds[0]
    assert tunnel_cmds[0][-4:] == ["-l", "root", "--", "203.0.113.10"]
    assert "-p" in tunnel_cmds[0] and "2222" in tunnel_cmds[0]

    # Verify SSH commands used BatchMode + dedicated UserKnownHostsFile
    assert any("BatchMode=yes" in arg for arg in ssh_commands[0])
    assert any(arg.startswith(f"UserKnownHostsFile={temp_dir}") for arg in ssh_commands[0])

    # Verify hooks fired
    assert "Creating Runcrate instance" in hook.steps
    assert "Opening SSH tunnel" in hook.steps
    assert "Starting runtime" in hook.steps

    # Verify POST /instances body
    create_calls = [c for c in api_calls if c[0] == "POST" and c[1].endswith("/api/v1/instances")]
    assert len(create_calls) == 1
    create_body = create_calls[0][2]
    assert create_body is not None
    assert create_body["instance_type_id"] == "vm-cpu-small"
    assert create_body["ssh_key_id"] == "ssh-ephemeral-1"
    assert create_body["expected_hourly_rate"] == 0.15
    assert create_body["template"] == "ubuntu-devbox"
    assert create_body["max_runtime_minutes"] == 30
    assert "region" not in create_body

    # Alive check delegates to runtime while tunnel is alive
    alive = await dep.is_alive(timeout=5.0)
    assert bool(alive) is True

    # Tunnel death detection reads stderr from the file (never an unread PIPE)
    assert dep._tunnel_stderr_path is not None
    dep._tunnel_stderr_path.write_bytes(b"port forwarding failed\n")
    fake_tunnel._exit_code = 255
    with pytest.raises(RuntimeError, match="SSH tunnel process terminated unexpectedly.*port forwarding failed"):
        await dep.is_alive()

    # Stop cleans up runtime, tunnel, VM, ephemeral SSH key, and temp dir
    await dep.stop()
    fake_runtime.close.assert_awaited_once()
    assert ("DELETE", "https://staging.runcrate.ai/api/v1/instances/inst-123", None) in api_calls
    assert ("DELETE", "https://staging.runcrate.ai/api/v1/ssh-keys/ssh-ephemeral-1", None) in api_calls
    assert not temp_dir.exists()
    assert dep.instance_id is None


async def test_bare_vm_user_key_and_ip_port_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    user_key = tmp_path / "id_ed25519"
    user_key.write_text("USER PRIVATE KEY", encoding="utf-8")

    deleted_urls: list[str] = []
    ssh_commands: list[list[str]] = []
    tunnel_cmds: list[list[str]] = []
    fake_tunnel = _FakeTunnelProcess()

    def fake_session_request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        if method == "GET" and url.endswith("/api/v1/instances/types"):
            return _make_response(
                200,
                {
                    "data": [
                        {
                            "id": "vm-bare-1",
                            "gpu_type": "CPU",
                            "gpu_count": 0,
                            "deployment_type": "vm",
                            "term_only": False,
                            "port_mapped": False,
                            "hourly_rate": 0.12,
                        }
                    ]
                },
            )
        if method == "POST" and url.endswith("/api/v1/instances"):
            return _make_response(201, {"data": {"id": "inst-bare", "status": "starting"}})
        if method == "GET" and url.endswith("/api/v1/instances/inst-bare/status"):
            return _make_response(200, {"data": {"id": "inst-bare", "status": "running", "ip": "198.51.100.20"}})
        if method == "GET" and url.endswith("/api/v1/instances/inst-bare"):
            # ssh_host and ssh_port omitted -> must fall back to ip and port 22
            return _make_response(
                200,
                {
                    "data": {
                        "id": "inst-bare",
                        "status": "running",
                        "ip": "198.51.100.20",
                        "ssh_host": None,
                        "ssh_port": None,
                        "gpu_type": "CPU",
                        "gpu_count": 0,
                    }
                },
            )
        if method == "DELETE":
            deleted_urls.append(url)
            return _make_response(204)
        _fail_unexpected("HTTP call", method, url)

    def fake_subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "ssh":
            ssh_commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        _fail_unexpected("subprocess.run", cmd)

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeTunnelProcess:
        tunnel_cmds.append(cmd)
        return fake_tunnel

    fake_runtime = MagicMock()
    fake_runtime.is_alive = AsyncMock(return_value=IsAliveResponse(is_alive=True))
    fake_runtime.close = AsyncMock()

    monkeypatch.setattr(requests.Session, "request", fake_session_request)
    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr("swerex.deployment.runcrate.RemoteRuntime", lambda **_: fake_runtime)

    dep = RuncrateDeployment(
        api_key="rc_key",
        image=None,
        local_port=49000,
        ssh_key_id="user-key-1",
        ssh_private_key_path=str(user_key),
    )
    dep._poll_interval = 0.0
    dep._ssh_poll_interval = 0.0

    await dep.start()
    assert dep.container_name is None
    assert tunnel_cmds[0][-4:] == ["-l", "root", "--", "198.51.100.20"]
    assert tunnel_cmds[0][tunnel_cmds[0].index("-p") + 1] == "22"
    assert tunnel_cmds[0][tunnel_cmds[0].index("-i") + 1] == str(user_key)
    assert "127.0.0.1:49000:127.0.0.1:8000" in tunnel_cmds[0]
    assert any("--host 127.0.0.1 --port 8000" in cmd[-1] for cmd in ssh_commands)

    await dep.stop()
    # User-supplied SSH key is NEVER deleted.
    assert deleted_urls == ["https://www.runcrate.ai/api/v1/instances/inst-bare"]


@pytest.mark.parametrize("delete_status", [204, 404, 202])
async def test_stop_accepts_204_404_202_and_preserves_reused_or_user_keys(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    delete_status: int,
):
    deleted_ssh_keys: list[str] = []
    deleted_instances: list[str] = []

    def fake_request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        if method == "DELETE" and "/api/v1/instances/" in url:
            deleted_instances.append(url)
            if delete_status == 202:
                return _make_response(
                    202,
                    {"data": {"id": "inst-1", "ended": False, "ends_at": "2026-12-25T10:00:00Z"}},
                )
            return _make_response(delete_status)
        if method == "DELETE" and "/api/v1/ssh-keys/" in url:
            deleted_ssh_keys.append(url)
            return _make_response(204)
        _fail_unexpected("HTTP call", method, url)

    monkeypatch.setattr(requests.Session, "request", fake_request)

    user_key = tmp_path / "user_id_ed25519"
    user_key.write_text("USER KEY", encoding="utf-8")

    dep = RuncrateDeployment(
        api_key="rc_key",
        ssh_key_id="user-key-99",
        ssh_private_key_path=str(user_key),
    )
    dep._client = _RuncrateAPIClient(api_key="rc_key")
    dep._instance_id = "inst-1"
    dep._created_ssh_key_id = None  # user-owned or 409-reused key must never be deleted
    dep._tunnel_process = _FakeTunnelProcess()  # type: ignore[assignment]

    await dep.stop()

    assert len(deleted_instances) == 1
    assert deleted_ssh_keys == []
    assert dep.instance_id is None


@pytest.mark.parametrize("terminal_state", ["error", "terminated"])
async def test_terminal_status_fails_fast_and_cleans_up_vm_and_key(
    monkeypatch: pytest.MonkeyPatch,
    terminal_state: str,
):
    deleted_urls: list[str] = []

    def fake_session_request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        if method == "GET" and url.endswith("/api/v1/instances/types"):
            return _make_response(
                200,
                {
                    "data": [
                        {
                            "id": "vm-1",
                            "gpu_type": "CPU",
                            "gpu_count": 0,
                            "deployment_type": "vm",
                            "term_only": False,
                            "port_mapped": False,
                            "hourly_rate": 0.1,
                        }
                    ]
                },
            )
        if method == "POST" and url.endswith("/api/v1/ssh-keys"):
            return _make_response(201, {"data": {"id": "key-ephemeral-cleanup"}})
        if method == "POST" and url.endswith("/api/v1/instances"):
            return _make_response(201, {"data": {"id": "inst-fail", "status": "starting"}})
        if method == "GET" and url.endswith("/api/v1/instances/inst-fail/status"):
            return _make_response(200, {"data": {"id": "inst-fail", "status": terminal_state, "ip": None}})
        if method == "DELETE":
            deleted_urls.append(url)
            return _make_response(204)
        _fail_unexpected("HTTP call", method, url)

    def fake_subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "ssh-keygen":
            key_path = Path(cmd[cmd.index("-f") + 1])
            key_path.write_text("PRIVATE KEY", encoding="utf-8")
            key_path.with_suffix(".pub").write_text(_SAMPLE_PUBLIC_KEY + "\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        _fail_unexpected("subprocess.run", cmd)

    monkeypatch.setattr(requests.Session, "request", fake_session_request)
    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)

    dep = RuncrateDeployment(api_key="rc_key")
    dep._poll_interval = 0.0

    with pytest.raises(DeploymentStartupError, match=f"terminal state '{terminal_state}'"):
        await dep.start()

    assert any(url.endswith("/api/v1/instances/inst-fail") for url in deleted_urls)
    assert any(url.endswith("/api/v1/ssh-keys/key-ephemeral-cleanup") for url in deleted_urls)
    assert dep.instance_id is None
    assert dep._temp_dir is None


async def test_mid_startup_docker_failure_cleans_up_vm_and_reused_key_untouched(monkeypatch: pytest.MonkeyPatch):
    deleted_urls: list[str] = []

    def fake_session_request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        if method == "GET" and url.endswith("/api/v1/instances/types"):
            return _make_response(
                200,
                {
                    "data": [
                        {
                            "id": "vm-gpu-1",
                            "gpu_type": "H100",
                            "gpu_count": 1,
                            "deployment_type": "vm",
                            "term_only": False,
                            "port_mapped": False,
                            "hourly_rate": 2.5,
                        }
                    ]
                },
            )
        if method == "POST" and url.endswith("/api/v1/ssh-keys"):
            return _make_response(409, {"error": {"code": "conflict", "message": "duplicate"}})
        if method == "GET" and url.endswith("/api/v1/ssh-keys"):
            return _make_response(200, {"data": [{"id": "existing-key-42", "fingerprint": _SAMPLE_FINGERPRINT}]})
        if method == "POST" and url.endswith("/api/v1/instances"):
            return _make_response(201, {"data": {"id": "inst-midfail", "status": "starting"}})
        if method == "GET" and url.endswith("/api/v1/instances/inst-midfail/status"):
            return _make_response(200, {"data": {"id": "inst-midfail", "status": "running", "ip": "198.51.100.7"}})
        if method == "GET" and url.endswith("/api/v1/instances/inst-midfail"):
            return _make_response(
                200,
                {
                    "data": {
                        "id": "inst-midfail",
                        "status": "running",
                        "ip": "198.51.100.7",
                        "gpu_type": "H100",
                        "gpu_count": 1,
                    }
                },
            )
        if method == "DELETE":
            deleted_urls.append(url)
            return _make_response(204)
        _fail_unexpected("HTTP call", method, url)

    def fake_subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "ssh-keygen":
            key_path = Path(cmd[cmd.index("-f") + 1])
            key_path.write_text("PRIVATE KEY", encoding="utf-8")
            key_path.with_suffix(".pub").write_text(_SAMPLE_PUBLIC_KEY + "\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "ssh":
            remote = cmd[-1]
            if remote == "true":
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 125, stdout="", stderr="docker: image not found")
        _fail_unexpected("subprocess.run", cmd)

    monkeypatch.setattr(requests.Session, "request", fake_session_request)
    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)

    dep = RuncrateDeployment(api_key="rc_key", gpu_type="H100", image="nonexistent:tag")
    dep._poll_interval = 0.0
    dep._ssh_poll_interval = 0.0

    with pytest.raises(DeploymentStartupError, match="Failed to start swerex-remote"):
        await dep.start()

    # VM was terminated, while 409-reused SSH key was NOT deleted.
    assert deleted_urls == ["https://www.runcrate.ai/api/v1/instances/inst-midfail"]
    assert dep.instance_id is None
    assert dep._temp_dir is None


async def test_wait_until_alive_timeout_triggers_full_cleanup(monkeypatch: pytest.MonkeyPatch):
    deleted_urls: list[str] = []
    fake_tunnel = _FakeTunnelProcess()

    def fake_session_request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        if method == "GET" and url.endswith("/api/v1/instances/types"):
            return _make_response(
                200,
                {
                    "data": [
                        {
                            "id": "vm-timeout",
                            "gpu_type": "CPU",
                            "gpu_count": 0,
                            "deployment_type": "vm",
                            "term_only": False,
                            "port_mapped": False,
                            "hourly_rate": 0.1,
                        }
                    ]
                },
            )
        if method == "POST" and url.endswith("/api/v1/ssh-keys"):
            return _make_response(201, {"data": {"id": "key-timeout"}})
        if method == "POST" and url.endswith("/api/v1/instances"):
            return _make_response(201, {"data": {"id": "inst-timeout", "status": "starting"}})
        if method == "GET" and url.endswith("/api/v1/instances/inst-timeout/status"):
            return _make_response(200, {"data": {"id": "inst-timeout", "status": "running", "ip": "198.51.100.9"}})
        if method == "GET" and url.endswith("/api/v1/instances/inst-timeout"):
            return _make_response(200, {"data": {"id": "inst-timeout", "status": "running", "ip": "198.51.100.9"}})
        if method == "DELETE":
            deleted_urls.append(url)
            return _make_response(204)
        _fail_unexpected("HTTP call", method, url)

    def fake_subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "ssh-keygen":
            key_path = Path(cmd[cmd.index("-f") + 1])
            key_path.write_text("PRIVATE KEY", encoding="utf-8")
            key_path.with_suffix(".pub").write_text(_SAMPLE_PUBLIC_KEY + "\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "ssh":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        _fail_unexpected("subprocess.run", cmd)

    fake_runtime = MagicMock()
    fake_runtime.is_alive = AsyncMock(return_value=IsAliveResponse(is_alive=False, message="refused"))
    fake_runtime.close = AsyncMock(side_effect=RuntimeError("tunnel closed"))

    async def fake_wait_until_alive(*args: Any, **kwargs: Any) -> None:
        msg = "Runtime did not start within timeout"
        raise TimeoutError(msg)

    monkeypatch.setattr(requests.Session, "request", fake_session_request)
    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(subprocess, "Popen", lambda *_, **__: fake_tunnel)
    monkeypatch.setattr("swerex.deployment.runcrate.find_free_port", lambda: 45999)
    monkeypatch.setattr("swerex.deployment.runcrate.RemoteRuntime", lambda **_: fake_runtime)
    monkeypatch.setattr("swerex.deployment.runcrate._wait_until_alive", fake_wait_until_alive)

    dep = RuncrateDeployment(api_key="rc_key")
    dep._poll_interval = 0.0
    dep._ssh_poll_interval = 0.0

    with pytest.raises(TimeoutError, match="Runtime did not start"):
        await dep.start()

    assert fake_tunnel.terminated is True
    assert "https://www.runcrate.ai/api/v1/instances/inst-timeout" in deleted_urls
    assert "https://www.runcrate.ai/api/v1/ssh-keys/key-timeout" in deleted_urls
    assert dep.instance_id is None
    assert dep._temp_dir is None


def test_config_rejects_ssh_user_injection_blank_fields_and_unsafe_docker_args():
    # Reject invalid / option-like ssh_user values
    for bad_user in ("", "   ", "-oProxyCommand=id", "root@host", "bad user"):
        with pytest.raises(ValidationError, match="ssh_user"):
            RuncrateDeploymentConfig(ssh_user=bad_user)

    # Reject non-None blank optional fields and blank template
    with pytest.raises(ValidationError):
        RuncrateDeploymentConfig(instance_type_id="   ")
    with pytest.raises(ValidationError):
        RuncrateDeploymentConfig(ssh_key_id="   ", ssh_private_key_path="/tmp/key")
    with pytest.raises(ValidationError):
        RuncrateDeploymentConfig(ssh_key_id="key-1", ssh_private_key_path="   ")
    with pytest.raises(ValidationError):
        RuncrateDeploymentConfig(template="   ")

    # Blank api_key normalizes to None so RUNCRATE_API_KEY fallback works
    cfg = RuncrateDeploymentConfig(api_key="   ")
    assert cfg.api_key is None

    # strict_host_key_checking='yes' requires known_hosts_path
    with pytest.raises(ValidationError, match="known_hosts_path"):
        RuncrateDeploymentConfig(strict_host_key_checking="yes")
    strict_cfg = RuncrateDeploymentConfig(strict_host_key_checking="yes", known_hosts_path="/tmp/known_hosts")
    assert strict_cfg.known_hosts_path == "/tmp/known_hosts"

    # docker_args disallowed when image=None
    with pytest.raises(ValidationError, match="docker_args"):
        RuncrateDeploymentConfig(image=None, docker_args=["--shm-size=1g"])

    # docker_args cannot override publishing, naming, or host networking
    for bad_args in (
        ["--network=host"],
        ["--net=host"],
        ["--network", "host"],
        ["--net", "host"],
        ["-p", "8000:8000"],
        ["-p8000:8000"],
        ["--publish=8000:8000"],
        ["-P"],
        ["--publish-all"],
        ["-iP"],
        ["-tp", "8000:8000"],
        ["--name", "custom"],
        ["--name=custom"],
    ):
        with pytest.raises(ValidationError, match="docker_args"):
            RuncrateDeploymentConfig(docker_args=bad_args)


def test_tunnel_redirects_stderr_to_file_and_ssh_host_validation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    from swerex.deployment.runcrate import _validate_ssh_host

    assert _validate_ssh_host("203.0.113.10") == "203.0.113.10"
    assert _validate_ssh_host("vm-1.runcrate.ai") == "vm-1.runcrate.ai"
    for bad_host in ("", "   ", "-oProxyCommand=id", "root@203.0.113.10", "bad host"):
        with pytest.raises(DeploymentStartupError, match="Invalid Runcrate SSH host"):
            _validate_ssh_host(bad_host)

    spaced_dir = tmp_path / "dir with spaces"
    spaced_dir.mkdir()
    dep = RuncrateDeployment(api_key="rc_key")
    dep._temp_dir = spaced_dir
    dep._ssh_private_key_path = spaced_dir / "id_ed25519"
    dep._known_hosts_path = spaced_dir / "known_hosts"
    dep._ssh_host = "203.0.113.10"

    captured_kwargs: dict[str, Any] = {}

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeTunnelProcess:
        captured_kwargs["cmd"] = cmd
        captured_kwargs["stdout"] = kwargs.get("stdout")
        captured_kwargs["stderr"] = kwargs.get("stderr")
        return _FakeTunnelProcess()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    dep._start_ssh_tunnel(45123)
    assert captured_kwargs["stdout"] is subprocess.DEVNULL
    assert captured_kwargs["stderr"] is not subprocess.PIPE
    assert dep._tunnel_stderr_path == spaced_dir / "tunnel.stderr"
    assert f'UserKnownHostsFile="{spaced_dir / "known_hosts"}"' in captured_kwargs["cmd"]


async def test_launch_timeout_and_stderr_redact_auth_token_and_zero_rate_omitted(
    monkeypatch: pytest.MonkeyPatch,
):
    sent_bodies: list[dict[str, Any]] = []
    secret_token = "tok_must_never_leak_12345"

    def fake_session_request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        if method == "GET" and url.endswith("/api/v1/instances/types"):
            return _make_response(
                200,
                {
                    "data": [
                        {
                            "id": "vm-zero-rate",
                            "gpu_type": "CPU",
                            "gpu_count": 0,
                            "deployment_type": "vm",
                            "term_only": False,
                            "port_mapped": False,
                            "hourly_rate": 0.0,
                        }
                    ]
                },
            )
        if method == "POST" and url.endswith("/api/v1/ssh-keys"):
            return _make_response(201, {"data": {"id": "key-redact"}})
        if method == "POST" and url.endswith("/api/v1/instances"):
            sent_bodies.append(kwargs["json"])
            return _make_response(201, {"data": {"id": "inst-redact", "status": "starting"}})
        if method == "GET" and url.endswith("/api/v1/instances/inst-redact/status"):
            return _make_response(200, {"data": {"id": "inst-redact", "status": "running", "ip": "198.51.100.30"}})
        if method == "GET" and url.endswith("/api/v1/instances/inst-redact"):
            return _make_response(200, {"data": {"id": "inst-redact", "status": "running", "ip": "198.51.100.30"}})
        if method == "DELETE":
            return _make_response(204)
        _fail_unexpected("HTTP call", method, url)

    mode = "timeout"

    def fake_subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "ssh-keygen":
            key_path = Path(cmd[cmd.index("-f") + 1])
            key_path.write_text("PRIVATE KEY", encoding="utf-8")
            key_path.with_suffix(".pub").write_text(_SAMPLE_PUBLIC_KEY + "\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "ssh":
            if cmd[-1] == "true":
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if mode == "timeout":
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=5.0)
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout="",
                stderr=f"command failed for --auth-token {secret_token}",
            )
        _fail_unexpected("subprocess.run", cmd)

    monkeypatch.setattr(requests.Session, "request", fake_session_request)
    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(RuncrateDeployment, "_get_token", staticmethod(lambda: secret_token))

    # Case 1: TimeoutExpired must not leak auth token in exception string
    dep1 = RuncrateDeployment(api_key="rc_key")
    dep1._poll_interval = 0.0
    dep1._ssh_poll_interval = 0.0
    with pytest.raises(TimeoutError) as exc1:
        await dep1.start()
    assert secret_token not in str(exc1.value)
    assert "expected_hourly_rate" not in sent_bodies[0]

    # Case 2: Non-zero launch exit stderr must redact auth token
    mode = "stderr"
    dep2 = RuncrateDeployment(api_key="rc_key")
    dep2._poll_interval = 0.0
    dep2._ssh_poll_interval = 0.0
    with pytest.raises(DeploymentStartupError) as exc2:
        await dep2.start()
    assert secret_token not in str(exc2.value)
    assert "<redacted>" in str(exc2.value)
