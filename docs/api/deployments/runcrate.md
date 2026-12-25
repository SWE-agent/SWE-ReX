# Runcrate Deployment

Run SWE-ReX environments on [Runcrate](https://www.runcrate.ai), an AI cloud.

`RuncrateDeployment` provisions an on-demand direct-SSH VM on Runcrate, launches `swerex-remote` bound strictly to `127.0.0.1` (inside a Docker container by default, or directly on the VM when `image=None`), and connects `RemoteRuntime` over an authenticated local SSH tunnel. No additional Python packages beyond core `swe-rex` are required.

## Usage

Set `RUNCRATE_API_KEY` in your environment (or pass `api_key` explicitly):

```bash
export RUNCRATE_API_KEY="your-api-key"
```

```python
import asyncio
from swerex.deployment.config import RuncrateDeploymentConfig
from swerex.runtime.abstract import Command


async def main():
    config = RuncrateDeploymentConfig(
        image="python:3.11",
        gpu_type="H100",
        gpu_count=1,
    )
    deployment = config.get_deployment()
    await deployment.start()
    try:
        result = await deployment.runtime.execute(Command(command=["nvidia-smi"]))
        print(result.stdout)
    finally:
        await deployment.stop()


asyncio.run(main())
```

To run `swerex-remote` directly on a CPU VM without Docker, leave `gpu_type=None` (`gpu_count=0`) and set `image=None`.

::: swerex.deployment.runcrate.RuncrateDeployment
