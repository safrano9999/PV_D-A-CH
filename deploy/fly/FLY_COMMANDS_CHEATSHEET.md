# Fly Commands Cheat Sheet

Replace:
- `APP_NAME`
- `MACHINE_ID`

## Basic status

App status:

```bash
/home/openclaw/.fly/bin/flyctl status -a APP_NAME
```

Machine list:

```bash
/home/openclaw/.fly/bin/flyctl machine list -a APP_NAME
```

Logs:

```bash
/home/openclaw/.fly/bin/flyctl logs -a APP_NAME
```

IPs:

```bash
/home/openclaw/.fly/bin/flyctl ips list -a APP_NAME
```

## Start and stop machines

Stop one machine:

```bash
/home/openclaw/.fly/bin/flyctl machine stop MACHINE_ID -a APP_NAME
```

Start one machine:

```bash
/home/openclaw/.fly/bin/flyctl machine start MACHINE_ID -a APP_NAME
```

Stop all machines:

1. List them:

```bash
/home/openclaw/.fly/bin/flyctl machine list -a APP_NAME
```

2. Stop each returned `MACHINE_ID`:

```bash
/home/openclaw/.fly/bin/flyctl machine stop MACHINE_ID -a APP_NAME
```

There is no special workflow here beyond stopping each machine ID you see.

## Deploy app changes

Run deploys from the repository directory that contains the Dockerfile unless your build config says otherwise.

```bash
cd /path/to/repo
```

Standard deploy:

```bash
/home/openclaw/.fly/bin/flyctl deploy -a APP_NAME
```

Deploy with an explicit config:

```bash
/home/openclaw/.fly/bin/flyctl deploy -c path/to/fly.toml -a APP_NAME
```

## Common patterns

Normal app deploy after code changes:

```bash
cd /path/to/repo
/home/openclaw/.fly/bin/flyctl deploy -a APP_NAME
```

Private/Flycast deploy:

```bash
cd /path/to/repo
/home/openclaw/.fly/bin/flyctl deploy -c deploy/fly/fly.private.toml -a APP_NAME
```

Tunnel app deploy:

```bash
cd /path/to/repo
/home/openclaw/.fly/bin/flyctl deploy -c deploy/fly/fly.cloudflared.toml -a TUNNEL_APP_NAME
```

## Troubleshooting

If Fly says there is no Dockerfile or build config:
- you are probably in the wrong working directory
- run the deploy from the repo root

If logs only show runner/firecracker noise:
- check app logs again after starting a machine
- confirm you deployed the config you think you deployed

If a deploy changes config but machines are not behaving as expected:
- check `flyctl status`
- check `flyctl machine list`
- check `flyctl logs`
