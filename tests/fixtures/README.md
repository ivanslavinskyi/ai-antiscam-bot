# Prompt regression examples

`prompt_crypto.json` contains 33 Russian, Ukrainian and English examples for the globally configured crypto trading policy: 14 prohibited offers/requests (including three repetitions of the reported short USDT purchase ad) and 19 protected discussions, warnings and questions.

These are synthetic expected outcomes based on the owner-approved moderation policy, not independently reviewed fraud labels or a representative quality benchmark. SCAM means a policy violation, not proof of criminal fraud. A release probe should check the expected label and, for SCAM, the configured automatic-action threshold (80% in the recorded probe). Protected cases must be OK, not merely below the threshold.

This fixture does not make network calls during pytest. Live probes require separate explicit authorization and a spending limit; credentials and raw provider reports remain outside Git. The 17 November 2026 v2.7 probe also reruns the previous 73 context and advertising cases.

`prompt_bulk_advertising.json` adds 34 cases for v2.8: 13 prohibited bulk-advertising service offers (three repeats of the reported visible ad with its contact replaced by a placeholder) and 21 protected service ads, newsletters, questions and warnings. These also use policy-based expected labels, not fraud findings. The live probe includes the prior 106 examples as regression coverage.

`prompt_boundaries.json` records the whole-prompt audit: 98 cases including targeted repetitions. Originally 83 had expected labels and 15 were observations. The owner approved three v2.9 clarifications: short concrete vacancies, ordinary investment advice and payment for an ordinary product in crypto are allowed. Their five cases (including repeats) now expect OK: 88 assertions and 10 observations remain. `expected: null` is not a passing test. Own text is normalized with production normalize() before live evaluation.

`prompt_regression.json` preserves the full 140-case historical regression set, including the crypto and bulk-advertising examples above. Do not add the overlapping fixtures to its count. `prompt_long.json` adds six full-length input/context cases, with allowed ads, prohibited offers at either end and both endorsement and criticism of a long source. The v2.9 matrix combines these 140 + 98 + 6 cases: 234 asserted outcomes and 10 observations. These fixtures are not an independent holdout dataset and do not prove general accuracy. Live evaluation must record prompt hash/version, actual usage, errors, labels and whether SCAM meets the action threshold; a false positive on a protected case blocks release.

These historical labels describe the `standard` profile. Use `community_policy.json` for the `ua_ch_refugees` profile, including the V2.11 cases for money redirects, paid tasks, wallet scams and private crypto trades. See the [evaluation workflow](../../docs/DEVELOPMENT.md#load-and-model-evaluation).
