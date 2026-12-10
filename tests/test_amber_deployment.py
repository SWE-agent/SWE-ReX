import asyncio
import socket
import sys
import threading
from contextlib import asynccontextmanager, suppress
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr, TypeAdapter, ValidationError

from swerex.deployment import get_deployment
from swerex.deployment.amber import AmberDeployment
from swerex.deployment.config import AmberDeploymentConfig, DeploymentConfig
from swerex.deployment.hooks.abstract import DeploymentHook
from swerex.exceptions import DeploymentNotStartedError, DeploymentStartupError
from swerex.runtime.abstract import (
    BashAction,
    CloseSessionRequest,
    Command,
    CreateBashSessionRequest,
    IsAliveResponse,
    ReadFileRequest,
    WriteFileRequest,
)
from swerex.runtime.remote import RemoteRuntime


class _RecordingHook(DeploymentHook):
    def __init__(self) -> None:
        self.steps: list[str] = []

    def on_custom_step(self, message: str) -> None:
        self.steps.append(message)


class _SubprocessExecProcess:
    """Adapts a local `asyncio.subprocess.Process` to Amber's `AsyncExecProcess` streaming interface."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc
        self.stdout = self._iter_stream(proc.stdout)
        self.stderr = self._iter_stream(proc.stderr)

    @staticmethod
    async def _iter_stream(stream: asyncio.StreamReader | None):
        if stream is None:
            return
        while chunk := await stream.read(65536):
            yield chunk

    async def write(self, data: bytes) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write(data)
        await self._proc.stdin.drain()

    async def close_stdin(self) -> None:
        if self._proc.stdin is not None:
            self._proc.stdin.close()
            with suppress(Exception):
                await self._proc.stdin.wait_closed()

    async def wait(self) -> Any:
        rc = await self._proc.wait()
        return SimpleNamespace(exit_code=rc, returncode=rc, ok=(rc == 0))

    async def kill(self) -> None:
        if self._proc.returncode is None:
            with suppress(ProcessLookupError):
                self._proc.kill()
            await self._proc.wait()


def _make_fake_sandbox(sandbox_id: str = "box_abcdefghijklmnop") -> MagicMock:
    sandbox = MagicMock()
    sandbox.id = sandbox_id
    heartbeat_events: list[str] = []

    @asynccontextmanager
    async def fake_heartbeat(ttl_seconds: int):
        heartbeat_events.append(f"enter:{ttl_seconds}")
        try:
            yield
        finally:
            heartbeat_events.append("exit")

    sandbox.heartbeat_events = heartbeat_events
    sandbox.lease_heartbeat = MagicMock(side_effect=fake_heartbeat)
    sandbox.exec = AsyncMock(
        side_effect=[
            SimpleNamespace(ok=True, returncode=0, stdout_text="/usr/bin/python3\n/tmp/tok.001\n"),
            SimpleNamespace(ok=True, returncode=0, stdout_text=""),
        ]
    )
    sandbox.exec_detached = AsyncMock(return_value=SimpleNamespace(run_id="run_abcdefghijklmnop"))
    sandbox.delete = AsyncMock()
    return sandbox


def _make_fake_client(sandbox: MagicMock) -> MagicMock:
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.create = AsyncMock(return_value=sandbox)
    client.list = AsyncMock(return_value=[])
    client.delete = AsyncMock()
    return client


@pytest.fixture
def mock_amber_sdk(monkeypatch: pytest.MonkeyPatch):
    sandbox = _make_fake_sandbox()
    client = _make_fake_client(sandbox)
    sdk_mod = ModuleType("amber_sandbox")
    factory = MagicMock(return_value=client)
    monkeypatch.setitem(sdk_mod.__dict__, "AsyncAmberClient", factory)
    monkeypatch.setitem(sys.modules, "amber_sandbox", sdk_mod)
    return factory, client, sandbox


def test_amber_config_defaults_validation_and_secret_redaction():
    secret = "amber_secret_key_do_not_leak"
    cfg = AmberDeploymentConfig(api_key=secret)
    assert cfg.type == "amber"
    assert cfg.size == "s"
    assert cfg.template is None
    assert cfg.network == "public"
    assert cfg.ttl_seconds == 600
    assert cfg.install_server is True
    assert cfg.startup_timeout == 120.0
    assert cfg.runtime_timeout == 60.0
    assert isinstance(cfg.api_key, SecretStr)
    assert cfg.api_key.get_secret_value() == secret

    # Secret must never appear in repr, str, JSON dump, or deployment repr.
    assert secret not in repr(cfg)
    assert secret not in str(cfg)
    assert secret not in str(cfg.api_key)
    assert secret not in repr(cfg.api_key)
    assert secret not in cfg.model_dump_json()

    deployment = get_deployment(cfg)
    assert isinstance(deployment, AmberDeployment)
    assert secret not in repr(deployment)

    # Discriminated union deserialization
    parsed = TypeAdapter(DeploymentConfig).validate_python({"type": "amber", "size": "xs", "network": "trusted"})
    assert isinstance(parsed, AmberDeploymentConfig)
    assert parsed.size == "mu"
    assert parsed.network == "trusted"

    with pytest.raises(ValidationError):
        AmberDeploymentConfig(size="invalid-tier")
    with pytest.raises(ValidationError):
        AmberDeploymentConfig(template="../bad/template")
    with pytest.raises(ValidationError):
        AmberDeploymentConfig(ttl_seconds=0)
    with pytest.raises(ValidationError):
        AmberDeploymentConfig(unknown_field="nope")  # type: ignore[call-arg]


async def test_lazy_import_only_required_on_start(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(sys.modules, "amber_sandbox", None)
    deployment = AmberDeployment(size="s")
    with pytest.raises(DeploymentNotStartedError):
        _ = deployment.runtime
    with pytest.raises(DeploymentNotStartedError):
        await deployment.is_alive()
    with pytest.raises(ImportError, match=r"swe-rex\[amber\]"):
        await deployment.start()


async def test_start_token_hygiene_heartbeat_and_idempotent_stop(
    mock_amber_sdk,
    monkeypatch: pytest.MonkeyPatch,
):
    factory, client, sandbox = mock_amber_sdk
    monkeypatch.setattr(
        RemoteRuntime,
        "is_alive",
        AsyncMock(return_value=IsAliveResponse(is_alive=True)),
    )
    close_mock = AsyncMock()
    monkeypatch.setattr(RemoteRuntime, "close", close_mock)

    hook = _RecordingHook()
    secret = "amber_key_xyz987"
    deployment = AmberDeployment(
        size="m",
        template="swebench-base",
        network="trusted",
        ttl_seconds=300,
        api_key=secret,
    )
    deployment.add_hook(hook)

    await deployment.start()
    assert deployment.sandbox_id == sandbox.id
    assert (await deployment.is_alive()).is_alive is True
    assert hook.steps == ["Starting Amber sandbox", "Starting runtime"]

    # Duplicate start() is a no-op.
    await deployment.start()
    factory.assert_called_once_with(api_key=secret, default_ttl_seconds=300, browser_login=False)

    create_call = client.create.call_args
    assert create_call.args == ("m",)
    assert create_call.kwargs["template"] == "swebench-base"
    assert create_call.kwargs["network"] == "trusted"
    assert create_call.kwargs["ttl_seconds"] == 300
    assert create_call.kwargs["name"].startswith("swerex-")
    assert create_call.kwargs["name"] == create_call.kwargs["idempotency_key"]

    # Verify auth_token was piped via stdin to _PREPARE_SERVER and NEVER leaked in argv or env.
    auth_token = deployment.runtime._config.auth_token
    assert len(auth_token) >= 32
    prep_call = sandbox.exec.call_args_list[0]
    assert prep_call.kwargs["stdin"] == auth_token.encode("utf-8")
    for arg in prep_call.args[0]:
        assert auth_token not in str(arg)
    assert "env" not in prep_call.kwargs or prep_call.kwargs["env"] is None

    detached_call = sandbox.exec_detached.call_args
    detached_argv = detached_call.args[0]
    assert detached_argv[0] == "/usr/bin/python3"
    assert detached_argv[3] == "127.0.0.1"
    assert detached_argv[4] == "8000"
    assert detached_argv[5] == "/tmp/tok.001"
    for arg in detached_argv:
        assert auth_token not in str(arg)
    assert "env" not in detached_call.kwargs or detached_call.kwargs["env"] is None

    assert sandbox.heartbeat_events == ["enter:300"]

    # Stop twice to verify full idempotency.
    await deployment.stop()
    await deployment.stop()

    assert sandbox.heartbeat_events == ["enter:300", "exit"]
    close_mock.assert_awaited_once()
    sandbox.delete.assert_awaited_once()
    client.__aexit__.assert_awaited_once()
    assert deployment.sandbox_id is None
    with pytest.raises(DeploymentNotStartedError):
        _ = deployment.runtime


async def test_failed_create_reconciles_by_unique_name_and_scrubs_infra_details(
    mock_amber_sdk,
    caplog: pytest.LogCaptureFixture,
):
    _, client, sandbox = mock_amber_sdk
    sensitive_error = "door dial failed to 198.51.100.42:8443 with pin deadbeef"
    client.create.side_effect = RuntimeError(sensitive_error)
    client.list.return_value = [SimpleNamespace(id="box_orphan23456789ab")]

    deployment = AmberDeployment(size="s")
    with pytest.raises(DeploymentStartupError, match="Could not start the Amber sandbox") as exc_info:
        await deployment.start()

    create_name = client.create.call_args.kwargs["name"]
    client.list.assert_awaited_once_with(name=create_name)
    client.delete.assert_awaited_once_with("box_orphan23456789ab")
    sandbox.delete.assert_not_awaited()
    client.__aexit__.assert_awaited_once()
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert sensitive_error not in str(exc_info.value)
    assert sensitive_error not in caplog.text


async def test_failed_bootstrap_install_server_false_deletes_created_sandbox(mock_amber_sdk):
    _, client, sandbox = mock_amber_sdk
    sandbox.exec = AsyncMock(return_value=SimpleNamespace(ok=False, returncode=12, stdout_text=""))

    deployment = AmberDeployment(size="s", install_server=False)
    with pytest.raises(DeploymentStartupError, match="install_server=False"):
        await deployment.start()

    sandbox.delete.assert_awaited_once()
    client.list.assert_not_awaited()
    client.__aexit__.assert_awaited_once()


async def test_cancelled_start_during_create_adopts_and_deletes_admitted_sandbox(mock_amber_sdk):
    _, client, sandbox = mock_amber_sdk
    create_entered = threading.Event()
    allow_create_finish = threading.Event()

    async def slow_create(*_args: Any, **_kwargs: Any) -> MagicMock:
        create_entered.set()
        await asyncio.to_thread(allow_create_finish.wait, 5.0)
        return sandbox

    client.create = AsyncMock(side_effect=slow_create)
    deployment = AmberDeployment(size="s", startup_timeout=30.0)
    start_task = asyncio.create_task(deployment.start())

    await asyncio.to_thread(create_entered.wait, 5.0)
    start_task.cancel()
    allow_create_finish.set()

    with pytest.raises(asyncio.CancelledError):
        await start_task

    sandbox.delete.assert_awaited_once()
    client.__aexit__.assert_awaited_once()


async def test_failed_detached_launch_cleans_token_file_and_deletes_sandbox(mock_amber_sdk):
    _, client, sandbox = mock_amber_sdk
    sandbox.exec_detached = AsyncMock(side_effect=RuntimeError("detached launch failed"))

    deployment = AmberDeployment(size="s")
    with pytest.raises(DeploymentStartupError, match="Could not start the Amber sandbox"):
        await deployment.start()

    assert sandbox.exec.await_count == 2
    cleanup_cmd = sandbox.exec.call_args_list[1].args[0]
    assert cleanup_cmd == ["rm", "-f", "--", "/tmp/tok.001"]
    sandbox.delete.assert_awaited_once()
    client.__aexit__.assert_awaited_once()


async def test_stop_reconciles_when_direct_delete_fails_and_ignores_404(
    mock_amber_sdk,
    monkeypatch: pytest.MonkeyPatch,
):
    _, client, sandbox = mock_amber_sdk
    monkeypatch.setattr(
        RemoteRuntime,
        "is_alive",
        AsyncMock(return_value=IsAliveResponse(is_alive=True)),
    )
    monkeypatch.setattr(RemoteRuntime, "close", AsyncMock(side_effect=RuntimeError("server already gone")))

    deployment = AmberDeployment(size="s")
    await deployment.start()
    create_name = client.create.call_args.kwargs["name"]

    sandbox.delete.side_effect = RuntimeError("transient delete timeout")
    not_found = RuntimeError("already gone")
    not_found.status = 404  # type: ignore[attr-defined]
    client.list.return_value = [SimpleNamespace(id="box_still_present"), SimpleNamespace(id="box_already_404")]
    client.delete.side_effect = [None, not_found]

    await deployment.stop()

    client.list.assert_awaited_once_with(name=create_name)
    assert client.delete.await_count == 2
    client.__aexit__.assert_awaited_once()


async def test_end_to_end_local_loopback_relay_with_real_swerex_server(
    mock_amber_sdk,
    tmp_path,
):
    """Exercises real `_PREPARE_SERVER`, `_RUN_SERVER`, `_WAIT_SERVER`, `_CONNECT_GUEST`, `_tunnel`, and `RemoteRuntime`."""
    _, _, sandbox = mock_amber_sdk

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        guest_port = probe.getsockname()[1]

    detached_procs: list[asyncio.subprocess.Process] = []
    observed_token_files: list[str] = []

    def rewrite_port(argv: list[str]) -> list[str]:
        return [str(guest_port) if arg == "8000" else arg for arg in argv]

    async def real_local_exec(cmd: list[str], *, stdin: bytes | None = None, **_kwargs: Any) -> Any:
        proc = await asyncio.create_subprocess_exec(
            *rewrite_port(cmd),
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate(stdin)
        rc = proc.returncode if proc.returncode is not None else 1
        return SimpleNamespace(
            ok=(rc == 0),
            returncode=rc,
            exit_code=rc,
            stdout=out,
            stderr=err,
            stdout_text=out.decode("utf-8", errors="replace"),
            stderr_text=err.decode("utf-8", errors="replace"),
        )

    async def real_local_exec_detached(cmd: list[str], **_kwargs: Any) -> Any:
        rewritten = rewrite_port(cmd)
        observed_token_files.append(rewritten[-1])
        proc = await asyncio.create_subprocess_exec(
            *rewritten,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        detached_procs.append(proc)
        return SimpleNamespace(run_id="run_localdetached123")

    async def real_local_exec_stream(cmd: list[str], **_kwargs: Any) -> _SubprocessExecProcess:
        rewritten = [
            sys.executable if idx == 0 and arg == "python3" else arg for idx, arg in enumerate(rewrite_port(cmd))
        ]
        proc = await asyncio.create_subprocess_exec(
            *rewritten,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        return _SubprocessExecProcess(proc)

    # Ensure `_PREPARE_SERVER` finds this virtualenv's python3 first on PATH.
    import os
    from pathlib import Path

    venv_bin = str(Path(sys.executable).parent)
    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{venv_bin}:{old_path}"

    sandbox.exec = AsyncMock(side_effect=real_local_exec)
    sandbox.exec_detached = AsyncMock(side_effect=real_local_exec_detached)
    sandbox.exec_stream = AsyncMock(side_effect=real_local_exec_stream)

    deployment = AmberDeployment(size="s", install_server=False, startup_timeout=20.0, runtime_timeout=10.0)
    try:
        await deployment.start()
        assert (await deployment.is_alive()).is_alive is True

        # Token file must already have been unlinked by _RUN_SERVER before serving requests.
        assert len(observed_token_files) == 1
        assert not Path(observed_token_files[0]).exists()

        # Unauthenticated or wrong-token client must NOT be reported alive.
        wrong_auth = RemoteRuntime(
            host=deployment.runtime._config.host,
            port=None,
            auth_token="wrong-token",
            timeout=2.0,
        )
        assert (await wrong_auth.is_alive()).is_alive is False

        cmd_res = await deployment.runtime.execute(Command(command=["echo", "hello-through-amber-tunnel"]))
        assert cmd_res.exit_code == 0
        assert cmd_res.stdout.strip() == "hello-through-amber-tunnel"

        target_file = tmp_path / "tunnel_roundtrip.txt"
        await deployment.runtime.write_file(WriteFileRequest(path=str(target_file), content="amber-bridge-ok\n"))
        read_res = await deployment.runtime.read_file(ReadFileRequest(path=str(target_file)))
        assert read_res.content == "amber-bridge-ok\n"

        await deployment.runtime.create_session(CreateBashSessionRequest(session="t1"))
        await deployment.runtime.run_in_session(BashAction(session="t1", command="export AMBER_TUNNEL_VAR=42"))
        obs = await deployment.runtime.run_in_session(BashAction(session="t1", command="echo $AMBER_TUNNEL_VAR"))
        assert "42" in obs.output
        await deployment.runtime.close_session(CloseSessionRequest(session="t1"))
    finally:
        os.environ["PATH"] = old_path
        await deployment.stop()
        for proc in detached_procs:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.terminate()
                with suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=3.0)

    sandbox.delete.assert_awaited_once()


@pytest.mark.cloud
@pytest.mark.slow
async def test_amber_deployment_cloud():
    from amber_sandbox import AsyncAmberClient

    deployment = AmberDeployment(size="s", ttl_seconds=300, startup_timeout=120.0)
    created_id: str | None = None
    try:
        await deployment.start()
        created_id = deployment.sandbox_id
        assert created_id is not None
        assert (await deployment.is_alive()).is_alive is True

        res = await deployment.runtime.execute(Command(command=["uname", "-s"]))
        assert res.exit_code == 0
        assert res.stdout.strip() == "Linux"
    finally:
        await deployment.stop()
        if created_id is not None:
            async with AsyncAmberClient(browser_login=False) as client:
                remaining = [item.id for item in await client.list() if item.id == created_id]
                for box_id in remaining:
                    with suppress(Exception):
                        await client.delete(box_id)
                after = [item.id for item in await client.list() if item.id == created_id]
                assert after == []
