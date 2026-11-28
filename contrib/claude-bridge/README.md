# claude-bridge

A tiny OpenAI-compatible `/v1/chat/completions` server that answers each request by running
the local `claude -p` CLI. It lets a self-hosted app that speaks the OpenAI API (here:
Wardrowbe) use the Claude subscription logged in to Claude Code on the same machine.

**Personal use only.** It runs your own subscription for your own app. Don't expose it to
other people or run heavy volume; for that, use an Anthropic API key with Claude's
OpenAI-compatible endpoint (`https://api.anthropic.com/v1/`) instead.

Standard library only (Python 3.10+). No dependencies.

## Run

```bash
claude auth login          # once, interactively: the bridge uses this login
python3 bridge.py          # listens on 127.0.0.1:8765
```

Point the app at it: `AI_BASE_URL=http://localhost:8765/v1`, model `haiku` (or `sonnet`/`opus`),
any API key value (or `BRIDGE_TOKEN` if you set one).

| Env var | Default | Meaning |
|---|---|---|
| `BRIDGE_HOST` | `127.0.0.1` | Bind address. Use the Docker bridge IP or `0.0.0.0` + `BRIDGE_TOKEN` when the app runs in containers |
| `BRIDGE_PORT` | `8765` | Port |
| `BRIDGE_TOKEN` | unset | Require `Authorization: Bearer <token>` |
| `BRIDGE_CONCURRENCY` | `1` | Max simultaneous `claude` processes |
| `BRIDGE_TIMEOUT` | `240` | Seconds per call |
| `BRIDGE_MODELS` | `haiku,sonnet,opus` | Served by `/v1/models`; the first is the default |
| `CLAUDE_BIN` | `claude` | CLI path |

## How a request runs

1. System/developer messages are appended to a fixed backend system prompt.
2. Base64 `image_url` parts are written to a fresh temp dir (`image1.jpg`, ...), named in the prompt.
3. `claude -p --model <m> --output-format json --tools Read --allowedTools Read --strict-mcp-config --setting-sources "" --disable-slash-commands --no-session-persistence` runs in that dir.
4. The CLI's `result` becomes `choices[0].message.content`. The temp dir is deleted.

Supported: text and base64 images in user messages, multi-turn (flattened into a transcript),
`/v1/models`, `/health`. Ignored: temperature, logprobs, reasoning_effort, response_format.
Rejected: streaming, remote image URLs, audio/file parts.

`--bare` can't be used: it accepts only an API key and never reads the subscription login.

## Run as a service (Linux, e.g. Raspberry Pi with Docker)

See `claude-bridge.service` and `bridge.env.example`. Bind `BRIDGE_HOST` to the Docker host
bridge (`172.17.0.1`) and set `BRIDGE_TOKEN`. In Wardrowbe's `.env` set
`AI_BASE_URL=http://host.docker.internal:8765/v1` and `AI_API_KEY=<BRIDGE_TOKEN>`; the backend
and worker containers already map `host.docker.internal` to the host gateway.

## Test

```bash
python3 -m unittest -v test_bridge     # fake CLI, no auth needed
```
