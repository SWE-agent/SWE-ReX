import asyncio
import base64
import contextlib
import hashlib
import ipaddress
import logging
import math
import os
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

import requests
from typing_extensions import Self

from swerex import PACKAGE_NAME, REMOTE_EXECUTABLE_NAME, __version__
from swerex.deployment.abstract import AbstractDeployment
from swerex.deployment.config import (
    _RUNCRATE_DEFAULT_API_BASE_URL,
    RuncrateDeploymentConfig,
    _normalize_runcrate_gpu_type,
)
from swerex.deployment.hooks.abstract import CombinedDeploymentHook, DeploymentHook
from swerex.exceptions import DeploymentNotStartedError, DeploymentStartupError
from swerex.runtime.abstract import IsAliveResponse
from swerex.runtime.remote import RemoteRuntime
from swerex.utils.free_port import find_free_port
from swerex.utils.log import get_logger
from swerex.utils.wait import _wait_until_alive

__all__ = ["RuncrateDeployment", "RuncrateDeploymentConfig", "normalize_gpu_type"]

_ALLOWED_API_GPU_COUNTS = frozenset({1, 2, 4, 8})
_TERMINAL_INSTANCE_STATES = frozenset({"error", "terminated", "failed"})
_DEFAULT_REQUEST_TIMEOUT = 30.0
_CREATE_INSTANCE_TIMEOUT = 125.0
_STATUS_POLL_TIMEOUT = 65.0
_AMD_GPU_PATTERN = re.compile(r"^MI\d+", re.IGNORECASE)
_SSH_HOST_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _validate_ssh_host(host: str) -> str:
    cleaned = host.strip()
    if not cleaned or cleaned.startswith("-") or "@" in cleaned:
        msg = f"Invalid Runcrate SSH host: {host!r}"
        raise DeploymentStartupError(msg)
    try:
        ipaddress.ip_address(cleaned)
        return cleaned
    except ValueError:
        pass
    if not _SSH_HOST_PATTERN.fullmatch(cleaned):
        msg = f"Invalid Runcrate SSH host: {host!r}"
        raise DeploymentStartupError(msg)
    return cleaned


def normalize_gpu_type(gpu_type: str | None) -> str | None:
    """Normalize a GPU type string or common alias to its canonical Runcrate code."""
    return _normalize_runcrate_gpu_type(gpu_type)


def _is_amd_gpu_type(gpu_type: str | None) -> bool:
    if not gpu_type:
        return False
    canonical = normalize_gpu_type(gpu_type) or gpu_type
    return bool(_AMD_GPU_PATTERN.match(canonical))


def _normalize_region(region: str | None) -> str | None:
    if region is None:
        return None
    stripped = region.strip()
    if not stripped or stripped.lower() == "global":
        return None
    return stripped


def _quote_path_id(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def _ssh_public_key_fingerprint(public_key: str) -> str:
    """Compute the OpenSSH SHA256 fingerprint for a public key line."""
    parts = public_key.strip().split()
    if len(parts) < 2:
        msg = "Invalid OpenSSH public key format"
        raise ValueError(msg)
    blob = base64.b64decode(parts[1])
    digest = hashlib.sha256(blob).digest()
    encoded = base64.b64encode(digest).decode("ascii").rstrip("=")
    return f"SHA256:{encoded}"


class _RuncrateAPIError(DeploymentStartupError):
    """Error raised when a Runcrate REST API request fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        outcome_unknown: bool = False,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.outcome_unknown = outcome_unknown


class _RuncrateAPIClient:
    """Async-friendly wrapper around Runcrate's REST v1 API backed by `requests`."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = _RUNCRATE_DEFAULT_API_BASE_URL,
        logger: logging.Logger | None = None,
    ):
        stripped_url = base_url.strip().rstrip("/")
        parsed = urllib.parse.urlparse(stripped_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            msg = f"Invalid Runcrate API base URL: {base_url!r}"
            raise ValueError(msg)
        self._base_url = stripped_url
        self._logger = logger or get_logger("rex-deploy")
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "User-Agent": f"swe-rex/{__version__}",
            }
        )

    async def close(self) -> None:
        await asyncio.to_thread(self._session.close)

    @staticmethod
    def _parse_error_payload(response: requests.Response) -> tuple[str | None, str | None]:
        try:
            payload = response.json()
        except ValueError:
            return None, None
        if not isinstance(payload, dict):
            return None, None
        error_obj = payload.get("error")
        if isinstance(error_obj, dict):
            raw_code = error_obj.get("code")
            raw_message = error_obj.get("message")
            code = raw_code.strip() if isinstance(raw_code, str) and raw_code.strip() else None
            message = raw_message.strip() if isinstance(raw_message, str) and raw_message.strip() else None
            return code, message
        raw_code = payload.get("code")
        raw_message = payload.get("message")
        code = raw_code.strip() if isinstance(raw_code, str) and raw_code.strip() else None
        if isinstance(raw_message, str) and raw_message.strip():
            message = raw_message.strip()
        elif isinstance(error_obj, str) and error_obj.strip():
            message = error_obj.strip()
        else:
            message = None
        return code, message

    def _request_sync(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = _DEFAULT_REQUEST_TIMEOUT,
        allowed_statuses: frozenset[int] = frozenset({200}),
    ) -> tuple[int, Any]:
        url = f"{self._base_url}{path}"
        try:
            response = self._session.request(
                method,
                url,
                params=params,
                json=json_body,
                timeout=timeout,
                allow_redirects=False,
            )
        except (requests.Timeout, requests.ConnectionError) as exc:
            msg = f"Runcrate API {method} {path} failed with network error: {exc}"
            raise _RuncrateAPIError(msg, outcome_unknown=True) from exc
        except requests.RequestException as exc:
            msg = f"Runcrate API {method} {path} failed: {exc}"
            raise _RuncrateAPIError(msg, outcome_unknown=False) from exc

        status = response.status_code
        if 300 <= status < 400:
            location = response.headers.get("Location", "")
            suffix = f" to {location}" if location else ""
            msg = f"Runcrate API {method} {path} returned unexpected redirect HTTP {status}{suffix}"
            raise _RuncrateAPIError(msg, status_code=status, outcome_unknown=False)

        if status in allowed_statuses:
            if status in {204, 404} or not response.content:
                return status, None
            try:
                return status, response.json()
            except ValueError as exc:
                msg = f"Runcrate API {method} {path} returned invalid JSON (HTTP {status})"
                raise _RuncrateAPIError(msg, status_code=status, outcome_unknown=False) from exc

        code, detail = self._parse_error_payload(response)
        outcome_unknown = status in {502, 504} and code is None
        snippet = detail or (response.text.strip()[:300] if response.text else "")
        code_part = f" ({code})" if code else ""
        detail_part = f": {snippet}" if snippet else ""
        msg = f"Runcrate API {method} {path} failed with HTTP {status}{code_part}{detail_part}"
        raise _RuncrateAPIError(msg, status_code=status, code=code, outcome_unknown=outcome_unknown)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = _DEFAULT_REQUEST_TIMEOUT,
        allowed_statuses: frozenset[int] = frozenset({200}),
    ) -> tuple[int, Any]:
        return await asyncio.to_thread(
            self._request_sync,
            method,
            path,
            params=params,
            json_body=json_body,
            timeout=timeout,
            allowed_statuses=allowed_statuses,
        )

    async def list_instance_types(
        self,
        *,
        gpu_type: str | None = None,
        gpu_count: int | None = None,
        region: str | None = None,
        include_community: bool = False,
        include_spot: bool = False,
    ) -> list[dict[str, Any]]:
        params: dict[str, str] = {}
        canonical_gpu = normalize_gpu_type(gpu_type)
        if canonical_gpu:
            params["gpu_type"] = canonical_gpu
        if gpu_count in _ALLOWED_API_GPU_COUNTS:
            params["gpu_count"] = str(gpu_count)
        normalized_region = _normalize_region(region)
        if normalized_region:
            params["region"] = normalized_region
        if include_community:
            params["include_community"] = "true"
        if include_spot:
            params["include_spot"] = "true"

        _, payload = await self._request("GET", "/api/v1/instances/types", params=params or None)
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            msg = "Unexpected response from Runcrate /api/v1/instances/types: missing 'data' list"
            raise _RuncrateAPIError(msg)
        return [item for item in data if isinstance(item, dict)]

    async def list_ssh_keys(self) -> list[dict[str, Any]]:
        _, payload = await self._request("GET", "/api/v1/ssh-keys")
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            msg = "Unexpected response from Runcrate /api/v1/ssh-keys: missing 'data' list"
            raise _RuncrateAPIError(msg)
        return [item for item in data if isinstance(item, dict)]

    async def create_ssh_key(self, *, name: str, public_key: str) -> tuple[str, bool]:
        """Upload an SSH public key, reusing an existing key on 409 fingerprint match.

        Returns:
            Tuple of ``(ssh_key_id, created_by_us)``.
        """
        clean_key = public_key.strip()
        try:
            _, payload = await self._request(
                "POST",
                "/api/v1/ssh-keys",
                json_body={"name": name, "public_key": clean_key},
                allowed_statuses=frozenset({200, 201}),
            )
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, dict) or not data.get("id"):
                msg = "Unexpected response from Runcrate POST /api/v1/ssh-keys: missing key ID"
                raise _RuncrateAPIError(msg)
            return str(data["id"]), True
        except _RuncrateAPIError as exc:
            if exc.status_code != 409:
                raise
            expected_fp = _ssh_public_key_fingerprint(clean_key)
            existing_keys = await self.list_ssh_keys()
            for item in existing_keys:
                if item.get("fingerprint") == expected_fp and item.get("id"):
                    self._logger.debug("Reusing existing Runcrate SSH key %s matching fingerprint.", item["id"])
                    return str(item["id"]), False
            msg = f"Runcrate SSH key conflict (HTTP 409) and no existing key matched fingerprint {expected_fp}"
            raise _RuncrateAPIError(msg, status_code=409) from exc

    async def delete_ssh_key(self, key_id: str) -> None:
        await self._request(
            "DELETE",
            f"/api/v1/ssh-keys/{_quote_path_id(key_id)}",
            allowed_statuses=frozenset({200, 204, 404}),
        )

    async def list_instances(self, *, search: str | None = None) -> list[dict[str, Any]]:
        params = {"search": search} if search else None
        _, payload = await self._request("GET", "/api/v1/instances", params=params)
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            msg = "Unexpected response from Runcrate /api/v1/instances: missing 'data' list"
            raise _RuncrateAPIError(msg)
        return [item for item in data if isinstance(item, dict)]

    async def create_instance(
        self,
        *,
        name: str,
        instance_type_id: str,
        ssh_key_id: str,
        expected_hourly_rate: float | None = None,
        template: str = "ubuntu-devbox",
        region: str | None = None,
        include_community: bool = False,
        include_spot: bool = False,
        eea_only: bool = False,
        max_runtime_minutes: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "name": name,
            "instance_type_id": instance_type_id,
            "ssh_key_id": ssh_key_id,
            "template": template,
        }
        if expected_hourly_rate is not None:
            body["expected_hourly_rate"] = expected_hourly_rate
        normalized_region = _normalize_region(region)
        if normalized_region:
            body["region"] = normalized_region
        if include_community:
            body["include_community"] = True
        if include_spot:
            body["include_spot"] = True
        if eea_only:
            body["eea_only"] = True
        if max_runtime_minutes is not None:
            body["max_runtime_minutes"] = max_runtime_minutes

        try:
            _, payload = await self._request(
                "POST",
                "/api/v1/instances",
                json_body=body,
                timeout=_CREATE_INSTANCE_TIMEOUT,
                allowed_statuses=frozenset({200, 201}),
            )
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, dict) or not data.get("id"):
                msg = "Unexpected response from Runcrate POST /api/v1/instances: missing instance ID"
                raise _RuncrateAPIError(msg)
            return data
        except _RuncrateAPIError as exc:
            if not exc.outcome_unknown:
                raise
            self._logger.warning(
                "Ambiguous error creating Runcrate instance %s (%s); checking if instance was created.",
                name,
                exc,
            )
            recovered = await self._recover_instance_by_name(name)
            if recovered is not None:
                self._logger.info(
                    "Recovered Runcrate instance %s (id=%s) after ambiguous create response.",
                    name,
                    recovered["id"],
                )
                return recovered
            raise

    async def _recover_instance_by_name(self, name: str) -> dict[str, Any] | None:
        try:
            candidates = await self.list_instances(search=name)
        except _RuncrateAPIError as exc:
            self._logger.warning("Failed to look up Runcrate instance %s during recovery: %s", name, exc)
            return None
        exact = [item for item in candidates if item.get("name") == name and item.get("id")]
        if not exact:
            return None
        for item in exact:
            if str(item.get("status", "")).lower() not in _TERMINAL_INSTANCE_STATES:
                return item
        return exact[0]

    async def get_instance_status(
        self,
        instance_id: str,
        *,
        timeout: float = _STATUS_POLL_TIMEOUT,
    ) -> dict[str, Any]:
        _, payload = await self._request(
            "GET",
            f"/api/v1/instances/{_quote_path_id(instance_id)}/status",
            timeout=timeout,
        )
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            msg = f"Unexpected response from Runcrate instance status for {instance_id}"
            raise _RuncrateAPIError(msg)
        return data

    async def get_instance(
        self,
        instance_id: str,
        *,
        timeout: float = _DEFAULT_REQUEST_TIMEOUT,
    ) -> dict[str, Any]:
        _, payload = await self._request(
            "GET",
            f"/api/v1/instances/{_quote_path_id(instance_id)}",
            timeout=timeout,
        )
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            msg = f"Unexpected response from Runcrate instance lookup for {instance_id}"
            raise _RuncrateAPIError(msg)
        return data

    async def delete_instance(self, instance_id: str) -> dict[str, Any] | None:
        """Delete an instance.

        Returns:
            ``None`` when terminated (200/204/404), or the response ``data`` dict when the
            instance is kept until its minimum paid window closes (HTTP 202).
        """
        status, payload = await self._request(
            "DELETE",
            f"/api/v1/instances/{_quote_path_id(instance_id)}",
            allowed_statuses=frozenset({200, 202, 204, 404}),
        )
        if status == 202:
            if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
                return payload["data"]
            return payload if isinstance(payload, dict) else {}
        return None


class RuncrateDeployment(AbstractDeployment):
    """Deployment running SWE-ReX on an on-demand Runcrate cloud VM over an SSH tunnel."""

    def __init__(
        self,
        *,
        logger: logging.Logger | None = None,
        **kwargs: Any,
    ):
        """Initialize a Runcrate deployment.

        Args:
            logger: Optional logger instance.
            **kwargs: Configuration fields forwarded to `RuncrateDeploymentConfig`.
        """
        self._config = RuncrateDeploymentConfig(**kwargs)
        self.logger = logger or get_logger("rex-deploy")
        self._hooks = CombinedDeploymentHook()
        self._runtime: RemoteRuntime | None = None
        self._client: _RuncrateAPIClient | None = None
        self._instance_id: str | None = None
        self._container_name: str | None = None
        self._created_ssh_key_id: str | None = None
        self._temp_dir: Path | None = None
        self._ssh_private_key_path: Path | None = None
        self._known_hosts_path: Path | None = None
        self._ssh_host: str | None = None
        self._ssh_port: int = 22
        self._local_port: int | None = None
        self._tunnel_process: subprocess.Popen[bytes] | None = None
        self._tunnel_stderr_path: Path | None = None
        self._poll_interval: float = 2.0
        self._ssh_poll_interval: float = 2.0

    def add_hook(self, hook: DeploymentHook) -> None:
        self._hooks.add_hook(hook)

    @classmethod
    def from_config(cls, config: RuncrateDeploymentConfig) -> Self:
        return cls(**config.model_dump())

    @property
    def instance_id(self) -> str | None:
        """The active Runcrate instance ID, or None if not started."""
        return self._instance_id

    @property
    def container_name(self) -> str | None:
        """The Docker container name running on the VM, or None for bare-VM mode or before start."""
        return self._container_name

    @property
    def runtime(self) -> RemoteRuntime:
        """Returns the runtime if running.

        Raises:
            DeploymentNotStartedError: If the deployment was not started.
        """
        if self._runtime is None:
            raise DeploymentNotStartedError()
        return self._runtime

    def _resolve_api_key(self) -> str:
        api_key = (self._config.api_key or os.environ.get("RUNCRATE_API_KEY", "")).strip()
        if not api_key:
            msg = "Runcrate API key is required. Set `api_key` or the `RUNCRATE_API_KEY` environment variable."
            raise DeploymentStartupError(msg)
        return api_key

    def _resolve_api_base_url(self) -> str:
        env_url = os.environ.get("RUNCRATE_API_BASE_URL", "").strip()
        if self._config.api_base_url == _RUNCRATE_DEFAULT_API_BASE_URL and env_url:
            return env_url.rstrip("/")
        return self._config.api_base_url

    @staticmethod
    def _get_token() -> str:
        return secrets.token_urlsafe(32)

    @staticmethod
    def _is_direct_ssh_vm_offer(offer: dict[str, Any]) -> bool:
        return (
            offer.get("deployment_type") == "vm"
            and not bool(offer.get("term_only"))
            and not bool(offer.get("port_mapped"))
        )

    def _select_offer(self, offers: list[dict[str, Any]]) -> dict[str, Any]:
        """Select the cheapest eligible direct-SSH on-demand VM offer."""
        if self._config.instance_type_id:
            for offer in offers:
                if offer.get("id") == self._config.instance_type_id:
                    if not self._is_direct_ssh_vm_offer(offer):
                        msg = (
                            f"Runcrate instance type {self._config.instance_type_id!r} is not an eligible "
                            "direct-SSH on-demand VM (requires deployment_type='vm', term_only=False, port_mapped=False)."
                        )
                        raise DeploymentStartupError(msg)
                    return offer
            msg = f"Runcrate instance type {self._config.instance_type_id!r} was not found in available offers."
            raise DeploymentStartupError(msg)

        eligible: list[dict[str, Any]] = []
        requested_gpu = normalize_gpu_type(self._config.gpu_type)
        for offer in offers:
            if not self._is_direct_ssh_vm_offer(offer):
                continue
            if not offer.get("id"):
                continue

            offer_gpu_count = int(offer.get("gpu_count") or 0)
            if self._config.gpu_count == 0:
                if offer_gpu_count != 0:
                    continue
            else:
                if offer_gpu_count != self._config.gpu_count:
                    continue
                if requested_gpu is not None:
                    offer_gpu_type = normalize_gpu_type(offer.get("gpu_type"))
                    if (offer_gpu_type or "").lower() != requested_gpu.lower():
                        continue

            if self._config.cpu_cores is not None and int(offer.get("cpu_cores") or 0) < self._config.cpu_cores:
                continue
            if self._config.memory_gb is not None and float(offer.get("memory_gb") or 0) < self._config.memory_gb:
                continue
            if self._config.storage_gb is not None and float(offer.get("storage_gb") or 0) < self._config.storage_gb:
                continue

            eligible.append(offer)

        if not eligible:
            msg = (
                "No eligible direct-SSH on-demand Runcrate VM offers matched the requested configuration "
                f"(gpu_type={self._config.gpu_type!r}, gpu_count={self._config.gpu_count}, "
                f"region={self._config.region!r}, cpu_cores={self._config.cpu_cores}, "
                f"memory_gb={self._config.memory_gb}, storage_gb={self._config.storage_gb})."
            )
            raise DeploymentStartupError(msg)

        eligible.sort(
            key=lambda item: float(item["hourly_rate"]) if item.get("hourly_rate") is not None else float("inf")
        )
        return eligible[0]

    async def _prepare_ssh_key(self, client: _RuncrateAPIClient, run_id: str) -> str:
        temp_dir = Path(tempfile.mkdtemp(prefix="swerex-runcrate-"))
        temp_dir.chmod(0o700)
        self._temp_dir = temp_dir
        if self._config.known_hosts_path is not None:
            known_hosts = Path(self._config.known_hosts_path).expanduser()
            if self._config.strict_host_key_checking == "yes" and not known_hosts.is_file():
                msg = f"SSH known_hosts file not found: {known_hosts}"
                raise DeploymentStartupError(msg)
            self._known_hosts_path = known_hosts
        else:
            self._known_hosts_path = temp_dir / "known_hosts"

        if self._config.ssh_key_id and self._config.ssh_private_key_path:
            private_key_path = Path(self._config.ssh_private_key_path).expanduser()
            if not private_key_path.is_file():
                msg = f"SSH private key file not found: {private_key_path}"
                raise DeploymentStartupError(msg)
            self._ssh_private_key_path = private_key_path
            self._created_ssh_key_id = None
            return self._config.ssh_key_id

        key_path = temp_dir / "id_ed25519"
        try:
            await asyncio.to_thread(
                subprocess.run,
                ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", f"swerex-{run_id}", "-f", str(key_path)],
                check=True,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            stderr = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc)
            msg = f"Failed to generate ephemeral SSH key with ssh-keygen: {stderr}"
            raise DeploymentStartupError(msg) from exc

        key_path.chmod(0o600)
        pub_key_path = key_path.with_suffix(".pub")
        public_key = pub_key_path.read_text(encoding="utf-8").strip()
        ssh_key_id, created_by_us = await client.create_ssh_key(name=f"swerex-{run_id}", public_key=public_key)
        self._ssh_private_key_path = key_path
        self._created_ssh_key_id = ssh_key_id if created_by_us else None
        return ssh_key_id

    async def _wait_for_instance_running(
        self,
        client: _RuncrateAPIClient,
        instance_id: str,
        *,
        deadline: float,
    ) -> dict[str, Any]:
        last_status = "unknown"
        while time.monotonic() < deadline:
            remaining_for_poll = max(1.0, deadline - time.monotonic())
            status_data = await client.get_instance_status(
                instance_id,
                timeout=min(_STATUS_POLL_TIMEOUT, remaining_for_poll),
            )
            status = str(status_data.get("status") or "").lower()
            last_status = status or last_status
            if status in _TERMINAL_INSTANCE_STATES:
                msg = f"Runcrate instance {instance_id} entered terminal state {status!r}."
                raise DeploymentStartupError(msg)
            if status == "running":
                remaining_for_get = max(1.0, deadline - time.monotonic())
                details = await client.get_instance(
                    instance_id,
                    timeout=min(_DEFAULT_REQUEST_TIMEOUT, remaining_for_get),
                )
                ssh_host = details.get("ssh_host") or details.get("ip") or status_data.get("ip")
                if ssh_host:
                    if not details.get("ssh_host") and not details.get("ip"):
                        details = {**details, "ip": ssh_host}
                    return details
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(self._poll_interval, remaining))

        msg = f"Timed out waiting for Runcrate instance {instance_id} to reach running state (last status: {last_status!r})."
        raise TimeoutError(msg)

    def _ssh_base_args(self, *, extra_options: list[str] | None = None) -> list[str]:
        if self._ssh_private_key_path is None or self._known_hosts_path is None or self._ssh_host is None:
            raise DeploymentNotStartedError()
        known_hosts = str(self._known_hosts_path)
        known_hosts_opt = (
            f'UserKnownHostsFile="{known_hosts}"'
            if any(char.isspace() for char in known_hosts)
            else f"UserKnownHostsFile={known_hosts}"
        )
        args = [
            "ssh",
            "-i",
            str(self._ssh_private_key_path),
            "-p",
            str(self._ssh_port),
            "-o",
            "BatchMode=yes",
            "-o",
            f"StrictHostKeyChecking={self._config.strict_host_key_checking}",
            "-o",
            known_hosts_opt,
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
        ]
        if extra_options:
            args.extend(extra_options)
        args.extend(["-l", self._config.ssh_user, "--", self._ssh_host])
        return args

    async def _run_ssh_command(self, remote_command: str, *, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
        cmd = [*self._ssh_base_args(), remote_command]
        return await asyncio.to_thread(
            subprocess.run,
            cmd,
            check=False,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )

    async def _wait_for_ssh_ready(self, *, deadline: float) -> None:
        last_error = ""
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                result = await self._run_ssh_command("true", timeout=min(15.0, max(1.0, remaining)))
                if result.returncode == 0:
                    return
                last_error = (result.stderr or result.stdout or f"exit code {result.returncode}").strip()
            except subprocess.TimeoutExpired:
                last_error = "SSH probe timed out"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(self._ssh_poll_interval, remaining))

        msg = f"Timed out waiting for SSH on {self._ssh_host}:{self._ssh_port}. Last error: {last_error}"
        raise TimeoutError(msg)

    def _get_swerex_shell_cmd(self, *, host: str, token: str) -> str:
        rex_bin = shlex.quote(REMOTE_EXECUTABLE_NAME)
        rex_pkg = shlex.quote(PACKAGE_NAME)
        rex_args = f"--host {shlex.quote(host)} --port {self._config.port} --auth-token {shlex.quote(token)}"
        pipx_setup = (
            "command -v pipx >/dev/null 2>&1 "
            "|| python3 -m pip install pipx "
            "|| python3 -m pip install --break-system-packages pipx "
            "|| (apt-get update -y && apt-get install -y pipx)"
        )
        return (
            f"if command -v {rex_bin} >/dev/null 2>&1; then "
            f"exec {rex_bin} {rex_args}; "
            f'else ({pipx_setup}) && export PATH="$HOME/.local/bin:$PATH" '
            f"&& exec pipx run --spec {rex_pkg} {rex_bin} {rex_args}; fi"
        )

    def _build_remote_start_cmd(
        self,
        *,
        token: str,
        gpu_type: str | None,
        gpu_count: int,
    ) -> str:
        if self._config.image is None:
            inner_cmd = self._get_swerex_shell_cmd(host="127.0.0.1", token=token)
            return f"nohup /bin/sh -c {shlex.quote(inner_cmd)} >/tmp/swerex-remote.log 2>&1 </dev/null &"

        assert self._container_name is not None
        gpu_args: list[str] = []
        if self._config.pass_gpus and gpu_count > 0:
            if _is_amd_gpu_type(gpu_type):
                gpu_args = ["--device", "/dev/kfd", "--device", "/dev/dri"]
            else:
                gpu_args = ["--gpus", "all"]

        inner_cmd = self._get_swerex_shell_cmd(host="0.0.0.0", token=token)
        docker_cmd = [
            "docker",
            "run",
            "-d",
            "--rm",
            "-p",
            f"127.0.0.1:{self._config.port}:{self._config.port}",
            *gpu_args,
            *self._config.docker_args,
            "--name",
            self._container_name,
            self._config.image,
            "/bin/sh",
            "-c",
            inner_cmd,
        ]
        return shlex.join(docker_cmd)

    def _start_ssh_tunnel(self, local_port: int) -> subprocess.Popen[bytes]:
        cmd = self._ssh_base_args(
            extra_options=[
                "-N",
                "-o",
                "ExitOnForwardFailure=yes",
                "-L",
                f"127.0.0.1:{local_port}:127.0.0.1:{self._config.port}",
            ]
        )
        if self._temp_dir is not None:
            stderr_path = self._temp_dir / "tunnel.stderr"
            self._tunnel_stderr_path = stderr_path
            with stderr_path.open("wb") as stderr_fh:
                return subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_fh,
                )
        self._tunnel_stderr_path = None
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    async def is_alive(self, *, timeout: float | None = None) -> IsAliveResponse:
        """Checks if the runtime and SSH tunnel are alive.

        Raises:
            DeploymentNotStartedError: If the deployment was not started.
            RuntimeError: If the SSH tunnel process has terminated unexpectedly.
        """
        if self._runtime is None or self._instance_id is None or self._tunnel_process is None:
            raise DeploymentNotStartedError()
        exit_code = self._tunnel_process.poll()
        if exit_code is not None:
            stderr_text = ""
            if self._tunnel_stderr_path is not None and self._tunnel_stderr_path.is_file():
                with contextlib.suppress(OSError):
                    raw = self._tunnel_stderr_path.read_bytes()
                    stderr_text = raw[-2048:].decode(errors="replace").strip()
            elif self._tunnel_process.stderr is not None:
                with contextlib.suppress(Exception):
                    stderr_text = self._tunnel_process.stderr.read().decode(errors="replace").strip()
            suffix = f": {stderr_text}" if stderr_text else ""
            msg = f"SSH tunnel process terminated unexpectedly with exit code {exit_code}{suffix}"
            raise RuntimeError(msg)
        return await self._runtime.is_alive(timeout=timeout)

    async def _wait_until_alive(self, timeout: float) -> None:
        probe_timeout = min(5.0, self._config.runtime_timeout)
        await _wait_until_alive(self.is_alive, timeout=timeout, function_timeout=probe_timeout)

    async def start(self) -> None:
        """Provision the Runcrate VM, launch swerex-remote, open the SSH tunnel, and connect the runtime."""
        if self._runtime is not None and self._instance_id is not None:
            self.logger.warning("Deployment is already started. Ignoring duplicate start() call.")
            return

        t0 = time.monotonic()
        deadline = t0 + self._config.startup_timeout
        run_id = uuid.uuid4().hex[:12]

        api_key = self._resolve_api_key()
        api_base_url = self._resolve_api_base_url()

        try:
            self._client = _RuncrateAPIClient(api_key=api_key, base_url=api_base_url, logger=self.logger)

            self._hooks.on_custom_step("Selecting Runcrate instance type")
            if self._config.instance_type_id:
                offers = await self._client.list_instance_types(
                    region=self._config.region,
                    include_community=self._config.include_community,
                    include_spot=self._config.include_spot,
                )
            else:
                offers = await self._client.list_instance_types(
                    gpu_type=self._config.gpu_type,
                    gpu_count=self._config.gpu_count if self._config.gpu_count in _ALLOWED_API_GPU_COUNTS else None,
                    region=self._config.region,
                    include_community=self._config.include_community,
                    include_spot=self._config.include_spot,
                )
            offer = self._select_offer(offers)
            selected_type_id = str(offer["id"])
            expected_hourly_rate: float | None = None
            raw_hourly_rate = offer.get("hourly_rate")
            if raw_hourly_rate is not None:
                parsed_rate = float(raw_hourly_rate)
                if math.isfinite(parsed_rate) and parsed_rate > 0:
                    expected_hourly_rate = parsed_rate
            self.logger.info(
                "Selected Runcrate instance type %s (gpu_type=%s, gpu_count=%s, hourly_rate=%s).",
                selected_type_id,
                offer.get("gpu_type"),
                offer.get("gpu_count"),
                expected_hourly_rate,
            )

            ssh_key_id = await self._prepare_ssh_key(self._client, run_id)

            self._hooks.on_custom_step("Creating Runcrate instance")
            instance_name = f"swerex-{run_id}"
            created = await self._client.create_instance(
                name=instance_name,
                instance_type_id=selected_type_id,
                ssh_key_id=ssh_key_id,
                expected_hourly_rate=expected_hourly_rate,
                template=self._config.template,
                region=self._config.region,
                include_community=self._config.include_community,
                include_spot=self._config.include_spot,
                eea_only=self._config.eea_only,
                max_runtime_minutes=self._config.max_runtime_minutes,
            )
            self._instance_id = str(created["id"])
            self.logger.info("Created Runcrate instance %s (name=%s).", self._instance_id, instance_name)

            self._hooks.on_custom_step("Waiting for Runcrate instance to run")
            details = await self._wait_for_instance_running(self._client, self._instance_id, deadline=deadline)
            ssh_host = details.get("ssh_host") or details.get("ip")
            if not ssh_host:
                msg = f"Runcrate instance {self._instance_id} is running but did not report an SSH host or IP."
                raise DeploymentStartupError(msg)
            self._ssh_host = _validate_ssh_host(str(ssh_host))
            self._ssh_port = int(details.get("ssh_port") or 22)
            gpu_type = details.get("gpu_type") or offer.get("gpu_type")
            gpu_count = int(
                details["gpu_count"] if details.get("gpu_count") is not None else (offer.get("gpu_count") or 0)
            )
            self.logger.info(
                "Runcrate instance %s is running at %s:%d.",
                self._instance_id,
                self._ssh_host,
                self._ssh_port,
            )

            self._hooks.on_custom_step("Waiting for SSH connection")
            ssh_deadline = min(deadline, time.monotonic() + self._config.ssh_connect_timeout)
            await self._wait_for_ssh_ready(deadline=ssh_deadline)

            self._hooks.on_custom_step("Starting SWE-ReX server on Runcrate instance")
            token = self._get_token()
            if self._config.image is not None:
                self._container_name = f"swerex-{run_id}"
            remote_cmd = self._build_remote_start_cmd(token=token, gpu_type=gpu_type, gpu_count=gpu_count)
            self.logger.debug("Starting remote server command: %s", remote_cmd.replace(token, "<redacted>"))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                msg = f"Startup timeout ({self._config.startup_timeout}s) exceeded before launching swerex-remote."
                raise TimeoutError(msg)
            try:
                launch_result = await self._run_ssh_command(remote_cmd, timeout=remaining)
            except subprocess.TimeoutExpired:
                msg = f"Timed out starting swerex-remote on Runcrate instance {self._instance_id}."
                raise TimeoutError(msg) from None
            if launch_result.returncode != 0:
                stderr = (launch_result.stderr or launch_result.stdout or "").strip().replace(token, "<redacted>")
                msg = f"Failed to start swerex-remote on Runcrate instance {self._instance_id}: {stderr}"
                raise DeploymentStartupError(msg)

            self._hooks.on_custom_step("Opening SSH tunnel")
            local_port = self._config.local_port or find_free_port()
            self._local_port = local_port
            self._tunnel_process = self._start_ssh_tunnel(local_port)

            self._hooks.on_custom_step("Starting runtime")
            self._runtime = RemoteRuntime(
                host="http://127.0.0.1",
                port=local_port,
                auth_token=token,
                timeout=self._config.runtime_timeout,
                logger=self.logger,
            )
            remaining = max(1.0, deadline - time.monotonic())
            await self._wait_until_alive(timeout=remaining)
            self.logger.info("Runcrate runtime started in %.2fs.", time.monotonic() - t0)
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        """Close the runtime, stop the SSH tunnel, terminate the Runcrate VM, and clean up ephemeral resources."""
        if self._runtime is not None:
            runtime = self._runtime
            self._runtime = None
            try:
                await asyncio.wait_for(runtime.close(), timeout=5.0)
            except Exception as exc:
                self.logger.warning("Failed to close remote runtime cleanly: %s", exc)

        if self._tunnel_process is not None:
            proc = self._tunnel_process
            self._tunnel_process = None
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        await asyncio.to_thread(proc.wait, 5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        await asyncio.to_thread(proc.wait, 5)
            except Exception as exc:
                self.logger.warning("Failed to terminate SSH tunnel cleanly: %s", exc)
            finally:
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        with contextlib.suppress(Exception):
                            stream.close()

        client = self._client
        self._client = None
        instance_id = self._instance_id
        self._instance_id = None
        key_id = self._created_ssh_key_id
        self._created_ssh_key_id = None

        if instance_id is not None and client is not None:
            try:
                kept = await client.delete_instance(instance_id)
                if kept is not None:
                    ends_at = kept.get("ends_at") or kept.get("paid_until")
                    suffix = f" at {ends_at}" if ends_at else ""
                    self.logger.info(
                        "Runcrate instance %s is within its minimum paid window and will stop automatically%s.",
                        instance_id,
                        suffix,
                    )
                else:
                    self.logger.info("Deleted Runcrate instance %s.", instance_id)
            except Exception as exc:
                self.logger.error("Failed to delete Runcrate instance %s: %s", instance_id, exc)

        if key_id is not None and client is not None:
            try:
                await client.delete_ssh_key(key_id)
                self.logger.debug("Deleted ephemeral Runcrate SSH key %s.", key_id)
            except Exception as exc:
                self.logger.warning("Failed to delete ephemeral Runcrate SSH key %s: %s", key_id, exc)

        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()

        if self._temp_dir is not None:
            temp_dir = self._temp_dir
            self._temp_dir = None
            with contextlib.suppress(Exception):
                shutil.rmtree(temp_dir, ignore_errors=True)

        self._container_name = None
        self._ssh_host = None
        self._ssh_port = 22
        self._ssh_private_key_path = None
        self._known_hosts_path = None
        self._tunnel_stderr_path = None
        self._local_port = None
