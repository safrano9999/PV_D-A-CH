---
name: fly-cloudflare-tunnel-origin-lockdown
description: Use when moving a Fly.io app behind a Cloudflare Tunnel so Cloudflare becomes the intended public entrypoint and the Fly origin becomes private/Flycast-only. Covers tunnel app setup, the TUNNEL_TOKEN process fix, private Flycast IP allocation, public hostname routing in Cloudflare, and safe release of public Fly IPs.
---

# Fly + Cloudflare Tunnel Origin Lockdown

Use this skill when a Fly.io app should no longer be exposed directly as the primary public origin and instead should sit behind a Cloudflare Tunnel.

This skill is generic. Replace these placeholders:
- `APP_NAME`: the Fly app that serves the real application
- `TUNNEL_APP_NAME`: the Fly app that runs `cloudflared`
- `PUBLIC_HOSTNAME`: the public hostname users should visit
- `TUNNEL_TOKEN`: the Cloudflare connector token

## Goal

Target state:
- users visit `https://PUBLIC_HOSTNAME`
- Cloudflare Tunnel is the intended public entrypoint
- the real Fly app uses private/Flycast ingress
- public Fly IPs can be released from the real app after validation

## Critical gotcha

Do **not** start `cloudflared` on Fly with a process command like:

```toml
[processes]
app = "tunnel run --token ${TUNNEL_TOKEN}"
```

or:

```toml
[processes]
app = "tunnel --no-autoupdate run --token ${TUNNEL_TOKEN}"
```

That can result in the literal placeholder being passed through instead of the real secret value.

Use this instead:

```toml
[processes]
app = "tunnel run"
```

And set `TUNNEL_TOKEN` as a Fly secret on the tunnel app.

Healthy tunnel logs should include:
- `Starting tunnel tunnelID=...`
- `Environmental variables map[TUNNEL_TOKEN:*****]`
- `Registered tunnel connection ...`

## Required configs

### Tunnel app config

The tunnel app config should look conceptually like this:

```toml
app = "TUNNEL_APP_NAME"

[build]
  image = "cloudflare/cloudflared:latest"

[processes]
  app = "tunnel run"
```

### Private origin config

The real app should have a private/Flycast-oriented config that keeps:
- the same app name as the real app
- `internal_port` set to the app's listen port
- `force_https = false` for the Flycast HTTP origin path

Conceptually:

```toml
app = "APP_NAME"

[http_service]
  internal_port = 8080
  force_https = false
```

Replace `8080` with the real internal listen port if needed.

## Sequence

Follow this order.

### 1. Create or verify the tunnel app config

Use:

```toml
[build]
  image = "cloudflare/cloudflared:latest"

[processes]
  app = "tunnel run"
```

### 2. Launch the tunnel app if it does not exist

```bash
fly launch --name TUNNEL_APP_NAME --region <REGION> --copy-config --config <PATH_TO_TUNNEL_TOML>
```

### 3. Set the connector token on the tunnel app

Use the naked connector token from Cloudflare. Do not use:
- the whole example install command
- a tunnel UUID
- a JSON credentials file

```bash
fly secrets set TUNNEL_TOKEN='PASTE_CONNECTOR_TOKEN_HERE' -a TUNNEL_APP_NAME
```

### 4. Deploy the tunnel app

```bash
fly deploy -c <PATH_TO_TUNNEL_TOML> -a TUNNEL_APP_NAME
```

### 5. Verify tunnel app logs

```bash
fly logs -a TUNNEL_APP_NAME
```

Healthy signs:
- `Starting tunnel tunnelID=...`
- `Environmental variables map[TUNNEL_TOKEN:*****]`
- `Registered tunnel connection ...`

Warnings about ICMP proxy or UDP buffer size are usually acceptable.

### 6. Allocate a private Flycast IPv6 on the real app

```bash
fly ips allocate-v6 --private -a APP_NAME
```

Check the IP set:

```bash
fly ips list -a APP_NAME
```

You want to see:
- existing public IPs
- one new private ingress IPv6

### 7. Deploy the real app with private/Flycast config

Run deploy from the project directory that actually contains the Dockerfile, unless the build section points elsewhere.

```bash
fly deploy -c <PATH_TO_PRIVATE_TOML> -a APP_NAME
```

If Fly says there is no Dockerfile or build config, you are likely deploying from the wrong working directory.

### 8. Create the public hostname route in Cloudflare

In Cloudflare Zero Trust, create the tunnel route/public hostname for:
- hostname: `PUBLIC_HOSTNAME`
- service type: `HTTP`
- service URL: `APP_NAME.flycast:80`

Use the Flycast hostname of the real app, not the public `fly.dev` hostname.

### 9. Remove conflicting DNS records if Cloudflare complains

If Cloudflare says the hostname already exists, remove any old DNS records that were manually pointing the hostname at Fly.

Typically that means deleting:
- existing `A` record for the hostname
- existing `AAAA` record for the hostname

Then create the tunnel route again.

### 10. Validate end-to-end

Before releasing public Fly IPs, confirm all of these:
- tunnel app logs show registered connections
- Cloudflare route exists
- `https://PUBLIC_HOSTNAME` works
- the real app still has its private Flycast IP

### 11. Release public Fly IPs from the real app

Only after the tunnel path works:

```bash
fly ips list -a APP_NAME
fly ips release <PUBLIC_IP_1> -a APP_NAME
fly ips release <PUBLIC_IP_2> -a APP_NAME
```

Do not release the private Flycast IP.

## Validation checklist

The migration is successful when:
- `fly logs -a TUNNEL_APP_NAME` shows tunnel connections registered
- the Cloudflare route exists for `PUBLIC_HOSTNAME`
- `https://PUBLIC_HOSTNAME` serves the application
- `fly ips list -a APP_NAME` still shows the private ingress IP
- the old public Fly IPs are gone

## Operational notes

- Public HTTPS terminates at Cloudflare.
- The origin hop from Cloudflare Tunnel to Flycast can be plain HTTP.
- The real app must stay bound to `0.0.0.0` on its internal listen port.

## Common failures

### Tunnel token looks invalid

Check first:
- the process command is exactly `tunnel run`
- `TUNNEL_TOKEN` was set on the tunnel app as a Fly secret
- the copied token is the raw connector token only

### Tunnel app keeps stopping

Check:
- `fly logs -a TUNNEL_APP_NAME`
- whether there are current app logs or only runner logs
- whether the tunnel app was deployed after fixing the process command

### Cloudflare hostname route cannot be created

Usually caused by pre-existing DNS records for the hostname. Remove them and retry.

### Private app deploy says no Dockerfile or build config

Deploy from the repository directory that contains the Dockerfile, or use an explicit build section/path.
