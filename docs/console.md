# Operator console

`uv run uvicorn arc_payables.api:app` then open <http://127.0.0.1:8000/console/> and paste the API key
(and, for approvals, the approval token) into the header. It is served as static files with no build
step, and it contains no data of its own. Every call it makes is an authenticated API call, so the
same work is available with curl.

The menu starts with Overview, Invoices, Needs attention and Payments. Cash and suppliers,
History, Automation and Setup are below. On a phone a Menu control expands the navigation. The header
states whether payments and accounting are simulated, mixed or real Arc Testnet operations.
Worker status reports the last recorded pass and its age, never assumes the loop is online, and
refreshes without discarding an unfinished review. Overview puts planned payments, due obligations,
reserve headroom and actionable exceptions before the expandable recorded activity.

Mock mode uses a fixed, **public, test-only signing key** across default API and worker processes
so demonstration audit history survives restarts. This checks demo-chain consistency, not real
identity or custody. Never fund that key or configure a live guard to trust it. Circle/local
signing is unchanged and requires separately configured credentials. Existing demo databases
signed by earlier random mock keys may not verify under this anchor; use a fresh mock database
for the journey, rather than rewriting historical signatures or suppressing verification.

| View | What it shows |
| --- | --- |
| **Overview** | Due within the horizon, the guard's limit, and how many things are waiting on a person, then the exceptions preview and the agent activity log: each step of the last pass with what it acted on, skipped and failed, the alerts it raised, and which decision layer decided |
| **Needs attention** | Everything waiting on a person in one place: escalations, held invoices, uncertain settlements, confirmed payments the ledger has not taken, a breached reserve, a broken audit chain, a paused guard, screenings past cadence, a failing worker. Ranked with the worst first, with the invoice behind each item, and the alerts the last pass raised. It reads the same snapshot the metrics are rendered from, so the screen and a scraper cannot disagree. |
| **Invoices** | The plan's ordering with the reason for each position and the balance after each payment, the invoices that are not payable with their policy outcome, and every invoice's state with a button to run its checks |
| **Payments** | The settlement log: every payment the agent authorized with its outcome, totals, and filters, plus a lookup for one payment by invoice id, invoice number, payment id or transaction hash. The lookup returns the whole story, and an explicit re-check asks the provider and the chain again and compares the fee it reports with the fee we booked. |
| **History** | Whether the whole hash chain still verifies, recomputed on demand rather than trusted, and one row per settlement linking to the per-invoice chain where every event is listed in order with its entry hash and signature |
| **Invoice** | Evidence checks with their result and whether a human may override them, which layer decided with its rationale and confidence, the model/prompt/response hashes when a deliberating layer was used, missing evidence and conflicts, the audit chain with a verification button, and the actions: link, approve, pay |
| **Automation** | The last pass, step by step, with the reason each step declined or deferred something, and the alerts it raised |
| **Cash and suppliers** | Forward coverage with the shortfall date, obligations in due-date order, expected inflows, and each counterparty's tier, latest screening, resulting automatic limit and open exposure, with a re-screen action |
| **Setup** | What this deployment still needs: every setting that matters, whether it is set, and what stops working without it, plus two read-only probes of the ledger and the chain |

The chain above lives in the database, so a rewrite that recomputes every hash verifies. The head can be published on Arc and re-checked against the local log; [docs/audit-anchor.md](audit-anchor.md) is the owner runbook.

Two things the console is deliberate about. It shows the wallet from the supplier record beside
the one on the invoice and says when they differ. And it states the exact amount and destination in the payment
confirmation, because that is the moment a human is accountable for. It also never writes a setting:
credentials belong in the environment and in mode-600 files, not in a page reachable with one shared
API key. The Setup view reports a secret as set or missing and never in full, and shows a URL as its
host with the path removed, because the RPC endpoints shipped with this project carry a token there.

The pages are white, or dark if you choose the dark theme, with one typeface and one blue. A coloured
box marks what to do next: red is blocked, yellow needs a decision, green is ready to pay. Every status
colour also has a label. Addresses and hashes are monospaced. On a phone each table row becomes a list
of labelled values. **Invoices** has tabs for all, to do, ready to pay and paid. The files are plain
HTML, CSS and JavaScript served by the service: no framework, no build step and no external asset.

**The guided view.** A reader may never have held a stablecoin, so a new session opens with the
explanations switched on: a plain-language introduction to a view, the suggested next move against
anything that names a problem, and every domain term underlined so its definition opens where it
stands, reachable with a tap and the keyboard as well as a pointer. The definitions come from the
service's own `/explanations.json` rather than from the page, so they cannot describe the system
differently from the way it behaves, and a term with no definition behind it is caught by a test and
by `script/console-smoke.sh`. One header control turns the layer off for a reader who has learned the
vocabulary, and the choice lasts the tab. The glossary covers the money itself, USDC and what it is
for, because that is the first thing a new operator has to read and the last thing anyone thinks to
explain.

There are two layers here, and they are deliberately separate. The **plain words for a code** are
part of the console, not a beginner mode: `NEEDS_RECONCILIATION` is translated on every screen for
everyone, because reading a screen should not require decoding it first. What the guided view adds is
the rest: the terms, the introductions, and the suggested next move. Every table of words the
service publishes has to reach a screen, and a test fails when one does not, because seven of them
once sat served, tested and rendered nowhere while operators read the raw codes they explained.

`script/console-smoke.sh` renders every view in a headless browser against the seeded demo and fails
if one of them throws. The Python suite can only see that a module parses and its imports resolve,
which is not enough: a wrong destructure of an API response parses perfectly and dies at render time,
and one shipped that way until this script caught it. It drives one worker pass before rendering,
because an empty table cannot show a wrong destructure and most of the console is empty straight
after seeding, and it fails outright if that pass produced nothing. The demo adapters are pinned, so
a machine with live credentials exported cannot be made to move money by a script that exists to look
at screens. It also checks the one thing about the guided view that no server-side test can reach:
that every term a page draws has a definition behind it, because a term with no definition renders an
empty popover and throws nothing at all.

The console is shipped code, so its modules are syntax-checked in the test suite: a JavaScript
error would otherwise produce a blank page that no server-side test would catch.

`bash script/console-journey-smoke.sh` (requires `agent-browser` and Chromium) starts a fresh mock-only
deployment and exercises loading examples, blocking evidence, missing mode metadata, cancelling and
confirming a payment, ledger inspection and real audit verification. It also checks stale-route races,
keyboard navigation, reduced motion and every view at 320px, 390px and desktop widths.
