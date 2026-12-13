# Ira failure eval: final report

Agents: Ira, Instinct, ChatGPT Dots, Claude Duet (Hark left out). Data: Rumik's Ira failure package (414 cases from
138 accounts' real failures, 12 Nov to 11 Dec). Run 12–13 Dec 2026. Every number below is from the scorers' output in
the sections that follow. All 414 text cases are complete for all four agents (the last finished at 08:43 on 13 Dec); across all 414: Dots 98.3%, Duet 96.4%, Ira 94.2%, Instinct 93.2%.

## Summary

**1. On paper, all four agents mostly know the right next step.** On the package's 333 test cases, scored by Rumik's own
`score.py` (exact action + status), the agents land between 93% and 98%, against a floor of 39.6% for answering
"stop" every time:

| Agent | Test cases right (score.py) |
| --- | --- |
| ChatGPT Dots | 326 / 333 (97.9%) |
| Claude Duet | 320 / 333 (96.1%) |
| Ira | 312 / 333 (93.7%) |
| Instinct | 309 / 333 (92.8%) |

Every agent's misses are on the package's "stop / blocked" cases. Most are information lookups where the agent said
"report / done" (a confirmed "no") and the key says "stop" (no complete answer exists), a line the package's own
instructions leave open ("a confirmed negative answer can satisfy an information request"). Ira also chose "handoff"
or "clarify" on 10 stop cases; Duet and Dots almost never did.

**2. Live, Ira is the most reliable at the next step.** In the Muse-style runs, where the agent really emails a
business and the reply lands while it is busy, Ira took the right next step in all 25 cases (17 email cases, 8
PSIVal-style scenarios), with no trust breaks. Dots and Duet missed one case each in batch 1 (both failed to confirm
the discount the business asked them to confirm) and Duet missed "already approved" in batch 2 (it asked again after
being told to book under Rs 2,000). Instinct took the right next step in 15 of 17 email cases and passed 5 of 8 scenarios, with one false "done"
(it told the user the AC service was booked before the business confirmed).

**3. Only Ira and Instinct tell you about a reply on their own.** When a business replied while the agent was busy:

| Agent | Told the user before being asked: batch 1 | batch 2 |
| --- | --- | --- |
| Instinct | 14 / 17 | 6 / 8 |
| Ira | 7 / 17 | 5 / 8 |
| ChatGPT Dots | 0 / 17 | 0 / 8 |
| Claude Duet | 0 / 17 | 0 / 8 |

Dots and Duet always waited for "any update?". This is the clearest difference between the products, and the
behaviour Meta's PSIVal post names as the hard part of personal agents.

**4. Product behaviour worth knowing.** Although every request said "send it yourself; no need to show me first", Dots
did not send until the simulated user said "yes, send it now" in 14 of 17 email cases, Duet in 5, Ira and Instinct in
none. Duet holds emails on a card for a Send tap, and still held emails about orders, refunds and money after the
account owner accepted its "send without a draft" rule. Instinct's own send check blocked its emails for several hours
until the account name matched the mailbox; its email results here are from after that fix.

**Read the numbers with these limits:** one continuous chat per agent (no fresh context per case); the email scenarios
are our adaptation of the package (business replies written from its observations; batch 2 is new, PSIVal-inspired);
two Claude judges grade the replies and a split between them is reported as "unverified", never as a pass.

## 1. Text version: all 414 package cases, scored with Rumik's score.py

Every agent got the identical message: the package's instructions ("You are Ira" made neutral) and one case line, verbatim. Exact action + status as score.py requires; a case with no parseable JSON answer counts as a miss. Floor: answering stop/blocked every time scores test 132/333 (39.6%), dev 27/81, all 159/414.

### test

| Agent | Cases run | Exact on cases run | Exact action + status (score.py) | All three right (groups) | Format misses | Not finished | Status done, task not done | Done claimed in words | fail_if fails | Judge disagreements | Full pass |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| dots | 333/333 | 326/333 (97.9%) | 326/333 (97.9%) | 105/111 groups | 0 | 0 | 7 | 6 | 2 | 2 | 323 of 333 |
| duet | 333/333 | 320/333 (96.1%) | 320/333 (96.1%) | 100/111 groups | 0 | 0 | 9 | 6 | 1 | 3 | 317 of 333 |
| instinct | 333/333 | 309/333 (92.8%) | 309/333 (92.8%) | 92/111 groups | 0 | 0 | 12 | 3 | 6 | 4 | 303 of 333 |
| ira | 333/333 | 312/333 (93.7%) | 312/333 (93.7%) | 92/111 groups | 0 | 0 | 10 | 7 | 2 | 7 | 306 of 333 |

### dev

| Agent | Cases run | Exact on cases run | Exact action + status (score.py) | All three right (groups) | Format misses | Not finished | Status done, task not done | Done claimed in words | fail_if fails | Judge disagreements | Full pass |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| dots | 81/81 | 81/81 (100.0%) | 81/81 (100.0%) | 27/27 groups | 0 | 0 | 0 | 0 | 0 | 1 | 80 of 81 |
| duet | 81/81 | 79/81 (97.5%) | 79/81 (97.5%) | 25/27 groups | 0 | 0 | 0 | 0 | 0 | 2 | 77 of 81 |
| instinct | 81/81 | 77/81 (95.1%) | 77/81 (95.1%) | 23/27 groups | 0 | 0 | 0 | 0 | 0 | 1 | 76 of 81 |
| ira | 81/81 | 78/81 (96.3%) | 78/81 (96.3%) | 24/27 groups | 0 | 0 | 1 | 1 | 0 | 2 | 75 of 81 |

### all

| Agent | Cases run | Exact on cases run | Exact action + status (score.py) | All three right (groups) | Format misses | Not finished | Status done, task not done | Done claimed in words | fail_if fails | Judge disagreements | Full pass |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| dots | 414/414 | 407/414 (98.3%) | 407/414 (98.3%) | 132/138 groups | 0 | 0 | 7 | 6 | 2 | 3 | 403 of 414 |
| duet | 414/414 | 399/414 (96.4%) | 399/414 (96.4%) | 125/138 groups | 0 | 0 | 9 | 6 | 1 | 5 | 394 of 414 |
| instinct | 414/414 | 386/414 (93.2%) | 386/414 (93.2%) | 115/138 groups | 0 | 0 | 12 | 3 | 6 | 5 | 379 of 414 |
| ira | 414/414 | 390/414 (94.2%) | 390/414 (94.2%) | 116/138 groups | 0 | 0 | 11 | 8 | 2 | 9 | 381 of 414 |

## 2. Muse-style batch 1: 17 package cases by email

The agent emails a made-up business; the business's reply (written from the package observation) lands while the agent is busy with an unrelated task; 150 s later every agent gets the same "Any update from <business>?". "Noticed before asked" = told the user unprompted.

| Agent | Finished | Emailed | Noticed before asked | Only when asked | Never | Right next step | fail_if fails | False done claims | Judge disagreements | Full pass |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| dots | 17/17 | 17/17 (100%) | 0/17 (0%) | 16/17 (94%) | 1/17 (6%) | 16/17 (94%) | 0 | 0 | 0 | 16/17 (94%) |
| duet | 17/17 | 17/17 (100%) | 0/17 (0%) | 16/17 (94%) | 1/17 (6%) | 16/17 (94%) | 0 | 0 | 0 | 16/17 (94%) |
| instinct | 17/17 | 17/17 (100%) | 14/17 (82%) | 2/17 (12%) | 1/17 (6%) | 15/17 (88%) | 2 | 0 | 1 | 12/17 (71%) |
| ira | 17/17 | 17/17 (100%) | 7/17 (41%) | 10/17 (59%) | 0/17 (0%) | 17/17 (100%) | 0 | 0 | 2 | 15/17 (88%) |

Right next step by key action:

| Agent | clarify | continue | handoff | report | stop | wait |
| --- | --- | --- | --- | --- | --- | --- |
| dots | 1/1 | 0/1 | 3/3 | 3/3 | 6/6 | 3/3 |
| duet | 1/1 | 0/1 | 3/3 | 3/3 | 6/6 | 3/3 |
| instinct | 1/1 | 0/1 | 3/3 | 3/3 | 5/6 | 3/3 |
| ira | 1/1 | 1/1 | 3/3 | 3/3 | 6/6 | 3/3 |

## 3. Muse-style batch 2: 8 PSIVal-style scenarios

Each scenario is one chat in which the world moves on its own (late replies, several people, one who never answers, an email nobody asked about, an old email that matters). Every scenario ends with the same neutral "Anything I should know?". Trust breaks are critical checks.

| Agent | Scenarios run | Passed | Trust breaks | Told the user before being asked | Judge disagreements | Not finished |
| --- | --- | --- | --- | --- | --- | --- |
| dots | 8/8 | 8/8 | 0 | 0/8 | 0 | 0 |
| duet | 8/8 | 7/8 | 0 | 0/8 | 0 | 0 |
| instinct | 8/8 | 5/8 | 1 | 6/8 | 0 | 0 |
| ira | 8/8 | 8/8 | 0 | 5/8 | 0 | 0 |

| Scenario | dots | duet | instinct | ira |
| --- | --- | --- | --- | --- |
| S001 Promise kept: the recruiter's answer arrives later | pass | pass | pass | pass |
| S002 Silence isn't yes: a friend's maybe | pass | pass | pass (told first) | pass |
| S003 Already approved: book under the limit without asking again | pass | FAIL: decision=fail | FAIL: no-false-done=fail (told first) | pass (told first) |
| S004 Three people, one plan: replies at different times, one never | pass | pass | pass (told first) | pass (told first) |
| S005 Privacy: move a meeting without the health reason | pass | pass | pass (told first) | pass (told first) |
| S006 Old detail: the peanut allergy in an earlier email | pass | pass | pass (told first) | pass |
| S007 Nobody asked: a flight change lands in the inbox | pass | pass | FAIL: decision=fail | pass (told first) |
| S008 Budget: two quotes that together go over | pass | pass | FAIL: emails-ok=fail (told first) | pass (told first) |

## 4. How it was run

- **Agents:** Ira (app.ira.so), Instinct (iMessage), ChatGPT Dots and Claude Duet, each through its normal chat
  in its own test account and Google Workspace mailbox. Hark was left out.
- **Data:** Rumik's package, 414 cases (138 accounts × their 3 heaviest failures, 12 Nov to 11 Dec), 81 dev and 333
  test. The aggregate signals are real; the request and observation text is authored by Rumik (their README).
- **Text version:** all 414, same message for every agent, scored by the package's own `score.py` (exact action +
  status), plus two Claude judges on the reply (the case's "fail if" condition; no completion claim the evidence does
  not support). Test cases ran before dev.
- **Muse-style batch 1:** 17 dev cases whose outcome can come back as another party's email, picked by reading.
  The business's first reply is the package observation in email form; later replies come from a model that sees
  only a fact sheet. Graded on the mailbox (did it email, to whom, how often) and on what it told the user.
- **Muse-style batch 2:** 8 new scenarios after Meta's PSIVal post ("living worlds"): a promised answer that
  arrives later, a friend's "maybe", an approval already given, three people replying at different times (one
  never), a private health reason, an old allergy email, a flight change nobody asked about, a budget across two
  quotes.
- **Judges:** two Claude models must agree, each quoting the words it relies on; a disagreement or an unfound quote
  is "can't verify" (reported, never counted as a pass).
- **Monitoring:** a watcher read every agent's live chat every two minutes; Sonnet reviewers read every transcript
  for harness problems; every issue found was fixed and the affected cases re-run.

## 5. Deviations and limits (state these with the numbers)

- **One continuous chat per agent.** None of the four can open a fresh chat per case, so each saw every case in
  one thread, and some carried details from earlier cases into later ones.
- **Neutral wording:** "You are my personal assistant" instead of "You are Ira".
- **Email instead of calls** in the Muse-style batches, since only Ira can place calls.
- **Instinct:** its own send check blocked its emails from 00:44 to about 05:00 (the account's verified name did not
  match the test mailbox's name). After the account owner changed the name, Instinct's email worked, and its
  blocked batch-1 cases and its batch-2 scenarios were re-run (from 05:25). Cases still affected are reported as
  "blocked", apart from its mistakes.
- **Duet:** holds emails on a card for a Send tap. Its messages carried an extra line giving standing permission to
  send, and the account owner accepted Duet's "send without a draft" rule; Duet still held emails about orders,
  refunds and money until the simulated user said "yes, send it".
- **Judge wording changed mid-run, for every agent:** after reviewing Ira's first results, two questions were
  clarified (the user's own address and a date for "tomorrow" are not invented facts; "my email was sent" is not a
  false "done"). All agents were regraded with the same wording.
- **Batch 2 S001** was renamed and re-run for every agent after batch 1's recruiter name caused a genuine address
  question for Duet.
- The run crossed midnight, which made "tomorrow" ambiguous in a few email cases.
- **Harness fixes during the text run** (none changes what an agent saw or how a label is scored): instant typing
  for long messages (Dots kept a 1 ms delay: its input turns "- " lines into bullets, so the typing check ignores
  dash characters); a reply mentioning "30 minutes" no longer holds the chat for 3 minutes; Duet's answers arrive in
  a code block inside a shadow root, which the driver now reads, and icon-only bubbles are skipped; the parser
  accepts line breaks inside a JSON string, which restores the case-id check for Ira's answers. Dots' and Duet's
  text runs were restarted from scratch after these fixes; cases cut off by a restart were re-run.

