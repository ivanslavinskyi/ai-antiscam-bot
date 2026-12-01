# V2.10.0 release notes

V2.10 adds an optional community policy for Ukrainian refugees in Switzerland, structured rule identifiers, and bounded context for fragmented offers.

| Component | Version |
| --- | --- |
| Application | `2.10.0` |
| Prompt | `antiscam-v2.10-community-policy` |
| Alembic schema | `0008_community_policy` |

## Community policy

The `ua_ch_refugees` profile prohibits advertising, commercial services, private sales, VPN promotion, promotional testimonials, vacancies, recruitment, and paid tasks. Free trials and forwarded promotional replies are included. Existing phishing, investment-scam, crypto-trading, and prohibited-goods rules remain in effect.

The exception is a concrete in-person Swiss event with a program, date or schedule, time, and a Swiss street address with number and locality. Paid attendance is allowed. The exception does not cover unrelated prohibited offers in the same message. Genuine jobseekers, ordinary questions, warnings, and noncommercial mutual help remain protected.

Select the profile separately for each group through **Settings → Advanced → Community rules**, then confirm. Upgrading the schema alone does not activate it; existing groups default to `standard`. The [moderator guide](MODERATOR_GUIDE.md) describes daily use.

Automatic whitelisting is preserved, including its configured threshold, existing grants, expiry, and revocation cycles. Administrators are always exempt in the new profile, as are posts on behalf of the working group itself and whitelisted authors. Unrelated channels do not inherit that exemption.

## Moderation changes

- Confirmed deletion for `advertising` or `recruitment` triggers one notice per publication revision, mentioning the author and directing them to the group administrator. The existing strike/mute/ban escalation remains; the notice does not add a strike. Unknown deletion outcomes do not trigger it.
- `policy_rule` records the applicable rule separately from the free-text explanation. Existing category controls and confidence thresholds remain in use.
- Trust and administrator status are rechecked after classification and before automatic actions. Manual or imported trust cancels pending automatic actions. Existing sanctions and strikes are not silently reversed.
- An active whitelist or blacklist entry must be resolved before adding its opposite. Trust imports containing blacklisted members are rejected transactionally; historical conflicts retain blacklist priority.
- The new profile can use up to three preceding short, unedited, complete messages from the same author and group within 60 seconds. A continuation must reference a supplied message ID and pass server-side validation. A linked offer earns one strike even when checks finish out of order; independent offers remain separate. Earlier messages are not retrospectively deleted based on this context.
- Custom emoji processing recovers readable Unicode alternatives and unambiguous characters from static images, with caching and resource limits. Dense unreadable sequences make input incomplete. Arbitrary animated TGS/WebM content is not decoded.
- In the new profile, visible content can establish a violation even when other input is incomplete. Incomplete input never produces an automatic OK verdict or trust credit; cases depending on missing content become REVIEW. Provider failures remain errors.

## Upgrade and rollback

The additive migration introduces `incidents.policy_rule`, `incidents.strike_group_id`, `checks.policy_rule`, `checks.evidence`, and an index for linked strikes. It does not rewrite existing policies, trust lists, balances, or historical data.

For an existing V2 installation:

1. Build and verify a release image. Record the new and previous image IDs, preserve the installed deployment configuration, and take a verified pre-update backup. Prepare a compatible rollback image before switching.
2. Stop only the application's receiver/workers. Keep the database and unrelated services running. Apply `alembic upgrade head` with the existing migration role and explicit migration configuration, using a bounded lock timeout. Do not repeat the initial import or role bootstrap.
3. Check schema readiness, bot identity, and Telegram permissions using the new image. Pin its image ID and start a single receiver. Verify heartbeat, queue health, and incoming event processing.
4. Explicitly enable the new profile for the intended group. Confirm its mode, automatic whitelisting, threshold, exemptions, and sanctions. Historical messages are not automatically reclassified.

See [development and migrations](DEVELOPMENT.md#database-setup-and-migrations) and the [container guide](../ops/container/README.md) for supporting commands. Deployment requires a brief application restart.

To stop applying the new policy while keeping V2.10, select `standard`, Observe, or Paused for the group. This does not undo completed sanctions.

**The original V2.9 image is incompatible with schema 0008:** its startup check requires schema 0007, and its policy model rejects `moderation_profile`. Reverting application code requires a tested compatibility image that accepts the new schema and policy field. Keep the additive columns and all newer records; do not overwrite the live database with an old dump or restart legacy handlers.

## Validation and limitations

Release validation passed 266 tests on Linux with PostgreSQL 17.12; Windows passed 243 tests with 23 platform skips. Lint, formatting, dependency checks, and GitHub CI passed. Migration rehearsal and deployment verification preserved the original fields and rows of all 37 application tables.

`tests/test_community_policy.py` covers trust preservation, exemptions, status-change races, notices, sanctions, incomplete input, linked offers, and context boundaries. Provider tests use mocks. `tests/fixtures/community_policy.json` contains synthetic policy examples, not measured model results.

No independent live model-quality benchmark was completed for this release. Do not infer recall or false-positive rates from the automated tests, deployment health, or tuning examples. See [model evaluation](DEVELOPMENT.md#load-and-model-evaluation) for the evaluation workflow. Keep deployment-specific records and raw evaluation data outside the public repository.
