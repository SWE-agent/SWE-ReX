Install the optional dependency with `pip install 'swe-rex[sandboxplease]'` and set
`SANDBOXPLEASE_API_KEY` to your SandboxPlease API key.

Use `type: sandboxplease` in the deployment configuration. The deployment requires a
provider with internet access, public ports, and background processes. The public
port serves the SWE-ReX runtime, which requires a per-deployment token.

By default, the deployment uses the SandboxPlease base template. Set `image` to
request a public container image. If no eligible provider can run that image,
the deployment logs a warning and uses the default template. Images need Bash and
either `swerex-remote` or Python 3 with `venv` and access to PyPI.

::: swerex.deployment.sandboxplease.SandboxPleaseDeployment
