# Deploy Always-on Agent on the Mac mini

## Local development

From the checkout, install [uv](https://docs.astral.sh/uv/getting-started/installation/), run PostgreSQL, and start your Docker runtime. Run `uv sync --frozen`, `createdb always_on_agent_dev`, and `docker pull python:3.12-slim` once. Set `ANTHROPIC_API_KEY` in your local environment or the gitignored `.env`. The worker uses this key for live turns.

Then run `uv run agent dev` and open the URL it prints (by default `http://127.0.0.1:8788/`). Ctrl-C stops the web server and worker. This mode uses a separate database, a fake user, and a loopback-only port. **Never point a tunnel at the development port.**

For browser tests, create a separate `always_on_agent_test` database, run `uv run playwright install chromium`, then run `uv run pytest tests/test_web_browser.py`. The tests reset tables in `TEST_DATABASE_URL`; never point it at a database you want to keep.

## Production preparation

1. Run `uv sync --frozen`, start PostgreSQL and Docker, and make sure the production database exists (default: `createdb always_on_agent`). Pull `python:3.12-slim` if it is not already present. Both services use the same database; schema upgrades run at startup.
2. Copy `.env.example` to `.env` only if `.env` does not already exist. Set its permissions with `chmod 600 .env`. Edit it yourself; do not paste secrets into commands, screenshots, or a plist.
3. Set these variables. Use one consistent hostname in all the Cloudflare steps.

   | Variable | Value |
   | --- | --- |
   | `ANTHROPIC_API_KEY` | Worker-side Anthropic API key |
   | `DATABASE_URL` | Production PostgreSQL URL |
   | `PUBLIC_HOSTNAME` | Public hostname only, without `https://`, a port, or a path |
   | `WEB_PORT` | `8787` unless you choose a different local port |
   | `CF_ACCESS_TEAM_DOMAIN` | Your `TEAM.cloudflareaccess.com` team domain |
   | `CF_ACCESS_AUD` | Access application's audience tag, from the next section |
   | `ALLOWED_EMAILS` | Comma-separated invited email addresses, with no wildcards |
   | `USER_DAILY_BUDGET_USD`, `GLOBAL_DAILY_BUDGET_USD` | Explicit daily limits in USD |
   | `SANDBOX_NETWORK`, `SANDBOX_HIBERNATE` | `none`, `stop` |

   The web service binds to `127.0.0.1`. The only public route should be through the Access-protected tunnel. The app independently verifies Access tokens and its own allowlist. It does not trust an email header by itself.

## Cloudflare Access first

These steps are for the account owner. Use the Cloudflare dashboard yourself; do not share the account, tunnel token, or credentials.

1. Open **Cloudflare One → Access controls → Applications → Add an application → Self-hosted**.
2. Name the application, then **Add public hostname**. Enter `PUBLIC_HOSTNAME`. Leave the path empty so Access protects the page, API, and SSE stream. Use the desired session duration.
3. Add an **Allow** policy with **Include → Emails**. Enter each invited address. Choose your configured identity provider or enable One-time PIN if appropriate. Do not add a Bypass policy.
4. Save the application. Open its **Additional settings** and copy the **Application Audience (AUD) Tag** into `CF_ACCESS_AUD`. Get the team domain from Cloudflare One's team settings. The origin fetches the team's signing keys from `https://TEAM.cloudflareaccess.com/cdn-cgi/access/certs`; no Cloudflare API token is needed by the app.

See Cloudflare's [self-hosted app setup](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/) and [Access token validation](https://developers.cloudflare.com/cloudflare-one/identity/authorization-cookie/validating-json/).

## Install and check the app services

Choose **one** of the following. `RunAtLoad` starts each service when its job is loaded, and `KeepAlive` restarts it if it exits. Generated files contain no credentials. Do not install both sets with the same labels.

### Login services, for Docker or PostgreSQL that starts at login

Run these in your own logged-in terminal:

```sh
uv run python scripts/make_launchd.py /tmp/aoa-login-plists
mkdir -p "$HOME/Library/LaunchAgents"
for service in web worker; do
  label="com.always-on-agent.$service"
  install -m 600 "/tmp/aoa-login-plists/$label.plist" "$HOME/Library/LaunchAgents/$label.plist"
  launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/$label.plist"
  launchctl print "gui/$(id -u)/$label"
done
```

These jobs start **at login, not before login**. They fit a session-managed Docker runtime such as OrbStack on this Mac.

### Boot services, only if dependencies also work before login

Use this approach only if PostgreSQL and the Docker daemon are reachable by the service user before GUI login. The jobs can start at boot, but will not make a GUI-dependent runtime start at boot. Run the generator as the service user, not with `sudo`. Installation and loading are administrative actions for you to run:

```sh
uv run python scripts/make_launchd.py /tmp/aoa-boot-plists --boot
for service in web worker; do
  label="com.always-on-agent.$service"
  sudo install -o root -g wheel -m 644 "/tmp/aoa-boot-plists/$label.plist" "/Library/LaunchDaemons/$label.plist"
  sudo launchctl bootstrap system "/Library/LaunchDaemons/$label.plist"
  sudo launchctl print "system/$label"
done
```

Logs are in `~/Library/Logs/AlwaysOnAgent/`. Check `http://127.0.0.1:8787/healthz` locally (using your `WEB_PORT`); it should return `{"ok":true}`. The origin `/` without an Access assertion should return `401` after configuration is complete. To test crash recovery, inspect each job with `launchctl print`, send `SIGTERM` to that job with `launchctl kill SIGTERM <domain>/<label>`, and confirm it comes back with a new PID. For boot validation, check service, database, and Docker readiness before anyone signs into the Mac. Do not reboot solely to repeat a smoke test unless you are ready for an interruption.

## Publish the tunnel route

1. In **Cloudflare One → Networks → Connectors → Cloudflare Tunnels**, select an existing healthy tunnel whose connector runs on this Mac. If you need a separate tunnel, choose **Create a tunnel → Cloudflared**, then follow Cloudflare's macOS connector installation instructions. Treat the connector token as a secret. Don't replace an existing `cloudflared` service just to add this hostname.
2. Open the tunnel's **Routes → Add route → Published application**. Set the public hostname to exactly `PUBLIC_HOSTNAME`. Set the service type to **HTTP** and the origin URL to `127.0.0.1:8787`, substituting your `WEB_PORT`. Leave **HTTP Host Header** unset so the origin sees the public hostname.
3. Save. In a full Cloudflare DNS setup the route creates the DNS record for you. If your zone uses partial DNS, follow Cloudflare's instructions for the CNAME. Do not set up a WAN port forward. If you use Cache Rules, exclude this hostname from forced caching, especially `/api/stream`.

See Cloudflare's [tunnel and published application setup](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/get-started/create-remote-tunnel/).

## Verify and operate

- Use a private browser window and visit `https://<PUBLIC_HOSTNAME>/`. You should be prompted to sign in before seeing the app. With an invited email, send a small task and watch for live model text, a tool card, and the final status. A fresh window for a non-invited identity should be rejected.
- Use a second invited account to check it cannot open the first user's conversation URL. Do not copy private conversation text into logs.
- If Access login works but the origin refuses it, compare the team domain, AUD, and email allowlist, then inspect the web log. If sends remain queued, check the worker and Docker runtime. An app budget rejection returns `402` with a daily reset explanation; an upstream provider credit rejection is a separate issue.
- To move to a new hostname, configure the new Access hostname and tunnel route, change `PUBLIC_HOSTNAME` (and `CF_ACCESS_AUD` if you created a new app), restart the web service, and verify before removing the old route. No code change is required.
