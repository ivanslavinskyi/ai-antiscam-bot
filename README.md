# AI Anti-Scam Bot

Telegram moderation powered by an LLM, with separate policies, trusted users, sanctions, and audit history for each group.

## Features

- Text, images with OCR, forwards, replies, and linked message context.
- Moderator controls for review, deletion, warnings, mutes, and bans.
- Configurable automatic whitelisting after five eligible messages by default.
- A Swiss community profile that blocks advertising and recruitment, with an exception for detailed local event announcements.
- Persistent PostgreSQL queues, per-group access controls, usage budgets, and backups.

## Run

Requires Python 3.12, PostgreSQL 17, and Tesseract with English, Ukrainian, and Russian language data.

```sh
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Configure the environment using [.env.example](.env.example), then follow the [database setup and migration instructions](docs/DEVELOPMENT.md). The application requires an initialized, verified database; it does not create tables on startup.

```sh
.venv/bin/python -m app.v2.preflight --telegram
.venv/bin/python -m app.main
```

Run only one receiver per Telegram bot token. For Docker deployment, see the [container guide](ops/container/README.md).

## Development

Install `requirements-dev.txt` and set `ANTISCAM_TEST_DATABASE_URL` to a dedicated local database named `antiscam_test_*`.

```sh
python -m pytest -q
ruff check app/v2 app/main.py migrations tests tools ops
ruff format --check app/v2 app/main.py migrations tests tools ops
```

## Documentation

- [V2.10 release notes](docs/RELEASE_V210.md)
- [Moderator guide](docs/MODERATOR_GUIDE.md)
- [Development and migrations](docs/DEVELOPMENT.md)
- [Operations and backups](ops/README.md)

## License

[MIT](LICENSE) — Copyright (c) 2026 Ivan Slavinskyi.
