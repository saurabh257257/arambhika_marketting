# Arambhika marketing agent

One small Python service that runs Arambhika's marketing from one password-protected web dashboard
(works on phone): WhatsApp chats with smart Claude replies, approvals, hot leads, knowledge base,
products from Zoho Commerce, activity log and a kill switch. Daily videos (HeyGen to YouTube) and
Instagram come next.

## How it works

- `agent/web.py` dashboard and WhatsApp webhook (FastAPI), `agent/replies.py` what happens per message,
  `agent/brain.py` Claude reply + lead score, `agent/guard.py` safety rules, `agent/zoho.py` product sync.
- Data: SQLite at `/var/lib/arambhika/agent.db`.
- Secrets: only in `/etc/arambhika/agent.env` on the server, set from the dashboard **Keys** page.
  Nothing secret is ever committed here.

### Safety rules (always on)

- Approval mode by default: every reply waits for a person in **Approvals**.
- Only numbers on the test list get replies until **Settings > Who can get replies** says everyone.
- STOP opts a customer out. Take over silences the agent for one chat. Kill switch stops all automatic sending.
- Daily limits per number and in total; WhatsApp's 24 hour reply window is respected.
- Webhooks without a valid Meta signature are rejected.

## Deploy

Server: DigitalOcean droplet (Ubuntu 24.04, Bangalore). First install, as root:

    curl -fsSL https://raw.githubusercontent.com/saurabh257257/arambhika_marketting/main/deploy/install.sh | bash -s main

It installs Python, Caddy (automatic HTTPS), the service, a firewall, and a timer that every 5 minutes
pulls new commits **whose GitHub Actions tests passed**, restarts, and rolls back if the health check fails.
The first visit asks for a one-time setup code, then you choose your password.

## Develop

    python -m venv .venv && . .venv/bin/activate
    pip install -r requirements.txt -r requirements-dev.txt
    python -m pytest -q
    AGENT_ENV_FILE=./data/agent.env AGENT_DATA_DIR=./data python -m agent.main   # http://127.0.0.1:8000
