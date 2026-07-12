# Family Calculator — Self-Hosted (multi-user)

This folder is the **server** flavor of Family Calculator: a small FastAPI backend
that stores data on the server instead of in one browser, so your household can
reach the same numbers from any device. It runs two ways, chosen automatically:

- **Open mode** *(no `MULTIUSER`)* — one shared `data.json`, no login. Simplest for a
  single household on a trusted network.
- **Multi-user mode** *(`MULTIUSER=true`)* — session login (bcrypt + httpOnly cookie,
  plus a localStorage token for iOS), a separate data file per user, **roles**
  (`member` / `parent` / `admin`), and an `/admin` panel. **Admin is a user role —
  there is no separate admin password.** Parents (and admins) can view members
  read-only; a member can see a parent's Family Details if that parent opts in
  (Settings → Family Sharing).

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

# Multi-user mode (per-user data + roles + /admin), seeding the first admin:
docker run -d --name familycalc --restart unless-stopped \
  -p 8765:8765 -v familycalc-data:/app/data \
  -e MULTIUSER=true -e COOKIE_SECURE=true \
  -e INITIAL_ADMIN_USER=you -e INITIAL_ADMIN_PASSWORD=your_password_min8 \
  familycalc
```

Or use the provided `docker-compose.yml` (edit the env vars first): `docker compose up -d`.

### First users (multi-user mode)

1. On first boot the `INITIAL_ADMIN_*` env seeds one **admin** account (only while the
   user store is empty).
2. Go to `http://your-server:8765/`, log in as that admin.
3. Open `http://your-server:8765/admin` (or **Settings → Manage users** in the app) to
   add family members and set each one's role (`member` / `parent` / `admin`).

## Configuration

| Env var                  | Default     | Purpose |
|--------------------------|-------------|---------|
| `MULTIUSER`              | *(unset)*   | Unset ⇒ open mode. `true` ⇒ multi-user (login + roles + `/admin`). |
| `INITIAL_ADMIN_USER`     | *(unset)*   | Seeds this admin on a fresh, empty user store. Inert once any user exists. |
| `INITIAL_ADMIN_PASSWORD` | *(unset)*   | Password for the seeded admin (min 8 chars). |
| `COOKIE_SECURE`          | `false`     | `true` when the browser reaches the app over HTTPS **directly**. Leave `false` behind a TLS-terminating proxy. |
| `SMTP_USER` / `SMTP_PASSWORD` | *(unset)* | Optional. Email the admin on a "Forgot password?" request. For Gmail, `SMTP_PASSWORD` is an **App Password**. Without these, requests still appear in `/admin`. |
| `SMTP_TO` / `APP_URL`    | *(unset)*   | `SMTP_TO` defaults to `SMTP_USER`. `APP_URL` puts a direct `/admin` link in the email. |
| `DATA_DIR`               | `/app/data` | Where data files live (mount a volume here). |

## Password resets

Members have no self-service password change. If someone forgets theirs, they tap
**"Forgot password?"** on the login screen; the request is recorded (and emailed to
the admin if SMTP is configured). An **admin** then sets a new password from `/admin`
(or **Settings → Manage users**), which also signs that user out everywhere.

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
