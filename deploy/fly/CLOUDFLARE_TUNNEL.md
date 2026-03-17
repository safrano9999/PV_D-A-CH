# Cloudflare Tunnel + Fly Private App

This path makes `pv-d-a-ch.fly.dev` effectively irrelevant by moving the app to
Flycast/private-only access and exposing it only through a separate
`cloudflared` app.

## What you already have

- `pv-d-a-ch` is already deployed publicly.
- `pvdach.kleinekuehe.de` already points to Fly.
- The next step is to move the app behind a Cloudflare Tunnel.

## 1. Move `pv-d-a-ch` to private/Flycast

Allocate a private Flycast IPv6:

```bash
/home/openclaw/.fly/bin/flyctl ips allocate-v6 --private -a pv-d-a-ch
```

List all IPs:

```bash
/home/openclaw/.fly/bin/flyctl ips list -a pv-d-a-ch
```

Release the public IPs after the Flycast IP exists:

```bash
/home/openclaw/.fly/bin/flyctl ips release <public-ip> -a pv-d-a-ch
```

Deploy the private config:

```bash
/home/openclaw/.fly/bin/flyctl deploy -c deploy/fly/fly.private.toml -a pv-d-a-ch
```

Internal target inside Fly becomes:

```text
http://pv-d-a-ch.flycast:80
```

The private config keeps the app on Fly Proxy/Flycast and turns HTTPS forcing
off, which is required for private HTTP access over Flycast.

## 2. Create the tunnel app

Set the Cloudflare Tunnel token:

```bash
/home/openclaw/.fly/bin/flyctl secrets set TUNNEL_TOKEN='<cloudflare-tunnel-token>' -a pv-d-a-ch-tunnel
```

`cloudflared` supports `TUNNEL_TOKEN` as an environment variable, so the Fly
app does not need shell-style `${...}` expansion in the process command.

Deploy the tunnel app:

```bash
/home/openclaw/.fly/bin/flyctl launch --name pv-d-a-ch-tunnel --region fra --copy-config --config deploy/fly/fly.cloudflared.toml
/home/openclaw/.fly/bin/flyctl deploy -c deploy/fly/fly.cloudflared.toml -a pv-d-a-ch-tunnel
```

## 3. Cloudflare side

In Cloudflare Zero Trust:

1. Create a Cloudflare Tunnel.
2. Choose the Docker runtime and copy the managed tunnel token.
3. Add a public hostname:

- Public hostname: `pvdach.kleinekuehe.de`
- Service type: `HTTP`
- URL: `http://pv-d-a-ch.flycast:80`

Cloudflare handles the public edge; the Fly app stays private-only.

## Notes

- `pv-d-a-ch` must stay bound to `0.0.0.0:8080` for Flycast.
- Flycast is HTTP-only; don't force HTTPS on the private app config.
- Once the public Fly IPs are released, `pv-d-a-ch.fly.dev` is no longer a
  usable public entrypoint.
- This setup is better aligned with a single public entrypoint through Cloudflare.
