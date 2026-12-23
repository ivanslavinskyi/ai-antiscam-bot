# Development

The active application is in `app/v2`. `python -m app.main` starts V2 only; legacy handlers remain for reference. Run one receiver per Telegram bot token.

## Environment

Use Python 3.12, PostgreSQL 17, and Tesseract with `eng`, `ukr`, and `rus` language data. Linux is the deployment target. Windows supports local database tests; native OCR and service integration also need Linux validation.

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
```

Runtime dependencies are pinned in `requirements.txt` and `constraints.txt`; development tools are in `requirements-dev.txt`. See [.env.example](../.env.example) for configuration and the [container guide](../ops/container/README.md) for deployment.

## Checks

Create a dedicated local database named `antiscam_test_*` and set `ANTISCAM_TEST_DATABASE_URL`. Test fixtures reset that database after verifying its name and local host. Keep migration rehearsal databases separate.

```sh
.venv/bin/python -m pytest -q
.venv/bin/ruff check app/v2 app/main.py migrations tests tools ops
.venv/bin/ruff format --check app/v2 app/main.py migrations tests tools ops
.venv/bin/python -m pip check
```

Tests do not load production credentials or call Telegram/OpenAI. GitHub Actions runs the checks with Python 3.12 and PostgreSQL 17. On Windows, psycopg uses selector event loops.

## Source release archive

Run `python -m tools.package_release /path/to/release.tar.gz` from the source root.
The output must not already exist. Only exact paths listed in
`tools/release-files.txt` enter the archive; directories are not scanned. Review
and update this list when adding, renaming, or removing release inputs. Keep
deployment credentials, private keys, local reports, and database backups out of
the list. Missing listed files and symlink inputs cause packaging to fail.

The archive includes `RELEASE_MANIFEST.json` with hashes of its source files and
the allowlist, and can be packaged again without Git. The packaging regression
tests build an archive with synthetic secret files beside the source and check
the actual archive contents and manifest. Run them with
`python -m pytest -q tests/test_package_release.py`; they also run in normal CI.

## Database setup and migrations

Startup does not create tables. The initial migration creates the four baseline tables in an empty database or validates existing legacy tables before adding the V2 schema. The runtime also requires a verified import and an active owner; applying Alembic alone is not a complete installation.

Set `ANTISCAM_MIGRATION_DATABASE_URL` explicitly using protected configuration. Migration tools do not load `.env` automatically. For an initial import, prepare a private manifest containing the group mapping, policies, owner, roles, and bot identity. Use a restored database and a separate manifest with `purpose: rehearsal` for rehearsal.

For an existing legacy database:

```sh
.venv/bin/python -m app.v2.migration /private/migration.json --report /private/preflight.json
.venv/bin/alembic upgrade head
.venv/bin/python -m app.v2.migration /private/migration.json --apply --report /private/import.json
```

Run the read-only import preflight before changing the legacy schema. An empty database needs the baseline tables and a valid primary group matching the manifest before import; the commands above do not provision that group. The import is transactional and makes no Telegram/OpenAI calls. Replaying the same manifest does not restore trust revoked later. The original tables remain available for comparison; V2 maintains its own operational records.

For an existing V2 installation, take a backup and follow the version's migration procedure without repeating the initial import. See [V2.10 upgrade and rollback](RELEASE_V210.md#upgrade-and-rollback). The original V2.9 image cannot start against schema `0008_community_policy` without compatibility changes.

## Architecture

V2.13 adds a compact author summary to Swiss community checks. It counts earlier publications in the group (capped at five) and active incident strikes in the 15 minutes before receipt (capped at two and omitted when zero). Albums count once. History alone cannot trigger enforcement. The separate text window remains at most three earlier messages in 60 seconds. A local override of OK records the original label and review signals in check evidence. No schema change is required.

V2.12 keeps schema `0008_community_policy`. In the Swiss profile, `emoji_policy.py` checks single text posts with at least 20 custom emoji covering at least half the UTF-16 units and a link or contact. The local rule excludes replies, ordinary readable prose and attached images. It requires either a promotional layout or a matching original content hash from another message by the same user within two hours. The lookup stays inside the group and excludes edited or moderator-cleared sources. The local verdict records its evidence without model usage or confidence.

`emoji_text.py` assembles static stickers and available Telegram thumbnails of animated or video stickers into lines. Bounded in-memory caches hold glyphs and approximate OCR. Missing evidence remains marked. Telegram read failures can be retried before dispatch. Uncertain writes still require reconciliation.

V2.11 uses the V2.10 schema. A malformed model verdict gets one separately budgeted retry through the queue. Another failure creates a check error. Provider errors trigger alerts independently of Telegram permission checks, so valid decisions remain actionable.

For the Swiss profile, `review_signals.py` can raise an OK verdict to REVIEW. For a found wallet, it checks for fewer than 12 alphanumeric OCR characters on a photo, or an exact repost or matching location among up to 100 earlier wallet messages from other authors in the same group over 30 days. Only the signal names enter the model request from that lookup.

| Modules | Responsibility |
| --- | --- |
| `queue.py`, `runtime.py` | Transactional inbox and polling offset, one receiver, worker leases, and heartbeats. |
| `auth.py`, `operator.py` | Per-group permissions, current admin bindings, expiring confirmations, and version checks. |
| `state.py` | Trust cycles, credits, and strikes. Lock order: group settings, member, incident. |
| `pipeline.py`, `content.py`, `llm.py` | Message revisions, albums, OCR, structured verdicts, and budgets. Network calls and OCR run outside locked transactions. |
| `moderation_policy.py`, `message_context.py`, `emoji_text.py` | Community rules, bounded message context, and custom emoji text extraction. |
| `actions.py`, `delivery.py` | Planned actions, confirmed outcomes, failures, and unknown results. Ambiguous irreversible actions are not retried blindly. |
| `onboarding.py`, `ui.py` | Private-chat setup, permission checks, and admin-group controls. |
| `maintenance.py`, `controls.py` | Health, summaries, trust expiry, quiet hours, and system pause. |

Trust and sanctions are scoped to a group. Changing the automatic trust threshold does not grant trust retroactively or revoke existing grants. Revocation or expiry starts a new cycle; old messages cannot refill it. List changes do not silently lift Telegram restrictions.

## Load and model evaluation

`tools.load_test` uses a real local test database and simulated API delays. It reports queue delays, command/callback latency, per-group processing latency, memory, and errors. Its default workload covers 50 groups, including a disproportionately active group; a short smoke run does not establish production capacity.

```sh
.venv/bin/python -m tools.load_test --output local-data/load-report.json
```

`tools.evaluate_models` compares predictions offline. It requires independent human labels, separate tuning and holdout data, at least 200 SCAM and 300 NOT_SCAM holdout examples, and grouping of near-duplicates. It reports false-positive rate, recall, precision, uncertainty, errors, and cost. Old model predictions are not independent labels.

Dataset fields: `id`, `text`, `label` (`SCAM`/`NOT_SCAM`), `split` (`tuning`/`holdout`), `reviewed_by`, `review_source: independent_human`, `near_duplicate_group`, `tags`, and optional `must_protect_author`. Prediction fields: `id`, `label` (`SCAM`/`OK`), `confidence`, `cost_usd`, and optional `error`.

```sh
.venv/bin/python -m tools.evaluate_models local-data/dataset.jsonl local-data/baseline.jsonl local-data/candidate.jsonl --output local-data/model-report.json
```

Match expected labels to the moderation profile. Ordinary vacancies may be allowed under `standard`, but recruitment is prohibited under `ua_ch_refugees`. Include protected jobseekers, qualifying events, and innocent authors quoting or replying to prohibited content. Synthetic fixtures are regression cases, not evidence of general model accuracy.

Model capabilities and pricing are maintained in `llm.py`. Evaluate quality, cost, and account availability before changing `OPENAI_MODEL`. Keep raw examples, provider reports, deployment records, and credentials outside Git, for example under ignored `local-data/`.

## Telegram acceptance

Use a separate test bot and test groups for live acceptance. Check onboarding and roles, isolation between groups, automatic trust and revocation, edits/albums/replies, manual decisions, sanctions, permission loss, pause/resume, and restart recovery. Verify actual Telegram state after actions, especially ambiguous outcomes. Record results privately and distinguish live checks from mocked tests. A small live smoke test does not replace model evaluation.
