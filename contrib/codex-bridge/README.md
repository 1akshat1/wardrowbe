# codex-bridge

Turns a garment photo into a clean product image using `codex exec` and the ChatGPT
subscription Codex CLI is logged in with. Personal use. Standard library only.

Wardrowbe's image worker calls `POST /v1/render` when `CODEX_BRIDGE_URL` is set
(e.g. `http://host.docker.internal:8766`) with `CODEX_BRIDGE_TOKEN` matching `BRIDGE_TOKEN`.

Setup on the host:
1. `npm i -g @openai/codex`, then `codex login --device-auth` (log in as yourself).
2. Install the service per the header of `codex-bridge.service`; set `CODEX_BIN` to the
   absolute codex path and add its node bin dir to `PATH` in the env file.
3. `curl http://172.17.0.1:8766/health`

Renders share the Codex usage limit; when it is hit the bridge answers 429 `usage_limit`
with Codex's "try again at ..." text. Tests: `python3 -m unittest test_bridge.py`.
