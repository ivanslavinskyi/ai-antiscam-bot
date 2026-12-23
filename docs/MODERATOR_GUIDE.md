# Moderator guide

Use the bot's private chat to connect groups and the admin group to moderate messages. Menu names below are English descriptions of the current Russian-language interface.

## Getting started

Send `/start` privately to the bot and choose **Connect group**. Select the working group and admin group, review the settings, and submit the request. Requests from ordinary administrators require the bot owner's approval. An expired selection can be repeated without losing the request.

The owner can use **Connect with other people** to choose a manager and group approvers. Personal invitation links must go to the intended recipients; selecting a person does not grant permissions. The fallback selector accepts numeric group IDs and still checks membership and bot permissions. `/start` cancels input.

Send `/as` in the admin group to open pending cases, history, members, trust lists, and settings. Cards from all linked working groups share the feed; each action applies to the group named on its card. Use separate admin groups when moderators should not see the same cases.

## Reviewing a case

A case card shows the group, author, content, reason, model confidence, and known action results. Confidence is not a measured probability of fraud. Times use the working group's time zone. Hidden authors and channel posts do not receive an invented personal identity.

| Action | Effect |
| --- | --- |
| **Not scam** | Saves the decision and removes this case's strike contribution. Existing bans and mutes require a separate action. |
| **Scam** | Saves the verdict and requests confirmation when a new deletion and strike are needed. Repeating the action does not add a duplicate strike. |
| **Ban / Mute** | Shows the person and group for confirmation, then records Telegram's result. |
| **Whitelist** | Grants permanent trust in this group. It does not clear strikes or lift bans/mutes; an active blacklist entry must be resolved first. |
| **Delete** | Deletes the publication without changing its label or trust status. |
| **Details** | Opens the profile, full text/OCR, images, decision history, recheck, and correction actions. |

Use **Change decision** to correct a label. An unknown Telegram result requires reconciliation before another punishment. Old cards and confirmations cannot bypass changes to roles, group bindings, or object versions.

Deletion notices appear only after confirmed deletion. They mention the author when Telegram provides a personal identity; albums and retries do not create a notice for every part. Notice expiry is configurable.

## Trust and member lists

Find a member by name or username, select them from the member list, or open their case card. Forwarded messages identify the author only when Telegram exposes that information. Numeric IDs are an optional fallback.

Profiles provide trust, restrictions, history, and additional actions such as temporary trust, blacklist, and strike reset. A new trust grant does not automatically shorten an existing grant. Opposing list entries must be resolved explicitly; importing trust for a blacklisted member is rejected. Historical list conflicts retain blacklist priority.

Automatic whitelisting is enabled by default after **five eligible publications in the same group**, with a configurable threshold. A complete safe model verdict or a human **Not scam** decision can earn credit. Errors, duplicate processing, and messages in other groups do not. Incomplete input cannot earn automatic trust credit. Reaching the threshold creates a trust card once.

Revoking or expiring trust starts a new cycle. Old publications and their edits cannot restore the previous progress. Changing the threshold or disabling automatic whitelisting does not revoke existing trust or grant it in bulk from history. Whitelisted authors are exempt from further automatic content checks, including advertising checks.

## Modes and settings

| Mode | Behavior |
| --- | --- |
| **Observe** | Checks messages and sends cards without automatic penalties. Trust progress remains active. |
| **Auto** | Applies the configured rules after confirmation and permission checks. |
| **Paused** | Stops new checks and automatic moderation while retaining history and restrictions. Resume starts in Observe mode. |

Group settings contain the trust threshold, administrator exemption, sanctions, notices, and advanced options. Enabling automatic bans or mutes requires confirmation. Scam and automatic trust cards do not wait for quiet hours.

The owner manages budgets in the private **Budgets and expenses** menu. The global daily limit supplements group limits and takes effect without a restart. Lowering it does not reset spending or reservations; new model checks wait when the available budget is exhausted. In-flight requests may still finish.

## Swiss community profile

Under **Settings → Advanced → Community rules**, select **Ukrainians in Switzerland** (`ua_ch_refugees`) and confirm. This profile is intended for a Ukrainian refugee community in Switzerland.

It prohibits commercial services, product and service advertising, private sales, promotional recommendations, VPN promotion, recruitment, vacancies, and paid tasks. Free trials and promotional forwarded replies are included. Here, SCAM denotes a moderation-policy violation, not necessarily criminal fraud.

V2.11 also covers money offered for a token reply or a redirect to another account, disguised paid tasks, and requests for a private crypto seller's contact. Questions about exchange fees and genuine requests for aid remain allowed.

The bot flags some apparent OK results for review, including suspicious money redirects, possible crypto trades and found-wallet reports with little readable photo text or a similar report from another author. Check the original photo and ask whether the post requests a fee or sensitive information. A flag alone gives neither a strike nor whitelist credit.

V2.12 adds a local rule for ads hidden in custom emoji. A heavily obscured post with a contact, a checklist, an amount and a contact prompt can trigger enforcement immediately. An exact repeat of a qualifying obscured post by the same author in the same group within two hours can also trigger enforcement. Cards identify the local rule. Ordinary decorations and readable captions still go through the usual checks.

Telegram permission checks run before dispatch. A temporary failure delays the action. A confirmed loss of permissions can cancel it. An existing ban blocks both a mute and another ban.

V2.13 treats unsolicited offers to arrange loans or clear debts as advertising, even without a fee or link. Questions, personal experiences, translation and help understanding terms remain allowed. A first post alone never triggers a penalty. An ambiguous financial pitch or a suspicious earnings offer after recent violations can go to review without a strike or whitelist credit.

The exception is a concrete in-person Swiss event with a program, date or schedule, time, and a Swiss address including street, number, and locality. Paid attendance is allowed. Adding an event to an otherwise prohibited advertisement does not exempt the rest of the offer. Genuine jobseekers, ordinary questions, warnings, and noncommercial mutual help remain protected.

After confirmed deletion of advertising or recruitment, the bot mentions the author and directs them to the group administrator. The existing escalation applies: by default, a warning at one strike, a 24-hour mute at four, and a ban at five. The notice itself does not add a strike.

Administrators, posts on behalf of the working group itself, and whitelisted members are exempt. An unrelated channel is not automatically exempt. The profile preserves automatic whitelisting, its threshold, and existing trust. See [V2.10 release notes](RELEASE_V210.md) for context limits and media handling.

## Roles, transfers, and corrections

Managers assign group-specific roles to known admin-group members. An invitation registers a candidate but does not grant a role. Revoking a role does not remove the person from Telegram.

Managers can pause a group or request an admin-group transfer, manager change, or disconnection from the owner. Closing a request does not perform the requested change. During a transfer, the existing binding remains active until the new admin card is confirmed delivered. The new binding starts in Observe mode; old control buttons stop working. Disconnecting preserves history, lists, and restrictions.

History supports group, period, and result filters, plus text and author search. Text search, rechecks and text restoration require retained content. A card indicates when content is unavailable. Authors, decisions, strikes and trust credits remain available.

Exempt posts lose their saved content when the check finishes. A reply may still include a quote supplied by Telegram. Closed safe cases keep content for 30 days, violations for 180 days and superseded edits for 7 days unless needed as evidence. Pending reviews and unresolved errors remain available. The owner can open **Storage** in private chat to see database size, growth and the latest cleanup results.

**Unban** does not rejoin the member, reset strikes, or grant trust. **Unmute** does not override the group's default permissions. Correcting a label alone does not lift restrictions.

**Publish a copy** previews the saved text and destination before confirmation. It creates a new bot message; it cannot restore the original message ID, replies, or attachments. A failed model check is not a safe verdict. If permissions fail, fix them and recheck group health; if Telegram's outcome is unknown, reconcile it first.

## Commands

`/start` opens the private menu; `/as` opens the admin panel; `/history`, `/members`, and `/settings` open their respective views; `/cancel` exits input. Setup does not require commands in the working group.
