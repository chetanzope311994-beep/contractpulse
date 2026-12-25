# ContractPulse

ContractPulse watches JSON APIs you depend on and warns you when a change would break your code. It learns what each API normally returns, compares every new response with that contract, and rates each difference as breaking, risky or safe.

![The dashboard showing five open changes on the demo orders API](docs/screenshot.jpg)

## Why

Uptime monitors tell you when an API is down. They stay green when `id` quietly turns from a number into a string, or `email` is renamed to `email_address`. ContractPulse catches that second kind of failure, and needs no OpenAPI file from the provider.

## Features

- **Learns the contract** from a few live responses, including optional fields, nullable fields and text formats such as dates and UUIDs
- **Rates every change** and recognises likely renames
- **Versions the contract**: accepting a breaking change bumps the major version, anything else bumps the minor
- **Exports** the contract as Pydantic v2 models or JSON Schema
- **Updates live** using server-sent events
- **Includes a demo API** whose new releases you trigger yourself, so you can see every severity in a minute

## Run it

You need Python 3.11 or newer.

```bash
git clone https://github.com/chetanzope311994-beep/contractpulse.git
cd contractpulse
python -m venv .venv
.venv\Scripts\activate          # Mac or Linux: source .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload --timeout-graceful-shutdown 3
```

Open http://localhost:8000, create an account and choose **Use the demo API**. After it has learned from two checks, press **Release next version** a few times. The interactive API docs are at http://localhost:8000/docs.

With Docker:

```bash
docker build -t contractpulse .
docker run -p 8000:8000 -v contractpulse-data:/data contractpulse
```

Settings are listed in [.env.example](.env.example). Set `PULSE_SECRET_KEY` for any real deployment. Without it, everyone is logged out on each restart.

## Tests

```bash
pytest
ruff check .
```

The schema tests use thousands of random JSON documents to check rules that must always hold. For example, learning gives the same contract in any order, and accepting a response always leaves nothing to report.

## How it works

```
scheduler ──> fetcher ──> infer ──> diff ──> database ──> events ──> browser
 (asyncio)    (SSRF-safe)  (shape)  (severity) (SQLite)     (SSE)
```

| Path | Job |
|---|---|
| `app/engine/schema.py` | Learn a shape from JSON and merge samples |
| `app/engine/diff.py` | Find and rate changes, accept a new contract |
| `app/engine/codegen.py` | Generate Pydantic models |
| `app/fetcher.py` | Make outgoing requests safely |
| `app/checks.py` | Run checks, record changes, schedule |
| `app/monitors.py`, `app/auth.py` | HTTP API and login |
| `app/static/` | Dashboard in plain JavaScript modules, no build step |

### Design decisions

**Severity is judged from the reader's side.** Adding a field is safe because existing code ignores it. Removing one is breaking. A value that can now be null is risky, because it only fails for code that does not check.

**Learning comes before alerting.** One response cannot show which fields are optional. Merging the first few samples avoids false alarms on fields that come and go.

**Fetching user-supplied URLs is dangerous.** Someone could ask the server to read `http://169.254.169.254/` or an internal service. The host is resolved once, every address must be public, and the connection is pinned to that address, so a second DNS answer cannot redirect it. TLS still verifies the original host name. Redirects are not followed, and size and time are limited.

**SQLite transactions take the write lock up front.** Many checks finish at once. With SQLite's default mode, a transaction that reads and then writes can fail with "database is locked". `BEGIN IMMEDIATE` makes writers queue instead. No transaction stays open while waiting for an API.

**Server-sent events instead of WebSockets.** Updates only flow from server to browser, and `EventSource` reconnects by itself.

**Sessions live in an HttpOnly, SameSite=Strict cookie.** Page scripts cannot read it, and other sites cannot send it. Passwords are hashed with scrypt.

### Known limits

- The scheduler and live events run inside one server process. Running several would need a shared queue such as Redis.
- Only public `GET` endpoints are supported. Monitoring private APIs would mean storing credentials in encrypted form.
- A change is noticed only if it shows up in a response, so rare fields need more learning checks.
- Alerts appear in the dashboard only. Email and webhooks are not built yet.
