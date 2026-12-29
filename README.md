# Arambhika marketing agent

One small Python service that runs Arambhika's marketing from one password-protected web dashboard
(works on phone): WhatsApp chats with smart Claude replies, approvals, hot leads, knowledge base,
products from Zoho Commerce, activity log and a kill switch. Daily videos go to YouTube as Shorts and
to Instagram as Reels (`agent/instagram.py`, token on the Keys page).

## How it works

- `agent/web.py` dashboard and WhatsApp webhook (FastAPI), `agent/replies.py` what happens per message,
  `agent/brain.py` Claude reply + lead score, `agent/guard.py` safety rules, `agent/zoho.py` product sync.
- Data: SQLite at `/var/lib/arambhika/agent.db`.
- Secrets: only in `/etc/arambhika/agent.env` on the server, set from the dashboard **Keys** page.
  Nothing secret is ever committed here.

### The agent and how it learns

All Claude work runs through one agent loop (`agent/core.py`): Claude calls our tools
(`agent/tools.py`) as many times as it needs, then finishes with a final tool.

- **WhatsApp** (`brain.py`, `replies.py`): searches products, notes and files, searches the knowledge
  base, reads and saves customer notes, sends product pictures and files, and asks Saurabh when it
  doesn't know (`ask_saurabh` puts the question on the Questions page). Replies come in 1-3 short
  messages in the customer's language. A price that isn't in Zoho or the knowledge base is removed
  from the reply (only that line) and becomes a question for Saurabh.
- **Learning**: answers on the Questions page and the "Teach" box under any agent reply are saved to
  the knowledge base and used from the next reply. Saurabh's own sent replies are shown to the agent
  as style examples. Every night (`jobs.py`) the agent reviews the day's chats and suggests new
  knowledge, which stays off until approved.
- **Marketing**: the daily Shorts script is written by the same agent (it checks recent videos and
  their views, what customers ask, and product details), then HeyGen renders it with the presenter
  and voice chosen on Presenter & settings. YouTube comment replies are drafted by the agent too.
- **Cost**: every Claude call is logged with its estimated cost; at the monthly budget (Settings,
  default $30) the agent stops calling Claude and raises an alert.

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
