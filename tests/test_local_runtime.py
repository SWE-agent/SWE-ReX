import os
import select
import shlex
import sys
from pathlib import Path

import pytest

from swerex.exceptions import CommandTimeoutError
from swerex.runtime.abstract import Command, ReadFileRequest, UploadRequest
from swerex.runtime.local import LocalRuntime


@pytest.fixture
def local_runtime():
    return LocalRuntime()


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups and FIFOs")
@pytest.mark.parametrize("shell", [False, True], ids=["exited-parent", "waiting-shell"])
async def test_execute_timeout_stops_descendants(local_runtime: LocalRuntime, tmp_path: Path, shell: bool):
    # Only the worker opens the FIFO. EOF proves it released the descriptor,
    # even if the orphan is still waiting to be reaped.
    fifo = tmp_path / "worker"
    os.mkfifo(fifo)
    worker = [
        sys.executable,
        "-c",
        "import time; f = open('worker', 'wb', buffering=0); f.write(b'ready'); time.sleep(5)",
    ]
    if shell:
        command = f"{shlex.join(worker)} & wait"
    else:
        # The direct child exits, but the worker keeps the captured stdout open.
        command = [sys.executable, "-c", "import subprocess, sys; subprocess.Popen(sys.argv[1:])", *worker]

    with os.fdopen(os.open(fifo, os.O_RDONLY | os.O_NONBLOCK), "rb", buffering=0) as reader:
        with pytest.raises(CommandTimeoutError):
            await local_runtime.execute(Command(command=command, shell=shell, cwd=str(tmp_path), timeout=1))
        assert reader.read(5) == b"ready"
        assert select.select([reader], [], [], 1)[0], "worker still running after timeout"
        assert reader.read(1) == b""


async def test_upload_file(local_runtime: LocalRuntime, tmp_path: Path):
    file_path = tmp_path / "source.txt"
    file_path.write_text("test")
    tmp_target = tmp_path / "target.txt"
    await local_runtime.upload(UploadRequest(source_path=str(file_path), target_path=str(tmp_target)))
    assert (await local_runtime.read_file(ReadFileRequest(path=str(tmp_target)))).content == "test"


async def test_upload_directory(local_runtime: LocalRuntime, tmp_path: Path):
    dir_path = tmp_path / "source_dir"
    dir_path.mkdir()
    (dir_path / "file1.txt").write_text("test1")
    (dir_path / "file2.txt").write_text("test2")
    tmp_target = tmp_path / "target_dir"
    await local_runtime.upload(UploadRequest(source_path=str(dir_path), target_path=str(tmp_target)))
    assert (await local_runtime.read_file(ReadFileRequest(path=str(tmp_target / "file1.txt")))).content == "test1"
    assert (await local_runtime.read_file(ReadFileRequest(path=str(tmp_target / "file2.txt")))).content == "test2"
