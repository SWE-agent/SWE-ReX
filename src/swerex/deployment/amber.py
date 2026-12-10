import asyncio
import atexit
import logging
import secrets
import threading
import time
import uuid
from collections.abc import AsyncIterator
from concurrent.futures import Future
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING, Any

from pydantic import SecretStr
from typing_extensions import Self

from swerex import __version__
from swerex.deployment.abstract import AbstractDeployment
from swerex.deployment.config import AmberDeploymentConfig
from swerex.deployment.hooks.abstract import CombinedDeploymentHook, DeploymentHook
from swerex.exceptions import DeploymentNotStartedError, DeploymentStartupError
from swerex.runtime.abstract import IsAliveResponse
from swerex.runtime.remote import RemoteRuntime
from swerex.utils.log import get_logger
from swerex.utils.wait import _wait_until_alive

if TYPE_CHECKING:
    from amber_sandbox import AsyncAmberClient, AsyncSandbox

__all__ = ["AmberDeployment", "AmberDeploymentConfig"]

_LOOPBACK = "127.0.0.1"
_GUEST_PORT = 8000
_RECONCILE_TIMEOUT = 30.0
_GUEST_READY_TIMEOUT = 30.0

# Relays binary stdin/stdout over Amber's exec_stream transport to the guest's
# loopback socket. A local EOF half-closes the write side while draining output.
_CONNECT_GUEST = """import os
import socket
import sys
import threading

with socket.create_connection(("127.0.0.1", int(sys.argv[1]))) as sock:
    def send():
        while data := os.read(0, 65536):
            sock.sendall(data)
        sock.shutdown(socket.SHUT_WR)

    threading.Thread(target=send, daemon=True).start()
    while data := sock.recv(65536):
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
"""

# Writes the authentication token received on stdin to a mode-0600 temporary file
# (never exposing secrets on argv or in environment variables) and resolves or
# installs a Python interpreter capable of running `swerex.server`.
_PREPARE_SERVER = """set -eu
version=$1
install_server=$2
umask 077
token_file=$(mktemp)
cleanup_on_err() {
    rm -f -- "$token_file"
}
trap cleanup_on_err EXIT
cat > "$token_file"

find_python() {
    if command -v python3 >/dev/null 2>&1 && python3 -c "import swerex.server, uvicorn" >/dev/null 2>&1; then
        command -v python3
        return 0
    fi
    if bin_path=$(command -v swerex-remote 2>/dev/null) && [ -n "$bin_path" ]; then
        shebang=$(sed -n '1s/^#!//p' "$bin_path" | head -n 1)
        case "$shebang" in
            "/usr/bin/env "*)
                candidate=$(printf '%s' "$shebang" | awk '{print $2}')
                ;;
            *)
                candidate=$(printf '%s' "$shebang" | awk '{print $1}')
                ;;
        esac
        if [ -n "$candidate" ] && "$candidate" -c "import swerex.server, uvicorn" >/dev/null 2>&1; then
            printf '%s\\n' "$candidate"
            return 0
        fi
    fi
    return 1
}

if ! py=$(find_python); then
    if [ "$install_server" != "1" ]; then
        exit 12
    fi
    venv_dir="${HOME:-/tmp}/.cache/swerex-venv"
    if [ ! -x "$venv_dir/bin/python" ] || ! "$venv_dir/bin/python" -c "import swerex.server, uvicorn" >/dev/null 2>&1; then
        mkdir -p -- "$(dirname "$venv_dir")"
        python3 -m venv "$venv_dir"
        "$venv_dir/bin/pip" install --quiet --disable-pip-version-check "swe-rex==$version" >/dev/null 2>&1 \\
            || "$venv_dir/bin/pip" install --quiet --disable-pip-version-check "swe-rex" >/dev/null
    fi
    py="$venv_dir/bin/python"
fi

trap - EXIT
printf '%s\\n%s\\n' "$py" "$token_file"
"""

_RUN_SERVER = """from pathlib import Path
import sys
import uvicorn
import swerex.server as server

token_path = Path(sys.argv[3])
try:
    token = token_path.read_text(encoding="utf-8").strip()
finally:
    token_path.unlink(missing_ok=True)
if not token:
    msg = "Empty auth token"
    raise RuntimeError(msg)
server.AUTH_TOKEN = token
uvicorn.run(server.app, host=sys.argv[1], port=int(sys.argv[2]), log_level="warning")
"""

_WAIT_SERVER = """import socket
import sys
import time

port = int(sys.argv[1])
deadline = time.monotonic() + float(sys.argv[2])
while time.monotonic() < deadline:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0):
            sys.exit(0)
    except OSError:
        time.sleep(0.05)
sys.exit(1)
"""


def _is_not_found(exc: BaseException) -> bool:
    return getattr(exc, "status", None) == 404 or type(exc).__name__ == "AmberNotFoundError"


async def _relay(
    sandbox: "AsyncSandbox",
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    logger: logging.Logger,
) -> None:
    try:
        process = await sandbox.exec_stream(["python3", "-c", _CONNECT_GUEST, str(_GUEST_PORT)])

        async def send() -> None:
            try:
                while data := await reader.read(65536):
                    await process.write(data)
                await process.close_stdin()
            except asyncio.CancelledError:
                raise
            except Exception:
                with suppress(Exception):
                    await process.kill()

        async def drain_stderr() -> None:
            async for _ in process.stderr:
                pass

        sender = asyncio.create_task(send())
        stderr_drainer = asyncio.create_task(drain_stderr())
        try:
            async for data in process.stdout:
                writer.write(data)
                await writer.drain()
            await process.wait()
        finally:
            sender.cancel()
            stderr_drainer.cancel()
            await asyncio.gather(sender, stderr_drainer, return_exceptions=True)
            with suppress(Exception):
                await process.kill()
    except Exception:
        # Never format raw transport errors into logs so private host details cannot leak.
        logger.debug("Amber tunnel connection closed.")
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


@asynccontextmanager
async def _tunnel(sandbox: "AsyncSandbox", logger: logging.Logger) -> AsyncIterator[str]:
    connections: dict[asyncio.Task[None], asyncio.StreamWriter] = {}

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(_relay(sandbox, reader, writer, logger))
        connections[task] = writer
        task.add_done_callback(connections.pop)

    server = await asyncio.start_server(accept, _LOOPBACK, 0)
    try:
        port = server.sockets[0].getsockname()[1]
        yield f"http://{_LOOPBACK}:{port}"
    finally:
        server.close()
        for task, writer in list(connections.items()):
            writer.close()
            task.cancel()
        if connections:
            await asyncio.gather(*connections, return_exceptions=True)
        await server.wait_closed()


async def _delete_sandbox(
    client: "AsyncAmberClient",
    sandbox: "AsyncSandbox | None",
    name: str,
) -> None:
    if sandbox is not None:
        try:
            await sandbox.delete()
            return
        except Exception as exc:
            if _is_not_found(exc):
                return
    for info in await client.list(name=name):
        try:
            await client.delete(info.id)
        except Exception as exc:
            if not _is_not_found(exc):
                raise


async def _start_guest_server(
    sandbox: "AsyncSandbox",
    config: AmberDeploymentConfig,
    auth_token: str,
) -> None:
    prep_timeout = max(5.0, config.startup_timeout)
    prep = await sandbox.exec(
        [
            "sh",
            "-c",
            _PREPARE_SERVER,
            "sh",
            __version__,
            "1" if config.install_server else "0",
        ],
        stdin=auth_token.encode("utf-8"),
        timeout=prep_timeout,
    )
    if not prep.ok:
        if getattr(prep, "returncode", None) == 12:
            msg = "swerex-remote is not installed in the Amber sandbox and install_server=False."
            raise DeploymentStartupError(msg)
        msg = "Could not install or prepare swerex-remote in the Amber sandbox."
        raise DeploymentStartupError(msg)

    lines = [line.strip() for line in prep.stdout_text.splitlines() if line.strip()]
    if len(lines) < 2 or not lines[-2].startswith("/") or not lines[-1].startswith("/"):
        msg = "Unexpected bootstrap output while preparing swerex-remote in the Amber sandbox."
        raise DeploymentStartupError(msg)
    python_bin, token_file = lines[-2], lines[-1]

    try:
        await sandbox.exec_detached(
            [python_bin, "-c", _RUN_SERVER, _LOOPBACK, str(_GUEST_PORT), token_file],
        )
    except BaseException:
        with suppress(Exception):
            await sandbox.exec(["rm", "-f", "--", token_file])
        raise

    wait_timeout = min(_GUEST_READY_TIMEOUT, max(5.0, config.startup_timeout))
    ready = await sandbox.exec(
        ["python3", "-c", _WAIT_SERVER, str(_GUEST_PORT), str(wait_timeout)],
        timeout=wait_timeout + 5.0,
    )
    if not ready.ok:
        msg = "swerex-remote did not become ready on guest loopback inside the Amber sandbox."
        raise DeploymentStartupError(msg)


class _AmberWorker:
    """Dedicated background event loop owning the Amber client, lease heartbeat, and loopback tunnel."""

    def __init__(
        self,
        *,
        client: "AsyncAmberClient",
        config: AmberDeploymentConfig,
        auth_token: str,
        logger: logging.Logger,
    ) -> None:
        self._client = client
        self._config = config
        self._auth_token = auth_token
        self._logger = logger
        self.ready: Future[tuple[str, str]] = Future()
        self._lock = threading.Lock()
        self._closing = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None
        self._serve_task: asyncio.Task[None] | None = None
        self._thread = threading.Thread(
            target=self._run,
            name="swerex-amber",
            daemon=True,
        )
        self._thread.start()

    @property
    def is_running(self) -> bool:
        return self._thread.is_alive()

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except DeploymentStartupError as exc:
            if not self.ready.done():
                self.ready.set_exception(exc)
        except (Exception, asyncio.CancelledError):
            if not self.ready.done():
                msg = "Could not start the Amber sandbox."
                self.ready.set_exception(DeploymentStartupError(msg))

    async def _main(self) -> None:
        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()
        task = asyncio.create_task(self._serve(stop_event))
        with self._lock:
            self._loop = loop
            self._stop_event = stop_event
            self._serve_task = task
            if self._closing:
                stop_event.set()
                if not self.ready.done():
                    task.cancel()
        try:
            await task
        finally:
            with self._lock:
                self._serve_task = None
                self._stop_event = None
                self._loop = None

    async def _serve(self, stop_event: asyncio.Event) -> None:
        name = f"swerex-{uuid.uuid4().hex}"
        sandbox: AsyncSandbox | None = None
        async with self._client:
            try:
                create_kwargs: dict[str, Any] = {
                    "name": name,
                    "idempotency_key": name,
                    "labels": {"created_by": "swe-rex"},
                    "network": self._config.network,
                    "ttl_seconds": self._config.ttl_seconds,
                }
                if self._config.template is not None:
                    create_kwargs["template"] = self._config.template

                create_task = asyncio.create_task(self._client.create(self._config.size, **create_kwargs))
                try:
                    sandbox = await asyncio.shield(create_task)
                except asyncio.CancelledError:
                    with suppress(Exception, asyncio.CancelledError):
                        sandbox = await asyncio.wait_for(create_task, timeout=_RECONCILE_TIMEOUT)
                    raise

                async with sandbox.lease_heartbeat(ttl_seconds=self._config.ttl_seconds):
                    await _start_guest_server(sandbox, self._config, self._auth_token)
                    async with _tunnel(sandbox, self._logger) as local_url:
                        if not self.ready.done():
                            self.ready.set_result((sandbox.id, local_url))
                        await stop_event.wait()
            finally:
                try:
                    await _delete_sandbox(self._client, sandbox, name)
                except Exception:
                    self._logger.warning(
                        "Amber sandbox deletion could not be confirmed; its %ds lease will expire.",
                        self._config.ttl_seconds,
                    )

    def close(self) -> None:
        with self._lock:
            if not self._closing:
                self._closing = True
                loop = self._loop
                stop_event = self._stop_event
                task = self._serve_task
                if loop is not None:
                    with suppress(RuntimeError):
                        if stop_event is not None:
                            loop.call_soon_threadsafe(stop_event.set)
                        if task is not None and not self.ready.done():
                            loop.call_soon_threadsafe(task.cancel)
        if threading.current_thread() is not self._thread:
            self._thread.join()


def _load_amber_client_cls() -> Any:
    try:
        from amber_sandbox import AsyncAmberClient
    except ImportError:
        msg = "AmberDeployment requires amber-sandbox>=0.2.1. Install it with: pip install 'swe-rex[amber]'"
        raise ImportError(msg) from None
    return AsyncAmberClient


class AmberDeployment(AbstractDeployment):
    """Deployment running `swerex-remote` inside an Amber Firecracker microVM."""

    def __init__(
        self,
        *,
        logger: logging.Logger | None = None,
        **kwargs: Any,
    ):
        """Initialize an Amber deployment. The sandbox is created when `start()` is awaited.

        Args:
            logger: Optional logger instance.
            **kwargs: Keyword arguments (see `AmberDeploymentConfig` for details).
        """
        self._config = AmberDeploymentConfig(**kwargs)
        self._runtime: RemoteRuntime | None = None
        self._worker: _AmberWorker | None = None
        self._sandbox_id: str | None = None
        self._auth_token: str | None = None
        self._close_lock = threading.Lock()
        self.logger = logger or get_logger("rex-deploy")
        self._hooks = CombinedDeploymentHook()

    def add_hook(self, hook: DeploymentHook) -> None:
        self._hooks.add_hook(hook)

    @classmethod
    def from_config(cls, config: AmberDeploymentConfig) -> Self:
        return cls(**config.model_dump())

    @property
    def sandbox_id(self) -> str | None:
        """Amber sandbox identifier (`box_...`) while running, or `None` when stopped."""
        return self._sandbox_id

    @property
    def runtime(self) -> RemoteRuntime:
        """Returns the runtime if running.

        Raises:
            DeploymentNotStartedError: If the deployment was not started.
        """
        if self._runtime is None or self._worker is None:
            raise DeploymentNotStartedError()
        return self._runtime

    async def is_alive(self, *, timeout: float | None = None) -> IsAliveResponse:
        """Checks if the runtime is alive. The return value can be tested with `bool()`.

        Raises:
            DeploymentNotStartedError: If the deployment was not started.
        """
        if self._runtime is None or self._worker is None:
            raise DeploymentNotStartedError()
        if not self._worker.is_running:
            msg = "Amber sandbox worker terminated unexpectedly."
            raise RuntimeError(msg)
        return await self._runtime.is_alive(timeout=timeout)

    async def start(self) -> None:
        """Provisions an Amber sandbox, starts `swerex-remote` on guest loopback, and bridges it locally."""
        if self._runtime is not None and self._worker is not None:
            self.logger.warning("Deployment is already started. Ignoring duplicate start() call.")
            return

        client_cls = _load_amber_client_cls()
        raw_api_key = (
            self._config.api_key.get_secret_value()
            if isinstance(self._config.api_key, SecretStr)
            else self._config.api_key
        )
        try:
            client = client_cls(
                api_key=raw_api_key,
                default_ttl_seconds=self._config.ttl_seconds,
                browser_login=False,
            )
        except Exception:
            msg = "Could not configure Amber client. Set AMBER_API_KEY, pass api_key=..., or run 'amber login'."
            raise DeploymentStartupError(msg) from None

        self.logger.info("Starting Amber sandbox (size=%s)", self._config.size)
        self._hooks.on_custom_step("Starting Amber sandbox")
        t0 = time.monotonic()
        auth_token = secrets.token_urlsafe(32)
        worker = _AmberWorker(
            client=client,
            config=self._config,
            auth_token=auth_token,
            logger=self.logger,
        )
        with self._close_lock:
            self._worker = worker
            self._auth_token = auth_token

        try:
            sandbox_id, local_url = await asyncio.wait_for(
                asyncio.wrap_future(worker.ready),
                timeout=self._config.startup_timeout,
            )
            self._sandbox_id = sandbox_id
            self.logger.info("Amber sandbox (%s) created in %.2fs", sandbox_id, time.monotonic() - t0)
            self.logger.info("Starting runtime over local bridge %s", local_url)
            self._hooks.on_custom_step("Starting runtime")
            self._runtime = RemoteRuntime(
                host=local_url,
                port=None,
                timeout=self._config.runtime_timeout,
                auth_token=auth_token,
                logger=self.logger,
            )
            remaining = max(1.0, self._config.startup_timeout - (time.monotonic() - t0))
            await _wait_until_alive(
                self.is_alive,
                timeout=remaining,
                function_timeout=min(5.0, self._config.runtime_timeout),
            )
            self.logger.info("Runtime started in %.2fs", time.monotonic() - t0)
        except BaseException:
            await asyncio.shield(asyncio.to_thread(self._close_sync))
            raise

        atexit.register(self._close_at_exit)

    def _close_at_exit(self) -> None:
        with suppress(Exception):
            self._close_sync()

    def _close_sync(self) -> None:
        atexit.unregister(self._close_at_exit)
        with self._close_lock:
            self._runtime = None
            self._sandbox_id = None
            self._auth_token = None
            worker, self._worker = self._worker, None
        if worker is not None:
            worker.close()

    async def stop(self) -> None:
        """Stops the runtime, closes the local loopback bridge, and deletes the Amber sandbox."""
        atexit.unregister(self._close_at_exit)
        with self._close_lock:
            runtime, self._runtime = self._runtime, None
            self._sandbox_id = None
            self._auth_token = None
            worker, self._worker = self._worker, None
        try:
            if runtime is not None and worker is not None and worker.is_running:
                with suppress(Exception):
                    await asyncio.wait_for(runtime.close(), timeout=5.0)
        finally:
            if worker is not None:
                await asyncio.shield(asyncio.to_thread(worker.close))

    def __del__(self) -> None:
        """Ensures the Amber sandbox and loopback bridge are torn down on garbage collection."""
        with suppress(Exception):
            self._close_sync()
