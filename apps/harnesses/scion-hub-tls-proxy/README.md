# `scion-hub-tls-proxy`

Minimal, zero-dependency pure-Go TLS reverse proxy sidecar for the in-cluster GKE Scion Hub (`infrastructure/modules/5-workloads/factories/scion-hub-gke`).

## Why it exists

Scion `v0.4.0-preview.5` provides no native TLS listener on its main `:8080` port and enforces encrypted transport for broker credentials, control channels, Conduit sessions, and Kubernetes agent callbacks (`requireConfidentialArrival`, `CheckHubTransport`, `checkAgentHubEndpoint`). Running this distroless sidecar inside the `scion-hub` Pod terminates TLS on `:8443` and proxies to `http://127.0.0.1:8080` with exact security parity to `scion-hub-vm`'s local `nginx` listener:

- Reads the Layer-3 internal PKI JSON secret (`{"cert_pem": "...", "key_pem": "..."}`, `esmeralda-scion-hub-tls-<env>`) mounted read-only via the GKE Secret Manager CSI add-on (`secrets-store-gke.csi.k8s.io`).
- Reloads certificates atomically via `GetCertificate` on file or CSI symlink swaps (`..data`), failing closed on invalid/expired secrets without ever logging private key material.
- Enforces `TLS 1.2+` and HTTP/1.1 (`NextProtos: ["http/1.1"]`, HTTP/2 disabled) with unbounded read/write timeouts and `FlushInterval: -1` so WebSocket `101 Switching Protocols` upgrades, Conduit sessions, and SSE streams pass through cleanly.
- Unconditionally strips `X-Goog-IAP-JWT-Assertion`, `X-Goog-Authenticated-User-Email`, `X-Goog-Authenticated-User-Id`, and all client-supplied forwarding headers (`Forwarded`, `X-Forwarded-*`, `X-Real-Ip`), then sets `X-Forwarded-Proto: https`, `X-Forwarded-Host`, `X-Forwarded-For` (immediate peer IP only), and `X-Real-Ip`.
- Enforces a loopback-only `http://` upstream URL and rejects any non-TLS call with `403 Forbidden`.
- Exposes a separate plain-HTTP `GET /healthz` probe listener (`:8444`) reporting certificate readiness without forwarding to the Hub.

## Configuration

| Flag | Environment variable | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `-listen-addr` | `LISTEN_ADDR` | `:8443` | TLS listener address |
| `-health-addr` | `HEALTH_ADDR` | `:8444` | Plain-HTTP `/healthz` readiness probe address (empty disables) |
| `-upstream-url` | `UPSTREAM_URL` | `http://127.0.0.1:8080` | Loopback HTTP upstream URL |
| `-tls-secret-file` | `TLS_SECRET_FILE` | `/var/run/secrets/scion-tls/tls.json` | Mounted Layer-3 TLS JSON secret path |

## Test & Build

```bash
go test -C apps/harnesses/scion-hub-tls-proxy -race -v ./...
uv run --frozen esmeralda build scion-hub-tls-proxy
```
