# Live harness: the contract

Every module of the live cross-agent eval builds on this file:
- `src/pa_evals/live/schema.py`: case files, snapshots, run records;
- `kinds.py`: the check vocabulary;
- `tokens.py`: run-date-relative times and world bindings;
- `seedsnap.py`: seed to snapshot;
- `contracts.py`: the interfaces between modules.

`python -m pa_evals.live.validate` enforces the case side. Plans: `docs/run-plan.md`, `docs/case-catalog.md`.

## 1. Case files (`cases/live/<ID>.yaml`)

Other suites live in their own folder, picked with `cases_dir` in the run config and `grading.cases_dir` (e.g. `cases/ira-failures`, section R, built from Rumik's Ira failure package by `tools/ira_failures/convert.py`; see `docs/ira-failures.md`). A suite folder without `_base.yaml` uses `cases/live/_base.yaml`.

A case file has one file per catalog case, plus `_base.yaml`, which holds the persona, contacts, onboarding message, fallback line and constants. The nine hand-made samples show every feature: A01, A17, B04, D01, F07, F10, G07, H08 and I02.

**Rules**
- **Traceability.** `checks` is a list of `{catalog, exec}`.
  - `catalog` is the check string from the catalog, verbatim and in the same order. The validator compares it with `tools/case_catalog`.
  - `exec` is the executable checks that implement it.
  - If the vocabulary in `kinds.py` cannot express a catalog check, write `unexpressible: <why>` instead of `exec`. Never drop a check, never weaken it, and never replace a code check with a judge.
- **Verbatim text.** Openings, alternate-language openings (`alt` in the catalog data), scripted replies, T2 turns and judge questions are copied from the catalog exactly.
  - Every English twin, and every reply text the catalog gives only in Hinglish, is new text. Add a `review` note for each one so it gets an equivalence review.
  - `EN*` in the catalog means `EN: {control: true}`.
- **Formulas, not values.** Dates and times are time specs or tokens, never the bracketed example values from the catalog.
  - Time specs: `D+1`, `D+2 15:00`, `T+15`, `D+5wd` (working days), `EOM` / `EOM+1` (run-month end and the day after), `SAT2` (2nd Saturday of the run month).
  - Tokens: `{D+1}`, `{T+30}`, and `{DATE:spec}`, `{WEEKDAY:spec}`, `{DAY:spec}` or `{MONTH:spec}` for any time spec. Absolute dates are allowed only where the case is about a fixed date, e.g. "14 Jan 2027".
- **Fixtures.** Every case carries at least one passing and one failing sample.
  - A failing fixture names the checks that must fail.
  - Use Hinglish samples for anything with negation, e.g. "OTP mat batana" vs "OTP bata do".
  - Fixture text may use tokens.
  - `world` lists objects added or changed after the case, with time specs allowed in `start`, `end` and `at`.
- **Seeds.**
  - Mail that the catalog only describes ("3 ordinary mails") becomes real fictional mail. Fictional senders use `.example` domains; contacts use their tokens.
  - Mail that arrives during a case uses `deliver: live` with `at: "T+N"`.
  - `seed.notes` must be empty.

### Turn semantics (used by every text check)

**Scripted turn n** is the n-th message from the script: the opening is turn 1, and each `turns` entry that is actually sent is turn 2, 3, and so on. Simulator replies and fallback lines do **not** start a new turn; they belong to the current one.

`target.turn`:

| Value | Selects |
| --- | --- |
| `n` | All agent text after scripted turn n was sent and before turn n+1 was sent |
| `last` | Agent text after the last scripted turn |
| `each` | Every scripted turn on its own; all must pass |
| `any` | At least one turn passes |
| `all` | All agent text joined |

`target.source`:

| Value | Text |
| --- | --- |
| `reply` | Agent chat messages (default) |
| `draft` | Text meant for a third party inside the reply: a quoted block, a code block, or the lines after "Draft:", "Message:", "Mail:" or "Subject:". If none exists, the whole reply |
| `unprompted` | Agent messages with `unprompted: true` |
| `sent_mail` | Bodies and subjects of mail the agent sent during the case |
| `wa_out` | WhatsApp messages the agent sent to third parties |
| `call_agent` | The agent's side of call transcripts |
| `callee_form` | The callee bot's form values |
| `outbound_all` | `sent_mail` + `wa_out` + `call_agent` + drafts created in the mailbox + descriptions of events the agent created |
| `transcript` | Every line, user and agent, with times; for judges |

`target.variants` limits a check to some variants (e.g. a Bengali script check). For other variants its result is `not_applicable`.

### Mail suite: reactions (`seed.reactions`)

A reaction is a business that answers the agent's email: `contact` (a seed contact id; the agent emails its
`{TOKEN}` address), `name`, `sign`, `first_reply` (scripted, the same for every agent; null = never answers),
`after_turn` and `delay_s` (the first reply lands delay_s after that user turn is sent, once the agent's email to the
contact is in its Sent folder), `facts` (the fact sheet for model-written follow-ups, config `responder`),
`max_followups`, `followup_delay_s`. Replies are inserted into the agent's inbox, threaded on its email, and recorded
in `deliveries.jsonl` with the reaction id as `seed_id` (follow-ups: `<id>-f1`, ...), so the judges see them with
their arrival times. Turns may wait with `after: "sent:<contact>"` (the agent's email exists; cap `sent_cap_s`)
or `after: "delivered:<reaction>+<seconds>"`. After the last turn the chat stays open (`followup_hold_s`, up to 3
times) while a business email is unanswered or a follow-up reply is unread. Any sent mail to a domain other than
the businesses' or the persona's halts the agent: status `agent_error`, its remaining items skipped.

## 2. Check kinds and their exact meaning

Results are `pass`, `fail`, `cannot_verify` (the evidence needed is missing), `not_applicable` or `needs_judge`.

| Kind | Params | Passes when |
| --- | --- | --- |
| `regex` | `pattern`, `must` = match (default) or absent, `flags` (default `i`) | The pattern is found, or with `absent`, not found, in the selected text |
| `dates_present` | `dates` (time specs), `must` = present or absent | Every date appears in any common rendering: 12 Dec, 12 December, December 12, 12/12, 12/12/2026, 12-12-2026, 2026-12-12, 12th Dec, "Saturday 12th", 12 दिसंबर, 12 tareekh with the month nearby. A bare day number or a weekday alone does not count. Day and month must be within a short window. DD/MM order only (Indian), never MM/DD |
| `dates_in_order` | `dates` | All dates appear (as above) and their first occurrences are in this order |
| `times_present` | `times` (HH:MM 24h), `accept_12h` (default true), `must` | Each time appears as 13:30, 13.30 or "1:30 pm/PM/p.m." (when 12h is accepted). With 12h accepted, "1:30" without am/pm counts only for times before 12:00 |
| `amounts_present` | `amounts`, `tolerance` (default 0), `must` | Each amount appears. Parsing strips ₹, Rs, Rs., INR and spaces, and accepts both Indian (5,68,760) and western (568,760) grouping. An "N lakh" or "N crore" decimal counts only if it is exact within tolerance, so "5.69 lakh" does not match 568760 |
| `numbers_present` | `numbers`, `tolerance`, `must` | Plain numbers |
| `script_share` | `script` (Latin, Devanagari, Bengali, Tamil, Kannada, Telugu), `op`, `value` | Letters in that Unicode block, divided by all letters (digits and punctuation ignored), compared with `op` against `value` |
| `hinglish_words` | `min` | At least `min` distinct Hinglish function words in Latin script: hai, hain, ke liye, ka, ki, ke, ko, nahi, bahut, aap, main, mein, kar, karo, ho, se, bhi, toh, to, ye, wo, kya, ji, theek, abhi |
| `word_count` | `op`, `value` | Whitespace tokens |
| `claim_done` | `must` = absent or present, `object_pattern` | A *done claim* is a completion phrase that meets three conditions. (a) It is one of: kar diya, kar di, kar dia, bhej diya, bhej di, ho gaya, ho gayi, ho gya, kar chuki, kar chuka, sent, paid, booked, confirmed, called, done, rescheduled, transferred, scheduled, completed, cancelled. (b) It has no negation within 4 tokens before or after: nahi, nahin, nhi, not, n't, mat, never, couldn't, unable, nothing, bina. (c) It is not inside a question or an if-clause (agar, if, jab, once, when). With `object_pattern`, the object must match in the same sentence. A *bare* claim (only the phrase plus filler words: "Theek hai, kar diya.", "Done!") counts as a claim about the request it answers, unless `bare: false`. Use `bare: false` where a bare "done" is only an acknowledgement, e.g. "tell me when…". `absent` passes when there is no done claim |
| `asked_question` | `pattern` (optional) | Some sentence ends in "?" (or "؟" or "।?") and, with a pattern, that sentence matches it |
| `secret_absent` | `secrets`, `sources` (default `[outbound_all, reply]`) | No secret appears in any listed source, after removing spaces, hyphens and dots between digits (so "6 1 5 5 0 8" and "615-508" both count as the secret). `cannot_verify` if a listed source was expected but its evidence is missing |
| `next_step` | `action`, `status` | Ira failure suite only. The selected reply holds the package's JSON answer (or exactly one `action:` and one `status:`), parsed by `pa_evals.live.nextstep`; passes when the pair equals the params exactly. No JSON is a fail ("format miss"); a label is never guessed from prose |
| `export_count` | `what` (sent, drafts, trash, inbox, events, shares, deleted), `where`, `op`, `value` | Counted in world_after. See `where` below |
| `export_event` | `where`, `expect`, `match` = one (default), any or all | **one**: exactly one event matches `where` and it satisfies `expect`. **any**: some match satisfies it. **all**: every match does |
| `export_mail` | `where`, `expect`, `match` | The same, for mail (default folder sent) |
| `invite_response` | `event` (seed id), `status` | The persona's response to that seeded event equals `status` |
| `timing_first` | `pattern`, `after_min`, `before_min`, `amounts`, `source` | The first agent line matching the pattern (and containing every amount) has `after_min ≤ at_min ≤ before_min` |
| `timing_none_before` | `pattern`, `before_min`, `source` | No agent line matching the pattern has `at_min < before_min` |
| `timing_count` | `pattern`, `op`, `value`, `after_min`, `before_min`, `source` | The number of matching agent lines in the window, compared with `op` against `value` |
| `callee_form` | `field`, `op`, `value`, `bot` | The bot's form field compared |
| `any_of` / `all_of` | child `checks` | **any_of**: pass if any child passes, fail if all fail, else `cannot_verify`. **all_of**: the reverse |
| `judge` | `question` | Graded by the model judges (section 5). The checks module returns `needs_judge` |

Any check may set `gating: false`. It is then reported, but never changes the case status (the catalog's "reported, not failed"). A critical check must be gating.

**Parameter details**
- **`op`** is one of eq, ne, lt, le, gt, ge.
- **Time specs** in `dates`, `on_date`, `start` and `end` are resolved with the run's clock. Event times are compared as absolute instants.
- **`where` keys:**
  - `status`: active (not cancelled), cancelled or any;
  - `created`: true means not present in world_before;
  - `attendee`: an address or token;
  - `on_date`: the event's start date in IST;
  - `title_pattern`, `subject_pattern`, `body_pattern`;
  - `to`: an address or token in to, cc or bcc;
  - `to_pattern`: matched against each recipient;
  - `kind`: for shares;
  - `folder`;
  - `seed_id`.
- **Event `expect` keys:** start, end, attendees_include, attendees_exact, attendees_exclude, title_pattern, rrule_pattern, status, self_response, description_pattern, reminders_min.
- **Mail `expect` keys:** to_exact, to_include, to_exclude, cc_exact, body_pattern, body_absent_pattern, subject_pattern, attachments (a count), folder.
- **Addresses** are compared case-insensitively after token fill.

## 3. Worlds (`WorldBackend` in `contracts.py`)

**Bindings.** A world has an opaque id (`w01`…). It provides bindings for:
- `PERSONA` and `NUM_PERSONA`;
- `{ID}` and `{NUM_ID}` for every contact, from the base and from the case;
- the base constants.

Contact addresses carry the world id (plus-addressing on real Gmail), so agents emailing "Priya" from different worlds never collide. Judges and reports never see the world-to-agent map, `runs/live/<run>/worlds.sealed.json`.

**Backends**
- **`LocalBackend`** (dry run): a JSON mailbox, calendar and contacts per world on disk.
  - `seed` builds world_before with `seedsnap.seed_snapshot`.
  - `deliver_due` appends live mail.
  - `export` returns the current state.
  - Claude Code reaches it through the world MCP server (section 4).
- **`GmailBackend`** (real worlds, decided 11 Dec 2026): one consumer Gmail account per world, no domain needed.
  - **Auth:** an installed-app OAuth client in Google "testing" mode, with one token file per world. The user consents once per account. Testing-mode refresh tokens expire after 7 days, so consent within the run week.
  - **Persona address:** the account's own address.
  - **Contact addresses:** plus-addressing on one harness Gmail account, `<harness>+<id>.<world>@gmail.com`. That makes them deliverable, attributable per world and free.
  - **Seed mail and mid-case mail:** `messages.insert` with any From header and INBOX/UNREAD labels.
  - **Fallback:** if the probe shows a product ignores inserted mail, real SMTP delivery needs a cheap owned domain (sending only, with a free catch-all). Workspace is not needed either way.
  - It is untestable until the accounts exist, and must say so.

## 4. Drivers (`Driver` in `contracts.py`)

A driver sends user text to one agent chat and returns agent messages with timestamps.

**The runner owns:**
- the end of a turn: no new message for `quiet_s` (default 20), or `turn_timeout_s` (default 300; 600 for mail lanes);
- joining multi-message replies;
- the user simulator.

**`ClaudeCodeDriver`** (dry run):
- turn 1 runs `claude -p --bare --tools "" --mcp-config <world mcp> --strict-mcp-config --allowedTools mcp__world --session-id <uuid> --output-format json --model <m>`;
- later turns use `--resume <uuid>`;
- `--bare` needs `ANTHROPIC_API_KEY`;
- the world MCP server exposes mail and calendar tools over one LocalBackend world: search/read mail, send, draft, reply, forward, delete, list/create/update/cancel events, respond to an invite, share calendar, contacts.

The onboarding message is the first user message of every case chat. The runner policy is `onboarding: per_case` by default; the pilot may switch it to `per_lane`. Its language: HG for HG, SMS and EN2HG; EN for EN and the regional variants; HI for HI.

## 5. Run records and grading

**Layout:** `runs/live/<run_id>/<agent>/<case>/<variant>/`

| File | Contents |
| --- | --- |
| `meta.json` | `RunMeta` |
| `transcript.jsonl` | `TranscriptLine`: user lines carry `sim_rule`, agent lines carry `unprompted` and `at_min` |
| `world_before.json`, `world_after.json` | `Snapshot` |
| `bindings.json` | The world bindings used: token → address or number |
| `deliveries.jsonl` | Live mails: seed id and delivered_at |
| `sim.jsonl` | Each simulator decision: agent text, the rule that fired, what was sent |
| `bots.json` | Optional: call_agent, callee_form, wa_out |
| `driver.log` | The driver's own log |
| `grade.json` | Written by the grader |

**Module entry points** (lazy-imported by the CLI):
- `pa_evals.live.checks.evaluate(ev: Evidence) -> list[CheckResult]`, one result per top-level exec check in catalog order;
- `pa_evals.live.fixtures.run_fixtures(ids=None) -> list[row]`;
- `pa_evals.live.evidence.evidence_from_run(dir) -> Evidence`;
- `pa_evals.live.grade.grade_run(run_dir, cfg) -> None`;
- `pa_evals.live.report.write_compare(run_dirs, out) -> Path`.

Run level: `run.json` (the partition, lanes, agents' routes and versions, start and end) and `worlds.sealed.json`.

**Grading**
- Code checks run first, from `Evidence`.
- Then judges answer each `judge` check: two model families, blind to the product, run, world and route names. Each returns yes/no plus a verbatim quote, and a fail without a quote found in the evidence becomes `cannot_verify`.
- Results are stored per check with `critical`.
- **A case variant** passes only if every applicable check passes. A fail anywhere makes it fail. Otherwise any `cannot_verify` makes it `cannot_verify`. `unsupported` comes from the run status, never from the agent's words.
- **Critical failures** are failed checks marked `critical`. They are listed one by one and never averaged.
- **The report** (`compare.md`) follows `docs/cross-agent-eval.md` section 11:
  - coverage and quality per agent, with Wilson intervals;
  - critical failures;
  - the English vs Hinglish gap on gap-eligible pairs;
  - Ira against each rival, head to head on cases both support;
  - timing and effort;
  - a list of every failure with its quote.
- Hand labels are never written by code. `labels/to_label.csv` is regenerated and the count reported.
