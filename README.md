# TariffPilot

Classify HTS codes and estimate landed costs before tariffs eat your margins.

## Quick Start

```bash
pip install -r requirements.txt
cp .env.example .env   # edit with your keys
python app.py
```

Open http://localhost:5000

## Features

- **HTS Code Lookup** — Search by product description with fuzzy matching + AI suggestions (OpenAI)
- **Landed Cost Calculator** — Full breakdown: duty, MPF, HMF, total landed cost per unit with visual bar
- **Product Library** — Save products with HTS codes and landed costs, recalculate when rates change
- **Tariff Alerts** — Email notifications when duty rates change for your saved HTS codes (Pro plan)
- **Auth** — Email/password signup and login with hashed passwords

## Tech Stack

- Python 3 + Flask
- SQLite (auto-initialized on first run)
- htmx for dynamic UI updates
- Tailwind CSS via CDN
- OpenAI API for AI-powered HTS classification

## Environment Variables

| Variable | Description |
|---|---|
| `SECRET_KEY` | Flask session secret |
| `DATABASE_URL` | SQLite database path (default: `tariffpilot.db`) |
| `OPENAI_API_KEY` | OpenAI API key for AI HTS suggestions |
| `SMTP_HOST` | SMTP server for email alerts |
| `SMTP_USER` | SMTP username |
| `SMTP_PASS` | SMTP password |
| `FROM_EMAIL` | Sender email address |

## Next Steps

- Integrate USITC API for live HTS data updates
- Add Stripe billing for Pro plan upgrades
- Implement cron job for weekly tariff change detection
- Add CSV/Excel import for bulk product classification
- Multi-country tariff support (EU, UK, Canada)
- Section 301/201/232 surcharge calculations
