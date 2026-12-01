# DEPENDENCIES — versions verified at v0.1 export (2026-12-01)

## Runtimes

- Python 3.12.3 (`python3 --version`)
- Node v24.22.1 (`node --version`), npm 10.9.4 (from the old machine's
  inventory; re-verify in the new environment)
- Go 1.25.0 (`~/.local/bin/go version` — `go` was **not** on the default
  shell `PATH` on the old machine; the runner's `start_daemon.sh` adds
  `$HOME/.local/bin:$HOME/.local/go/bin` to `PATH`)
- `ffmpeg` present at `/usr/bin/ffmpeg`
- `yt-dlp` and `wails` were **not** on `PATH` on the old machine — install
  them only if the product you restore needs them

## Python venv (runner venv, `pip list --format=freeze`)

```text
annotated-types==0.8.0
anyio==4.16.0
attrs==26.1.0
cffi==2.1.1
click==8.5.1
cryptography==50.0.2
h11==0.16.0
httpcore2==2.16.2
httpx2==2.16.2
idna==3.20
jsonschema==4.26.0
jsonschema-specifications==2025.9.1
mcp==2.3.0
mcp-types==2.3.0
opentelemetry-api==1.45.2
pip==24.0
pycparser==3.12
pydantic==2.14.4
pydantic_core==2.50.5
PyJWT==2.15.1
python-multipart==0.0.34
referencing==0.37.0
rpds-py==2026.9.1
sse-starlette==3.7.1
starlette==1.10.0
truststore==0.10.5
typing_extensions==4.16.0
typing-inspection==0.4.5
uvicorn==0.55.0
```

The MCP server needs the `mcp` package: the system python3 alone cannot
run the local-runner client — always use the venv python
(`<repo>/.venv/bin/python`).

## Known gap

Neither system python3 nor the runner venv had `pytest` at export time.
The 305/305 full-suite result is a **historical** pipeline report
(commit `38a2625`, 2026-12-01), not a result of this backup. Install test
dependencies in the new environment and run the suite there before
trusting it (M3 work).

## Other

- No `requirements.txt` / lockfile existed in the source repo at export;
  the freeze list above is the lock for v0.1. Project 6 should add a real
  lockfile.
- SSK execution node: InstaBox `agent-browser`, 4 CPU / 8 GB, 20 GB disk.
  The machine id is in `config.json` (`ssk_machine_id`); the API key is
  not in this repo.
