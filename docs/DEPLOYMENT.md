# Deployment guidance

Hardened ways to run the server. The server is stateless; credentials come from
the environment.

## Principles

- Pin the image by version, or by digest in production
  ([RELEASE_VERIFICATION.md](RELEASE_VERIFICATION.md)).
- Start with `MCP_ACCESS_LEVEL=read` and widen only when needed.
- Turn on `GH_PROJECT_SCOPE_LOCK=true` so the instance can touch one target.
- Give the token the smallest scopes that cover the tools in use
  ([CAPABILITIES.md](CAPABILITIES.md)). Use a separate token per instance.
- Keep tokens out of images, compose files and shell history. Use an env file
  with mode `0600`, or your platform's secret store that injects environment
  variables.

## stdio with Docker (single user)

```bash
docker run --rm -i --env-file /secure/path/.env \
  --read-only --tmpfs /tmp --tmpfs /home/mcp/.cache:uid=1000,gid=1000 \
  --cap-drop ALL --security-opt no-new-privileges \
  ghcr.io/jersonmartinez/mcp-github-projects:<version> python server.py
```

`--read-only` with a writable temporary cache keeps the metadata cache
ephemeral. If your runtime image uses another home directory, adjust the
`--tmpfs` path. Test the flags once with `verify_setup.py` before relying on
them.

## Streamable HTTP (shared service)

Set `MCP_TRANSPORT=streamable-http`. Every request must carry a bearer
credential; the server validates it on each call. See
[SETUP.md](SETUP.md#http-transport) for the variables.

- Bind to loopback or a private network and put a TLS-terminating reverse proxy
  in front. Do not expose the port directly to the internet.
- Set a client key and keep the rate limit and body limit at their defaults or
  lower.
- Run one instance per target and role rather than one broad instance.

## Compose hardening

```yaml
services:
  mcp:
    image: ghcr.io/jersonmartinez/mcp-github-projects:<version>
    env_file: [.env]
    read_only: true
    tmpfs: ["/tmp", "/home/mcp/.cache:uid=1000,gid=1000"]
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    restart: "no"
```

## Upgrades

Read the `CHANGELOG.md` section for the target version and
[STABILITY.md](STABILITY.md), pull the new pinned tag, run `verify_setup.py`,
then restart clients. Roll back by returning to the previous tag or digest.
