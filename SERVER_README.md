# Production Hosting (revenuemindproai.com)

## Overview
The **Shopify AI Blog System** runs on the M5 behind Cloudflare Tunnel. AWS
continues to host the separate RevenueMindProAI website and other sites.

## M5 production — migrated 24 October 2026

The Shopify AI Blog System now runs on the M5. Its public URL remains
`https://revenuemindproai.com:8443`; Shopify OAuth callbacks, webhooks and app
proxy configuration were not changed. Cloudflare Tunnel carries traffic to the
M5's loopback-only Caddy proxy on port 8787. The ordinary port-443 website still
runs on AWS, reached through that same M5 proxy over verified HTTPS. Therefore
both public routes depend on the M5 being awake, online and logged in.

Cloudflare account: `b2967eee2560b13b7e1761c466e7a067`.
Tunnel: `m5-shopify-blog` (`a46d228b-465e-4038-adc4-115528e699a6`).
The apex DNS record is now a proxied CNAME to
`a46d228b-465e-4038-adc4-115528e699a6.cfargotunnel.com` (previously a proxied A
record pointing to `18.134.80.37`). The diagnostic hostname
`m5-origin.revenuemindproai.com` uses the same tunnel. Other DNS records are
unchanged. The tunnel has four connections to Cloudflare's London locations.

### Runtime and automatic startup

Private runtime: `/Users/joebains/shopify-ai-blog-system/.runtime/m5/`.
Production source and data: its `release/` directory, source commit `305cefc`.
Python dependencies match AWS; Node is 22.22.2. The runtime and credential files
are ignored by Git. The token is in `tunnel.token`, mode 0600, and is passed by
file path rather than command-line value. Do not print, commit or share it.

The following launch agents live in `~/Library/LaunchAgents/` and restart on
failure and on user login:

- `com.joebains.shopify-blog.frontend`: `127.0.0.1:3001`.
- `com.joebains.shopify-blog.backend`: `127.0.0.1:4000`, production mode.
- `com.joebains.shopify-blog.scheduler`: scheduled publishing and scans.
- `com.joebains.shopify-blog.proxy`: Caddy on `127.0.0.1:8787`.
- `com.joebains.shopify-blog.tunnel`: Cloudflare connector, metrics on
  `127.0.0.1:20241`.

They do not start before login after a reboot; FileVault/login must be completed
for unattended recovery. Frontend and backend startup after a reboot was
verified during migration. Logs are in `.runtime/m5/logs/` and backend application
logs are in `.runtime/m5/release/ai-blog-generator-python-server/logs/`.
`SCHEDULER_ENABLED` gates scheduler startup.

### Validation and AWS resources

Verified after the DNS switch:

- Existing app URL: HTTP 200 with `X-Shopify-Origin: m5`.
- Existing standard HTTPS website: HTTP 200.
- Backend health: HTTP 200, production mode.
- Public quiz read through frontend and backend: HTTP 200.
- Real Shopify storefront `/apps/wellness-quiz` proxy: HTTP 200 and expected JSON.
- Migrated offline Shopify session: authenticated read-only shop API returned 200.
- Invalid webhook signature: rejected with HTTP 401.
- Both SQLite databases: integrity check passed before final restore.
- Scheduler: startup logged against the final M5 database; AWS scheduler absent.

AWS frontend, backend, scheduler and this app's Caddy proxy are stopped. Ports
3001, 4000 and 8443 are no longer listening on AWS. nginx and the separate
Next.js websites on ports 3000/3002 remain active. Available memory increased
from 628 MiB immediately before cutover to 817 MiB after cleanup; used memory
fell from 1277 MiB to 1088 MiB and used swap from 249 MiB to 171 MiB.

Existing RSS routes pointing at port 18090 were already unavailable before this
migration. They remain configured but no RSS service was moved or invented.

### Data and rollback

The AWS writers were stopped before the final online SQLite backups were taken.
The final archive is `.runtime/m5/snapshots/final.tar.gz`; the earlier staging
snapshot and pre-restore local state are retained in the same private directory.
Five saved landing-page output paths were remapped to the M5 release directory.
The AWS copy is preserved, but is now stale as the M5 accepts writes.

Do not simply point DNS back at AWS or restart its scheduler. For rollback:
stop new writes and the M5 scheduler, stop app services, take fresh SQLite
backups, transfer current data/files back to AWS, reverse the saved output path
mapping, verify database integrity, and only then restore AWS services and DNS.
Never enable both schedulers. AWS has `.m5-migrated` and a service-manager guard
to prevent accidental restart; its previous manager is retained there as
`ai-blog-generator-python-server/service.sh.before-m5.bak`. These guards must
only be lifted as part of a deliberate, data-aware rollback. The AWS deploy
script and `service.sh` were removed from this repository on 28 November 2026;
they are in Git history (last present in commit `1888bdc`) if a rollback ever
needs them.

### Future deployment

The development checkout is separate from the running release, so editing
source does not silently change production. Ship with
`.runtime/m5/venv/bin/python scripts/m5/deploy-release.py --plan`, then
`--deploy` (it needs a local frontend build first: `cd ai-blog-generator-app &&
npm run build`); `--rollback <backup-dir>` undoes a deploy. Never build the
frontend from the production release directory.

For a release with dependency or schema changes, validate its Python and
Node dependencies, and preserve the live `.env` files, SQLite databases,
generated output and tunnel configuration. Pause scheduled/background work and
take fresh database backups before applying any migrations or swapping code.
Restart the M5 frontend/backend launch agents, run the public validation above,
and resume the M5 scheduler only after checks pass. Do not use `npm run dev`
to manage these production processes. A dependency or schema
change requires its own tested deployment; do not overwrite the production
release with a development database.

To restart one service after a reviewed update, use e.g.
`launchctl kickstart -k gui/$(id -u)/com.joebains.shopify-blog.frontend`.
To stop a service for maintenance, use `launchctl bootout` with its label; to
start it again, use `launchctl bootstrap` with the installed plist path.

Migration helpers are in `scripts/m5/`. The proxy's source configuration is
`scripts/m5/Caddyfile`; its active copy is `.runtime/m5/Caddyfile`. The snapshot
helper streams secrets and must always be redirected into a private archive,
never printed to the terminal. No automatic off-machine backup schedule was
created by this migration; the retained cutover snapshot is a point-in-time copy.

## Update 19 November 2026: the website no longer passes through the M5

The apex DNS record is a proxied A record to AWS (`18.134.80.37`) again. Port 8443 still reaches this
app on the M5: the Cloudflare Worker `revenuemind-port-split` (route `revenuemindproai.com/*`) resolves
port-8443 requests to `m5-origin.revenuemindproai.com`, i.e. into the tunnel `m5-shopify-blog`, with the
`Host` header unchanged. Caddy's `@website` pass-through to AWS is now unused. Only this app depends on
the M5 being awake. Details and rollback: `~/revenuemindproai/scripts/split_main_site_from_m5.py` and
`~/revenuemindproai/docs/PUBLIC_WEBSITES_HOSTING.md`.
