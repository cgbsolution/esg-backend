# WS7. Supplier portal

Supplier contacts sign in without a password, answer a versioned questionnaire on a phone in English, Hindi, Kannada or Tamil, and submit with evidence and an attestation. Their answers go through checks and a reviewer before any figure is used. The company runs campaigns with scheduled reminders and escalation, and watches a status board. Everything is behind `ff_supplier_portal`.

## What a supplier does

1. Opens the link in the invitation email. It works once, for 7 days (a sign-in link asked for on the portal works for 30 minutes). With the company's setting on and a mobile number on file, they also enter a six-digit code sent by SMS.
2. Answers one section per page. Each answer is saved about a second after it is typed. Last year's answer, or a Higg import (WS4), is offered with a "Use this" button; it is never filled in silently.
3. Attaches evidence: a PDF, a spreadsheet or a photo. Photos are shrunk in the browser before upload (JPEG, longest side 2000 px). The limit is 10 MB.
4. Submits after confirming name, designation and a declaration. The time and IP are stored with them.
5. If the reviewer sends answers back, sees each comment next to its answer, changes them, and submits again.
6. Sees their scorecard if the company shares it: completeness, data-quality score (1 to 5), share of answers with evidence, and open findings (audit non-conformities plus answers sent back).

Screens: `/esg-supplier/signin`, `/esg-supplier/home`, `/esg-supplier/q/{id}`, `/esg-supplier/reminders`. Every string is in all four languages (`web/src/lib/esg/supplier-messages.ts`, checked by the type system). The old one-link page `/esg-supplier/{token}` still works for links sent before the portal.

## What the company does

| Screen | For |
|---|---|
| Value chain › Supplier campaigns | Contacts. Campaigns: partners by flag (≥ 2 % or top 10, ≥ 2 %, top 10, MSME, all) and category; due date; reminder days; overdue interval; escalation manager per category; scorecard on or off. Preview, save as draft, launch. |
| Campaign page | Status board (Not opened, In progress, Submitted, Returned, Accepted) and a per-partner table. "Remind now" and "Close". |
| Value chain › Supplier answers | Review queue. Each answer has last year's figure, the evidence with its SHA-256, and the checks that fired. Send single answers back with a comment, or accept. |
| Value chain › Questionnaires | Versions (publish, retire, new version from an existing one), wording per language with its status, machine drafting, and portal settings. |

## Design decisions

| # | Decision | Why |
|---|---|---|
| S1 | Sign-in links are random 32-byte tokens; only their SHA-256 is stored. One use. A used, expired and unknown link all get the same 410. | A database leak gives no working links. The answer does not tell whether an address is a contact. |
| S2 | The portal session lives in an httpOnly cookie (`esg_supplier`) set by the web server (`/api/supplier-session`). The browser never sees it. The web server sends it to the API as `x-supplier-session`. Consume and logout cannot be reached through the general proxy. | Script on the page cannot steal it. It is separate from staff sign-in: neither opens the other. |
| S3 | Rate limits: link requests 3 per address and 10 per IP per 15 minutes; link use 20 per IP. After five wrong SMS codes the code is locked and a new one must be asked for. Rejected attempts are committed before the error is raised. | A failed attempt still counts. |
| S4 | A contact reaches only questionnaires of their own partner code in their own company. Anything else is the same 404 as a missing id. Each request binds the tenant (P4). | Tested across partners and companies. |
| S5 | Questionnaire versions are stored per company. Published versions never change; answers keep their version. Built-in versions 1 (the questions used before the portal) and 2 (BRSR Core value-chain KPIs plus apparel chemicals, wastewater and labour) are published at seed. | Answers stay readable against the questions they were given for. |
| S6 | Answers are stored in the question's own unit. The supplier may type another listed unit (kg, MWh, m³…); the entered value and unit are kept for the reviewer. | Figures add up without conversion at report time. |
| S7 | Supplier answers never change a figure on submit. Acceptance sets the partner's supplier Scope 3 figure (Scope 1 + 2 × share of output supplied to us). The WS3 restatement rule then applies: the year's figures are calculated before and after the new total, and in a closed year every figure that moves gets a `SCOPE3_DATA` flag. A final run waits until a restatement run resolves the flags. | "Everything flows through the review queue." |
| S8 | Checks (`suppliers/checks.py`, version `s1`): negative and impossible values, a unit that does not fit, zero after a non-zero year, order-of-magnitude and year-on-year jumps, peer outliers (robust z, at least 5 peers), evidence missing or reused, and a contradiction between a Yes and a non-conformity in the site audit. Each is a block or a warning. Accepting past a block needs a reason code and a justification of at least 20 characters, recorded on the flag and in the audit log. | Same rule as the WS1 queue. |
| S9 | Wording is in `EsgTranslation`, keyed by the English text's hash. Changed English makes a translation stale, and stale wording falls back to English. Machine drafts (one AI call, logged in `ai_calls`; offline from a glossary) are marked, shown only if the company allows it, and become "checked" when a person saves them. | Unchecked machine text is never presented as checked. |
| S10 | Reminders are the job `supplier.reminders`, daily at 09:30 IST: T-14, T-7, T-2 by default, then every 7 days when late (both per campaign). Escalation goes to the category's manager, else the sustainability lead, else the value-chain team. Each send has a dedupe key, so a re-run or a retry sends nothing twice. | With Inngest configured it runs there; without, `scripts.run_due_jobs`. Time is an argument, so tests move the clock. |
| S11 | Emails carry `List-Unsubscribe` (signed link) and `Auto-Submitted: auto-generated`. "Stop reminders" turns off only reminders. Sign-in links, returned answers and acceptance still go. The link opens a page that asks to confirm, so a mail scanner following links changes nothing. | Transactional mail stays unsubscribe-safe. |
| S12 | A held email carrying a sign-in link is marked sensitive. The admin outbox shows its text only on a local demo with no mail server. Once sent, the body is replaced. | The outbox is not a way to sign in as a supplier. |
| S13 | A partner whose answers for the year are accepted is skipped when a campaign launches. A partner with an open questionnaire joins the campaign instead of getting a second one. A partner in another running campaign is skipped. | Nobody is asked twice for the same year. |

## Data

Migration `0101_supplier_portal` (numbered apart from the other workstreams' steps, so the branches merge without renumbering). New tables: `EsgSupplierContact`, `EsgSupplierLoginToken`, `EsgSupplierSession`, `EsgSupplierAuthEvent`, `EsgQuestionnaireTemplate`, `EsgTranslation`, `EsgSupplierCampaign`, `EsgSupplierAnomaly`, `EsgSupplierPrefill`, `EsgOutboxSms`. New columns on `SupplierQuestionnaire` (version, campaign, contact, attestation, submit count, opened, reminder and escalation times) and `SupplierResponse` (entered value and unit, draft, review status and comment, prefill source). The outbox gains headers and a sensitive marker. Existing rows are back-filled: answered questionnaires become submit count 1 and their answers pending review.

`EsgSupplierPrefill` is the hand-off for WS4: one row per partner, year and question, with source `HIGG_FEM` or `HIGG_FSLM`. The portal offers it ahead of last year's answer.

## Changes to existing behaviour

- The old supplier link (`/esg-supplier/{token}`) no longer writes the partner's Scope 3 figure on submit. Answers are checked and wait for review like portal answers.
- BRSR value-chain figures count only accepted answers. The BRSR block shows how many wait for review. With the demo seed, KAVERI shows 4 respondents and 4 awaiting review.
- The partner detail API returns each answer's review state and comment, and the questionnaire version.
- The demo seed adds, per company: 10 fictional supplier contacts for the flagged partners, FY 2024-25 answers for them (so last year's figures and year-on-year checks have something to compare with), one running campaign, and hi/kn/ta machine drafts of version 2. Contact names and addresses are invented.

## Tests

- `tests/esg/test_supplier_rules.py` (21): questionnaire rules, units, visibility, problems, checks, data-quality score.
- `tests/esg/test_supplier_portal.py` (14, in-process, rolled back): the acceptance flow end to end (campaign, invitation link, partial save, new link, evidence, attestation, return of one answer, comment seen, resubmission, acceptance setting Scope 3 to 493.8 = 1,234.5 × 40 % with the disclosure flag), single-use and expiring links, rate limits, the SMS code, isolation between partners and companies, the flag, blocking checks, BRSR using accepted answers only, the old link, reminders over simulated days (T-14, T-7, T-2, then late at +1, +8 and +15 with escalation), the stop-reminders link, versions and translations, the outbox hiding links, and no second request to an accepted partner.
- `web/e2e/specs/supplier-portal.spec.ts`: the same flow in a browser. The company side runs on a desktop; the supplier runs on a Pixel 7 viewport, switches to Kannada, saves part of the answers, comes back with a link asked for on the sign-in page, submits with two files, sees the returned comment and resubmits.

Run the browser test against a throwaway copy of the demo database. It adds a contact and a campaign.

## Limits and follow-ups

- **Hindi, Kannada and Tamil need a native speaker.** The portal's own strings and the questionnaire drafts were machine-assisted. The questionnaire drafts are marked as such in Value chain › Questionnaires.
- **SMS is held, not sent.** Codes go to `EsgOutboxSms`; no SMS provider is connected. The setting is off by default.
- **X-Forwarded-For.** The API believes it only from loopback or `ESG_TRUSTED_PROXIES`. The web server passes on what it receives, so in production it must sit behind a proxy that appends the client's address. Otherwise rate limits and the attestation IP see the proxy.
- New questionnaire versions are edited as JSON by an ESG administrator. A form-based editor is a follow-up.
- A partner with no contact at launch is reported, not queued. Add the contact and start a new campaign for them.
