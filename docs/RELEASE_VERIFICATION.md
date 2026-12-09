# Reproducible versions, tags and image verification

How to know exactly which code you are running, and how to pin it. The release
process itself is in [RELEASING.md](RELEASING.md); this page is for consumers
and maintainers who need to verify the result.

## Where the version lives

| Place | Role |
|---|---|
| `core/version.py` (`VERSION`) | Single source of truth, reported by `server_info` |
| `CHANGELOG.md` | One `## [X.Y.Z]` section per release |
| Git tag `vX.Y.Z` | Annotated tag on the release commit `chore(release): vX.Y.Z` |
| GHCR image | `ghcr.io/jersonmartinez/mcp-github-projects` tagged `X.Y.Z`, `X.Y`, `latest` |
| `server.json` | MCP Registry manifest; version and OCI tag must match each other |

Do not edit these by hand in a feature pull request. Put user-visible notes under
`## [Unreleased]` in `CHANGELOG.md`; the release automation moves them.

## Pin what you deploy

Use the exact version tag, or better, the digest:

```bash
docker pull ghcr.io/jersonmartinez/mcp-github-projects:1.11.4
docker inspect --format '{{index .RepoDigests 0}}' ghcr.io/jersonmartinez/mcp-github-projects:1.11.4
```

Then reference `ghcr.io/jersonmartinez/mcp-github-projects@sha256:<digest>` in
your client configuration. `latest` and `X.Y` move; `X.Y.Z` is intended to be
immutable.

## Verify a release

```bash
# 1. The tag exists and points at the release commit
git fetch --tags https://github.com/jersonmartinez/mcp-github-projects.git
git show --stat vX.Y.Z

# 2. The version in that tree matches the tag
git show vX.Y.Z:core/version.py | grep VERSION

# 3. The changelog has a section for it
git show vX.Y.Z:CHANGELOG.md | grep -n '^## \[X.Y.Z\]'

# 4. The image reports the same version
docker run --rm --env-file .env ghcr.io/jersonmartinez/mcp-github-projects:X.Y.Z \
  python3 -c "from core.version import VERSION; print(VERSION)"
```

Release images are published with an SBOM and build provenance attestation
(`docker buildx imagetools inspect <image> --format '{{json .Provenance}}'`).
Review the attestation against the release workflow run linked from the GitHub
release.

## Rebuild from a tag

```bash
git clone --branch vX.Y.Z --depth 1 https://github.com/jersonmartinez/mcp-github-projects.git
cd mcp-github-projects
docker build -t mcp-github-projects:X.Y.Z .
```

The Dockerfile pins the base image by digest and installs dependencies from
hash-locked files, so a rebuild uses the same inputs. Bit-for-bit identical
layers are not guaranteed.

## Maintainer notes

- Add a `release:*` label to every pull request. Use `release:none` for
  documentation, site and CI-only changes that users need not pull.
- Releases are cut by `release-automation.yaml` after merge. Do not push tags by
  hand.
- When publishing to the MCP Registry, bump `server.json` (`version` and the OCI
  tag in `packages[0].identifier`) to the released version first.
  `python3 scripts/check_site.py` fails if they disagree.
