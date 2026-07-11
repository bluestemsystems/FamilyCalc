# Family Calculator — Self-Hosted (multi-user)

This folder is the **server** flavor of Family Calculator: a small FastAPI backend
that stores data on the server instead of in one browser, so your household can
reach the same numbers from any device. It runs two ways, chosen automatically:

- **Open mode** *(no `ADMIN_PASSWORD`)* — one shared `data.json`, no login. Simplest
  for a single household on a trusted network.
- **Multi-user mode** *(`ADMIN_PASSWORD` set)* — session login (bcrypt + httpOnly
  cookie), a separate data file per user, and an `/admin` panel to add/remove users.

> Prefer the **zero-install desktop app** instead? See the [main README](../README.md) —
> the Windows/macOS builds need no server and keep your data on your own computer.

## Requirements

- Docker
- For multi-user mode over the internet: a reverse proxy terminating HTTPS
  (Nginx Proxy Manager, Caddy, Traefik, Cloudflare Tunnel, …).

## Quick start

```bash
cd selfhosted
docker build -t familycalc .

# Open mode (single shared data, no login):
docker run -d --name familycalc --restart unless-stopped \
  -p 8765:8765 -v familycalc-data:/app/data familycalc

# Multi-user mode (per-user data + /admin):
docker run -d --name familycalc --restart unless-stopped \
  -p 8765:8765 -v familycalc-data:/app/data \
  -e ADMIN_PASSWORD=your_admin_password \
  -e COOKIE_SECURE=true \
  familycalc
```

Or use the provided `docker-compose.yml` (edit the env vars first): `docker compose up -d`.

### First users (multi-user mode)

1. Open `http://your-server:8765/admin`, sign in with `ADMIN_PASSWORD`, and add a user.
2. Go to `http://your-server:8765/`, log in as that user, and you're in.

## Configuration

| Env var          | Default     | Purpose |
|------------------|-------------|---------|
| `ADMIN_PASSWORD` | *(unset)*   | Unset ⇒ open mode. Set ⇒ multi-user mode + enables `/admin`. |
| `COOKIE_SECURE`  | `false`     | `true` when the browser reaches the app over HTTPS **directly**. Leave `false` behind a TLS-terminating proxy. |
| `DATA_DIR`       | `/app/data` | Where data files live (mount a volume here). |

## Data storage

Everything lives in the mounted volume:

- Open mode: `data.json`
- Multi-user mode: `users.json` (usernames → bcrypt hashes) and one
  `data_{username}.json` per user.

Writes are atomic (temp file + rename). Deleting a user in `/admin` removes their
login but **keeps** their data file on disk. Sessions are held in memory, so a
container restart simply asks everyone to log in again.

There is no conflict resolution for two people editing at the same moment —
last write wins.

## Notes

- The React frontend still falls back to `localStorage` if the server is briefly
  unreachable, then re-syncs on the next change.
- `/api/data` and `/admin` are gated by the session cookie; static files (the app
  itself) are served openly, which is fine — they contain no data.

## Credits

The session-auth / multi-user backend here is adapted, with thanks, from
[**Nate's self-hosted fork**](https://github.com/nn04/FamilyCalc---Self-Hosted-Version)
of Family Calculator. The app's UI and financial logic are by
[Bluestem Systems](https://github.com/bluestemsystems).
