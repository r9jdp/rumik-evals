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
