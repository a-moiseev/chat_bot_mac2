# MAC Bot: guided card sessions in Telegram

[![CI](https://github.com/a-moiseev/chat_bot_mac2/actions/workflows/deploy.yml/badge.svg)](https://github.com/a-moiseev/chat_bot_mac2/actions/workflows/deploy.yml)
[![codecov](https://codecov.io/gh/a-moiseev/chat_bot_mac2/branch/master/graph/badge.svg)](https://codecov.io/gh/a-moiseev/chat_bot_mac2)
![Python 3.13](https://img.shields.io/badge/python-3.13-blue)
![Django 5.2](https://img.shields.io/badge/django-5.2-green)
![aiogram 3](https://img.shields.io/badge/aiogram-3-blue)

A production Telegram bot that runs self-reflection sessions with metaphorical
association cards (MAC), a tool used by psychologists and coaches. The user states a
request, draws a random card and is walked through a structured series of questions
about it. At the end the bot offers a consultation with a live specialist.

The bot has paying subscribers: free users get a limited deck and a daily session
limit, and a subscription bought through the Prodamus payment gateway lifts both.

## Features

- **Guided session** as a finite state machine: request, request type (therapy or
  coaching), day or night deck, random card, seven reflection steps, summary, booking
  link to the specialist, follow-up reminder 24 hours later.
- **Subscriptions and payments**: tariff page, Prodamus payment links, webhook that
  activates and extends recurring subscriptions, Telegram notification on payment.
- **Limits per plan**: daily sessions and deck size come from the user's plan.
- **Admin tooling**: Django admin for users, plans and payments, an action to gift a
  subscription, staff-only bot commands `/stats` (funnel, drop-off steps, abandoned
  payments, period-over-period comparison), `/users` and `/send_all`.
- **Health checks** for both processes, wired into Docker healthchecks and an
  external uptime monitor.

## Architecture

```mermaid
flowchart LR
    TG[Telegram] <-- long polling --> BOT[Bot process<br/>aiogram 3]
    USER[User browser] --> NGINX[nginx<br/>TLS]
    PRODAMUS[Prodamus] -- webhook --> NGINX
    NGINX --> WEB[Django<br/>gunicorn]
    BOT --> DB[(SQLite)]
    WEB --> DB
    BOT --> REDIS[(Redis<br/>FSM state)]
```

Two processes share one Django codebase and one database:

- **Bot** (`python manage.py runbot`): aiogram dispatcher with FSM handlers. Session
  state lives in Redis so a conversation survives restarts and deploys.
- **Web** (Django behind nginx): payment pages, Prodamus webhook, admin, health
  endpoints.

### Notable engineering decisions

- **Async bot on a sync ORM.** aiogram is fully async, Django ORM is not. All database
  access goes through one storage class (`bot/services/bot_storage.py`) whose methods
  are wrapped in `sync_to_async`, so handlers never touch the ORM directly.
- **Webhook signature over the raw body.** Prodamus signs the exact bytes it sends.
  Verifying a re-encoded form dict breaks on ordering and encoding, so the HMAC is
  checked against `request.body` before anything else runs.
- **Signed, expiring payment links.** The link from the bot to the tariff page carries
  a token signed with Django's signer and valid for 24 hours, so a Telegram ID cannot be
  forged in the URL. Redirects are only allowed to the payment gateway's domains.
- **Rate limiting per client behind a proxy.** Behind nginx every request comes from
  the proxy's address, so a naive per-IP limit put all users in one bucket. The key is
  `X-Real-IP`, which nginx overwrites and the client cannot spoof. Counters live in the
  database cache so they are shared across gunicorn workers and survive deploys.
- **Liveness of a process without HTTP.** The bot writes a heartbeat to the database
  every 30 seconds (event loop alive) and calls Telegram `getMe` every 5 minutes
  (session alive). `GET /healthz/bot` reads it and returns 503 with a list of problems
  when it goes stale. This catches a process that is running but stuck, which
  `restart: always` cannot.

## Tech stack

Python 3.13, Django 5.2, aiogram 3, Redis, SQLite, gunicorn, nginx, Docker Compose,
GitHub Actions, pytest, Prodamus payment API.

## Running locally

```bash
pip install -r requirements.txt
export SECRET_KEY=dev DEBUG=True TELEGRAM_BOT_TOKEN=<test-bot-token> MASTER_NAME=<username>

python manage.py migrate
python manage.py create_subscriptions
python manage.py createsuperuser

python manage.py runbot      # the bot
python manage.py runserver   # admin and payment pages
```

Without `USE_REDIS=True` the bot keeps FSM state in memory. Bot texts
(`config/messages.yaml`) and card images (`media/images/`) are private content and are
not in the repository.

### Docker Compose

```bash
docker compose up -d
docker compose logs -f bot
```

Services: `nginx` (80/443), `django` (internal 8000), `bot` (polling, host network to
reach Redis on the VPS). Migrations, plan creation and `collectstatic` run on container
start via `entrypoint.sh`.

## Tests

```bash
pytest
```

280+ tests cover the full session flow end to end, plan limits, the storage layer,
payment views and webhooks, payment tokens, rate limiting, health checks and
management commands. Coverage is over 95% and is reported to Codecov on every
push.

## Deployment

Every push to `master` runs the tests in GitHub Actions and, if they pass, deploys to a
VPS over SSH: pull, rebuild containers, restart. Configuration comes only from GitHub
secrets and variables; no `.env` files are committed.
