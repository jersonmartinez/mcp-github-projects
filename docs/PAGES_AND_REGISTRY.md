# GitHub Pages and MCP Registry: owner setup

The repository ships the site (`site/`), the Pages workflow
(`.github/workflows/pages.yaml`) and a registry manifest (`server.json`).
Merging them changes nothing public until the repository owner performs the
steps below. A workflow cannot do these with the default `GITHUB_TOKEN`.

## Local checks

```bash
python3 scripts/check_site.py          # site, SVGs, EN/ES parity, server.json
python3 -m http.server -d site 8000    # preview at http://localhost:8000
```

The site is plain HTML and CSS with self-contained SVG diagrams. It has no build
step, no JavaScript, no external fonts and no third-party requests.

## Enable Pages (owner only)

1. Repository **Settings → Pages → Build and deployment → Source: GitHub Actions**.
2. Optionally restrict the `github-pages` environment to the `main` branch
   (**Settings → Environments**).
3. Create the repository variable `PAGES_ENABLED` with value `true`
   (**Settings → Secrets and variables → Actions → Variables**).
4. Run the **Pages** workflow once (`workflow_dispatch`) or merge a change under
   `site/`.

Until step 3, the deploy job is skipped and the validation job still runs, so
`main` stays green. A custom domain, if wanted, is configured in the same
settings page and needs DNS records.

## Registry publication (owner only)

The manifest `server.json` follows the MCP Registry schema. Publishing needs the
owner's identity and cannot be delegated.

1. Bump `version` and the OCI tag in `server.json` to a released version
   (see [RELEASE_VERIFICATION.md](RELEASE_VERIFICATION.md)).
2. The registry verifies OCI images through the image label
   `io.modelcontextprotocol.server.name`, which must equal the manifest `name`.
   The Dockerfile sets it for images built from this version on; older images
   do not carry it.
3. Install the registry `mcp-publisher` CLI and authenticate with GitHub as the
   owner of the `io.github.<owner>/` namespace, then run `mcp-publisher publish`.
   Follow the current [registry quickstart](https://modelcontextprotocol.io/registry/quickstart).

## Other owner-controlled settings

Required status checks on `main` (add the **Pages / Validate and package site**
check once it has run), approving workflow runs from forks, and the release
labelling policy are repository settings and are not changed by this
repository's files.
