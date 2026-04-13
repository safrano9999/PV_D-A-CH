# Fly + Cloudflare Tunnel Cheat Sheet

Replace:
- `APP_NAME`
- `TUNNEL_APP_NAME`
- `PUBLIC_HOSTNAME`
- `<REGION>`
- `<TUNNEL_TOML>`
- `<PRIVATE_TOML>`

## 1. Tunnel app launch

```bash
fly launch --name TUNNEL_APP_NAME --region <REGION> --copy-config --config <TUNNEL_TOML>
```

## 2. Tunnel token secret

```bash
fly secrets set TUNNEL_TOKEN='PASTE_CONNECTOR_TOKEN_HERE' -a TUNNEL_APP_NAME
```

## 3. Tunnel app deploy

```bash
fly deploy -c <TUNNEL_TOML> -a TUNNEL_APP_NAME
```

## 4. Tunnel health check

```bash
fly logs -a TUNNEL_APP_NAME
```

Healthy signs:
- `Starting tunnel tunnelID=...`
- `Environmental variables map[TUNNEL_TOKEN:*****]`
- `Registered tunnel connection ...`

## 5. Private Flycast IP for origin

```bash
fly ips allocate-v6 --private -a APP_NAME
fly ips list -a APP_NAME
```

## 6. Private origin deploy

Run from the repo directory that contains the Dockerfile:

```bash
fly deploy -c <PRIVATE_TOML> -a APP_NAME
```

## 7. Cloudflare route

In Cloudflare Zero Trust:
- hostname: `PUBLIC_HOSTNAME`
- service type: `HTTP`
- service URL: `APP_NAME.flycast:80`

If Cloudflare says the hostname already exists:
- delete old `A` record
- delete old `AAAA` record

## 8. Final validation

Check:
- tunnel logs healthy
- `https://PUBLIC_HOSTNAME` works
- `fly ips list -a APP_NAME` shows private ingress IP

## 9. Release public Fly IPs

```bash
fly ips list -a APP_NAME
fly ips release <PUBLIC_IP_1> -a APP_NAME
fly ips release <PUBLIC_IP_2> -a APP_NAME
```

Do not release the private Flycast IP.

## One critical rule

Use:

```toml
[processes]
  app = "tunnel run"
```

Do not use:

```toml
[processes]
  app = "tunnel run --token ${TUNNEL_TOKEN}"
```
