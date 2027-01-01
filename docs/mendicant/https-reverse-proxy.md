# Always-on HTTPS with Caddy

`install-https.sh` runs Mendicant behind a pinned Caddy reverse proxy. It is the
recommended mode for remote browser access over TLS.

## What is enforced

- Caddy listens on host ports **80** and **443** by default on `0.0.0.0` (configurable).
- Requests to HTTP port 80 receive an automatic **308 HTTPS redirect**. Only ACME
  HTTP-01 challenge handling and the redirect use the HTTP listener.
- Caddy manages certificates and renewals automatically:
  - **Public domain:** public ACME certificates (Let’s Encrypt by default).
  - **IP address, localhost, or local DNS suffix:** Caddy’s local internal CA.
- HSTS is returned on HTTPS responses (`max-age=31536000`). Once a browser has
  visited, it will enforce HTTPS for the domain.
- The base `app` host port publication is removed with Compose `!reset`. There is
  **no plain-HTTP Mendicant port published on the host** in this mode.
- `MENDICANT_PUBLIC_ORIGIN` is set to the HTTPS origin, `MENDICANT_SECURE_COOKIES=true`
  is enforced, and `MENDICANT_FORWARDED_ALLOW_IPS` trusts only the Caddy container’s
  fixed IP on a dedicated bridge network.
- Proxying stays inside Docker on the dedicated `https-edge` network. The browser
  connection is encrypted. Caddy to `app:8787` remains HTTP inside the Docker bridge,
  not end-to-end TLS inside the container network.

Caddy is pinned to `2.10.2` by multi-architecture manifest digest. Docker Compose
**2.24.4 or newer** is required for `!reset` port removal. The installer refuses
older Compose versions rather than risking an extra plain-HTTP published port.

## Quick start

Run from the unpacked `Mendicant/` directory:

### Default: remote IP with Caddy’s local CA

With no flags, the script auto-detects the host’s default-route IPv4 address and
issues a certificate for that address:

```bash
./install-https.sh
```

To choose the exact certificate address and bind interface explicitly:

```bash
./install-https.sh --domain 192.168.1.50 --mode internal --bind-host 0.0.0.0
```

If your existing stack used a custom Compose project name (for example `docker compose -p myapp`), pass `--project-name myapp` so HTTPS mode attaches to that project’s existing data volume. The installer remembers the saved project for `--stop`.

The printed URL will be `https://192.168.1.50`. All host IPv4 interfaces listen for
Caddy by default; use `--bind-host 192.168.1.50` to bind only one host IPv4.

### Public DNS name with automatic public certificates

Before running, point the domain’s A and/or AAAA records at the host and allow
inbound TCP ports **80** and **443** (plus NAT/router forwarding if applicable).
Port 80 is required for HTTP-01 validation and HTTPS redirects.

```bash
./install-https.sh --domain mendicant.example.com --mode public --bind-host 0.0.0.0
```

Caddy obtains and renews the certificate automatically. The script verifies a
publicly trusted certificate with normal CA validation, not `curl -k`.

### Trusted reverse proxy or alternate local ports

For an internal LAN domain such as `mendicant.lan`, use `internal` mode so Caddy’s
local CA issues the certificate. Clients must also resolve that name to the host.

```bash
./install-https.sh --domain mendicant.lan --mode internal
```

Custom HTTPS ports are supported in `internal` mode and are included in
`MENDICANT_PUBLIC_ORIGIN` and redirects. Public ACME mode intentionally requires
external ports 80 and 443.

The first run rebuilds the app, proxy, sandbox-manager, and sandbox toolbox images.
Do not pass `--skip-build` on the first run: the app image contains the HTTPS
middleware environment behavior and the sandbox image contains the corrected
versioned Censys wheel filename.

## Trust the local CA on each client device

Internal-CA certificates are not trusted by a fresh operating system or browser
until you import Caddy’s **root certificate**. Because HSTS is enabled, trust the
CA before browsing; browsers may block bypassing certificate warnings on HSTS sites.

After installation, the public root certificate is exported to:

```text
.mendicant-https/mendicant-local-root-ca.crt
```

Only this `.crt` public certificate is exported. Caddy’s private keys remain inside
the `caddy-data` named volume.

Import that file on each client:

- **Windows (Administrator):** `certutil -addstore -f Root mendicant-local-root-ca.crt`
- **macOS:** `sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain mendicant-local-root-ca.crt`
- **Linux system store:** copy it to `/usr/local/share/ca-certificates/mendicant-local-root-ca.crt` and run `sudo update-ca-certificates`.

Firefox and some browser profiles maintain their own certificate stores; import the
same `.crt` file into the browser’s Authorities store if it still warns.

## Lifecycle and switching modes

Stop the HTTPS stack while keeping named data volumes and Caddy’s CA/certificates. `--stop` refuses to run unless this script recorded an HTTPS deployment, and it never overwrites saved settings:

```bash
./install-https.sh --stop
```

Restart later with the same command and arguments as before. Values are also stored
in `.mendicant-https/https.env` and `connection-info.json`.

Return to the ordinary direct Compose mode (HTTP on loopback by default):

```bash
./install-https.sh --stop
./install.sh
```

Starting HTTPS mode over an already running Compose project recreates `app` without
its host port mapping and keeps the application’s named data volume. HTTPS mode uses
separate generated settings in `.mendicant-https/`, so it does not overwrite the
base `.env` with `MENDICANT_PUBLIC_ORIGIN`.

## Configuration reference

| Setting / flag | Default | Purpose |
|---|---|---|
| `--domain` / `MENDICANT_HTTPS_DOMAIN` | Auto-detected host IPv4 | Bare IPv4 address or DNS name in the certificate. Do not pass `https://`. IPv6 literals are rejected. |
| `--mode auto` | `auto` | Internal CA for IP/localhost/local suffixes, public ACME for regular DNS names. |
| `--bind-host` | `0.0.0.0` | Host IPv4 interface on which Caddy publishes ports. |
| `--https-port` | `443` | External HTTPS port. |
| `--http-port` | `80` | External HTTP redirect port. Must remain 80 for public ACME mode. |
| `--edge-subnet` | `192.168.250.0/24` | Dedicated bridge subnet for Caddy-to-app traffic. Override if your host route or existing Docker network uses it. |
| `--project-name` / `COMPOSE_PROJECT_NAME` | CLI flag, then shell env, then `.env`, then `mendicant` | Compose project whose data volumes are used. Pass the same custom project if your existing stack used `-p`. |

## Verification performed by the installer

Before reporting success, `install-https.sh` checks:

1. Compose version supports `!reset`.
2. The merged Compose configuration contains zero host ports on `app`, two on Caddy, and matching selected HTTPS container/host ports plus redirect port 80.
3. The generated Caddyfile passes Caddy’s own `caddy validate`, and the edge subnet does not overlap host routes or unrelated Docker networks.
4. `/api/ready` responds over HTTPS through Caddy.
5. HTTP returns a `301` or `308` redirect to an `https://` URL.
6. TLS trust validation succeeds: using the exported root CA for internal mode, or
   the host’s public CA store for public-domain mode.

## Troubleshooting

- **Port 80 or 443 already in use:** stop the conflicting web server or choose
  different internal ports (internal mode only for custom public ports).
- **Public ACME certificate fails:** confirm DNS A/AAAA records, inbound port 80 and
  443 reach this host, and no stale AAAA record points elsewhere. Inspect Caddy logs
  with the generated environment:

  ```bash
  set -a
  . .mendicant-https/https.env
  set +a
  docker compose --env-file .env -f docker-compose.yml -f docker-compose.https.yml logs --tail=100 caddy
  ```

- **Bridge subnet overlap:** pass `--edge-subnet 10.254.250.0/24` (or another unused
  small IPv4 subnet) to use a different Caddy edge network range. Note this also
  changes Caddy’s fixed address and trusted proxy IP automatically.
- **Certificate warning after switching IPs:** regenerate for the address you will
  actually type in the browser, or use a local DNS name and `--domain` consistently.
