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
