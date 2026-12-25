# Changelog

What changed in each release of Arc Payables, written for the people who run it. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). Every pull request adds its lines under **Unreleased**;
a release renames that section to the new version.

## [Unreleased]

### Upgrading

- `arc-payables-seed` refuses to run unless the network is testnet and the payment and accounting providers
  are `mock`. It also refuses a database whose history another key signed.
- `GET /audit/verify` now fails on entries without a signature. The service has always signed its entries,
  but `arc-payables-seed` did not sign the two demo invoices it adds. A database that was filled with that command
  before this version reports `signature_is_missing` and raises the `audit_chain_broken` alert, and its
  backups fail if the command ran after other entries were written. Start those deployments with a new
  database.
- With `PAYMENT_PROVIDER=circle` or `local` and incomplete payment settings, earlier versions signed the
  history with the public key of the demo. Those entries fail `GET /audit/verify` with
  `signature_is_not_from_the_configured_signer` once your own key is configured, so start such a deployment
  with a new database and set `PERMIT_SIGNING_PRIVATE_KEY`, or the PKCS#11 settings, before the first invoice.
- The service no longer starts with these providers when its history is signed, or
  `PERMIT_SIGNING_RETIRED_ADDRESSES` is set, and no signing key is configured. It also no longer starts with a
  signing key it cannot use, even if other payment settings are still missing. The error names the setting.
- `POST /invoices/{id}/evaluate` and `/link` answer 409 `rejected_by_reviewer` for an invoice a reviewer
  rejected. Taking a rejection back now needs a reviewer: `POST /invoices/{id}/reopen` with a `note`, and
  the approval token or the approver role. It evaluates the invoice and accepts no exception.
- **A reviewer can no longer approve a payment to an unverified supplier wallet.** An invoice whose
  supplier wallet is not verified in the accounting system is now held until it is verified there.
  Before, a reviewer could acknowledge `wallet_unverified` and the worker could then pay the
  unverified wallet unattended. An approval that acknowledged it no longer counts: verify those
  suppliers' wallets in ERPNext, then evaluate their held invoices again. An approval that
  lists `wallet_unverified` in `acknowledged_checks` is refused with 422 `invalid_review_scope`, or
  409 `not_escalated` when the unverified wallet is the only reason the invoice is held.
- Allowing payments again after a stop now needs an approver instead of an operator, and two different ones when
  `SECOND_APPROVER_FROM_USDC` is set. With shared keys it needs the approval token if one is configured.
- `POST /guard/pause` and `/guard/unpause` stop and allow payments in the app and no longer touch the contract, so
  `PAYMENT_GUARD_PAUSER_KEY` is gone. Remove it from `.env`, or the service does not start. Keep that key off the
  server and pause the contract with it directly, see `docs/operations.md`. The first start after the update
  copies the history table once, so leave room for a second copy of it on the disk.
- Without a reviewer, at most `MAX_INVOICE_USDC` now goes to one supplier in 7 days, and at most five times that
  to everyone in 24 hours. If your suppliers send several smaller bills a week, set `MAX_SUPPLIER_WEEK_USDC` and
  `MAX_DAY_USDC` to what is normal for you, or those bills wait for a reviewer.
- **Payments need a new contract.** `PaymentVault` replaces `PaymentGuard` and holds the money for suppliers itself.
  With real payments, the service refuses the old contract, and a paying wallet that is also the treasurer or the
  signing key. Deploy the new one, point `CIRCLE_GUARD_ADDRESS` or
  `LOCAL_PAYMENT_GUARD_ADDRESS` at it, send it the money and leave the paying wallet a little USDC for gas. The steps
  are in `docs/operations.md`. Finish open payments first. The deploy settings are now called `PAYMENT_VAULT_*`,
  with a treasurer and the paying wallet as new ones. They are no longer in `.env.example`: set them in the shell
  you deploy from, and remove the `PAYMENT_GUARD_*` ones and `DEPLOYER_PRIVATE_KEY` from `.env`.
- The balance and the reserve now count the money in the contract instead of the wallet.
- The Compose setup has a third service, `backup`, and a second volume, `arc-payables-backups`. If you changed the file,
  add both. Backups made before stay in `data/backups` in the old volume, and the Automation page lists the new ones.
- With real payments, the worker now raises `backup_overdue` when the newest backup in `BACKUP_DIRECTORY` is older than
  an hour. Outside of Compose, run the backup job (`docs/operations.md`), or set `BACKUP_ALERT_AFTER_MINUTES=0`.
- The database file becomes readable for its owner only. If the API, the worker or your own scripts run as different
  users, run them as the same one.

### Added

- The new payment contract pays only against a signed permit, inside limits that nobody can raise. A stolen paying
  wallet can no longer move the money for suppliers. Its pauser key can only stop payments; its treasurer key starts
  them again and can take the money out.
- A warning, `wallet_gas_low`, when the paying wallet has less than 0.1 USDC left for gas, and the metric
  `arc_payables_wallet_gas_usdc`. With Circle it is only a note, because Circle can pay the gas. For the same reason
  an empty Circle wallet no longer blocks a payment.
- Automatic backups: a job every 15 minutes, an alert and a warning when they stop, and `copy-backup.sh` for encrypted
  copies in another place.
- **Stop all payments** under Setup now works with every payment provider, Circle included, and also stops the
  worker. A payment that is being sent is held back right before the money moves. It survives a restart, is
  written to the signed history and sends an alert. New metric: `arc_payables_payments_stopped`.
- A second approver. With `SECOND_APPROVER_FROM_USDC`, an invoice from that amount on that needs a reviewer
  can be paid only after two different people accept it. It is off by default. To try it, run
  `bash script/manual-readiness-demo.sh --second-approver`. See [docs/identity.md](docs/identity.md).
- Upload a CSV list of your own invoices under "Add an invoice", to try the product without an
  accounting system. The console shows every row and every problem before anything is imported, and
  each invoice then takes the normal checks, review and simulated payment. It works only where
  accounting, payments and screening are simulated, and not on the hosted demo. The API is
  `POST /invoices/csv`. See [docs/try-it.md](docs/try-it.md).
- `GET /invoices` pages when you pass `limit` (1 to 500), and `cursor` for the next page, newest
  first by creation, so an invoice that changes while you page keeps its place. The
  `X-Total-Count`, `X-Next-Cursor` and `Link: rel="next"` headers describe the page. Without
  `limit` the endpoint returns every invoice, newest change first, as before. `GET /plan` also
  lists the ids of invoices nobody has evaluated yet, under `unevaluated`. The Invoices page now
  loads 50 invoices at a time with a Show more button.

### Changed

- **Cash and suppliers** has one list of what customers owe you instead of two, always read from the accounting system.
  It is hidden while nobody owes you anything. **Load from accounting** is gone, and **Mark as received** only shows
  with simulated accounting: with ERPNext the list follows the booked payment, so the button changed nothing.
- Supplier screening is closed while every supplier is clear, and says when a supplier needs a new check.
- `GET /forecast` has `later_inflows`, what customers owe after the forecast's period, and `inflows_read`, which is
  false when their invoices could not be read. Before, that looked the same as having none. `GET /suppliers` has
  `screening_current`, and `GET /payments/{reference}` has `replaced`.
- Overview no longer repeats the last automatic run. The menu shows it, **Automation** has the steps, and Overview only
  mentions it when the automation went quiet. The notice on the hosted demo is one line.
- The table on **Payments** shows one status per payment. **Details** opens a payment on its own page, with the wallet,
  the transaction and the booking. A failed attempt opens its own details and says when there was a later one.
- In the demo, **Setup** keeps every complete group closed. Elsewhere a group with an example value still starts open.
  Its accounting group is called simulated, like everywhere else.
- The ERPNext sandbox uses ERPNext 15.129.2. On an existing sandbox, `script/erpnext-sandbox-setup.sh` backs up the site
  and updates its database. `deploy/erpnext/README.md` has the steps.
- Overview no longer says that invoices passed all checks when nobody has run them yet. The amount is now called
  **Can be paid**, and the line below says why if nothing can be paid.
- The demo guide stays open until all four steps are done. Before, it closed after the first payment and hid the second
  invoice.
- Automation and the past pay plans say in words why a plan was made again, instead of showing codes such as
  `replan_before_next_payment`.
- Setup marks only the groups that still need something.
- The browser tab has an icon.
- **Check before you upgrade:** mainnet and `ENVIRONMENT=production` no longer start with the simulated sanctions
  check (`SCREENING_PROVIDER=fixture`, the default). Set `opensanctions`, or `unavailable` to have a person review
  every invoice. Production also refuses simulated payments and accounting.
- When OpenSanctions answers without a result for the supplier or the wallet, the invoice needs a review. It used
  to count as clear.
- On mainnet, `SCREENING_MEDIUM_TIER_HANDLING=limit` no longer pays a supplier automatically when the sanctions
  check could not run. A person has to review the invoice.
- `GET /plan` and `GET /forecast` read the invoice history once instead of once per invoice, so the
  overview and the Invoices page open faster on a long ledger. The checks and their results are the
  same, and evaluating or paying an invoice still reads the history at that moment.
- The invoice page puts your next action at the top, above the case and the evidence, and the
  approval form directly under the case it answers. An empty Invoices page explains how invoices
  arrive instead of showing three empty tables.
- The console has a new look: white pages, one typeface, fewer boxes, and the everyday pages first in the menu.
  **Invoices** has tabs for all, to do, ready to pay and paid. A blocked invoice starts with what to fix and the
  button for it. The message to the record owner, all checks and the history open on a click.
- The console, the check results, the alerts and the error messages are rewritten in plain words. The pages are
  now called Overview, Invoices, Needs attention, Payments, Cash and suppliers, History, Automation and Setup,
  and **Evaluate** is now **Run checks**. Addresses, API fields and codes are unchanged. Scripts that compare
  the `message`, `detail`, `reason` or `summary` texts need an update: compare the codes instead.
- The console is named Arc Payables, like the package, the image and the docs. It was called
  Tameion, after the hackathon it started in. The settlements export is now
  `arc-payables-settlements.csv`.
- On the Invoices page, a checked invoice links to its next step, such as **Pay**, and no longer
  offers to run the checks again. The pay order and the invoices on hold are in one closed section below the list.
- The overview shows the payment contract's limits. The settlement log and its filters are one panel.
- The console follows the system's dark mode until you choose a theme. Its texts are shorter and plainer.
- The console leads each screen with what needs doing. A held invoice lists each failure once, with
  its next step, and the full evidence starts closed. The Invoices page opens on the list, with
  adding an invoice and the planning detail closed below.
  Setup opens only the groups that still need something.

### Fixed

- Running `script/erpnext-sandbox-setup.sh` again on a finished sandbox no longer clears the account settings in
  `.secret/erpnext-sandbox.env`. That happened once the demo bill was paid.
- The ERPNext sandbox setup works with ERPNext 15.129.2 again. That version refuses a supplier in "All Supplier Groups",
  so the demo supplier is now in "Services". A demo supplier from an earlier setup is moved there by
  `script/erpnext-demo-reset.sh`.
- After a real payment, the console no longer adds "With simulated payments, no money moved." to a paid invoice. The
  note now shows only for simulated payments.
- A payment stays marked as simulated or real when `PAYMENT_PROVIDER` changes later. Before, all old payments in the
  database took the mark of the new setting, also in the exported payment proof.
- With `PAYMENT_PROVIDER=circle`, the app now sees when the payment contract is paused and shows the contract's limits.
  Before, it only did so with a local key.
- A bill the contract would refuse, because it is paused or the amount is above its limits, is no longer authorized and
  marked as failed. **Pay** says why. The pay order lists a bill above the limits under **Not payable now**, and
  the automation pays the ones behind it. While the contract is paused, it waits.
- Errors in the console are shown as a sentence, without a code like `payment_not_eligible:` in front.
- With `PAYMENT_PROVIDER=local`, a network fee the node leaves out of its answer is now unknown instead of 0. The app
  asks again later, and ERPNext books the payment once the fee is known.
- A paid bill that isn't booked because its network fee stays unknown is now listed under **Needs attention** and
  raises the `payments_not_in_ledger` alert. Before, nobody was told.
- After a failed payment, an invoice could be linked to another bill while that payment could still go through. The first
  bill could then be imported and paid again. The link now waits until the failed payment is certain to be dead.
- **A bill could be paid twice with a local key.** It took two network faults in a row and a person who paid the
  "failed" bill again. The app now asks the contract before it calls any payment failed, and finds the transaction that paid.
- A paid bill was marked as failed when Circle or the node didn't answer one question after the sending. It now stays
  open until the result is known.
- When Circle's answer to a payment got lost, the payment stayed unclear for good and held up all others. The app now
  asks Circle for it by its own number.
- A stop pressed while a payment was being prepared didn't always hold it.
- A second click on **Pay** could mark a finished payment as unclear or failed. The second click now sends nothing, and a
  confirmed payment can't be taken back.
- With a server clock that ran more than two minutes ahead, a permit could be closed while the contract still accepted it,
  and a new payment could then pay the bill twice. The app now goes by the time of the blockchain too.
- **Compare now** and the other reads gave up when the public Arc node limited requests with "rate limit exceeded" inside
  a normal answer. They now wait and ask again, as they already did after an HTTP 429.
- A paid invoice still said "The invoice is not approved or paid yet." in the box about solved problems.
- An invoice number such as `=1+1` ran as a formula when someone opened the CSV export in a spreadsheet. Such a text
  now gets an apostrophe in front. Numbers and dates stay as they are.
- The CSV export of the payments stopped after 200 rows and didn't say so. It now has every payment.
- The cash forecast counted customer invoices from ERPNext with their full amount, also when a part was already paid or
  credited. It now counts only what the customer still owes.
- A bill corrected in ERPNext with **Cancel** and **Amend** could not be paid, because the cancelled original counted as
  a duplicate. Cancelled bills no longer count. If the original was already imported, its invoice now moves on to the
  corrected bill and runs all checks again, also after several corrections in a row. It stays as it is if a reviewer
  rejected it or it is already paid.
- **Compare now** and `arc-payables-reconcile` said that everything matches when a payment had gone through but the app
  still counted it as open. They also said nothing when the app named another transaction than the one that paid. Both
  are reported now.
- A payment could be booked on the wrong bill and with the wrong amount. That happened when a payment counted as
  failed, someone linked the invoice to another bill, and the payment turned out to be paid after all. The app now
  books nothing in that case. **Needs attention** lists the payment, and the invoice says what to book by hand. Enter
  the number of your entry there (or send it to `POST /invoices/{id}/payment/booked-by-hand`), and the app books the
  network fee and closes the case. It doesn't look the entry up. For payments authorized before this update, only the
  amount is compared.
- An approval could count for a result the reviewer never saw. If the checks ran again while the page was open, for
  example after the supplier's wallet changed, the approval went to the new wallet. The page now sends which result it
  showed. If there is a newer one, nothing is approved, and the page shows the new result and says so. Scripts can send
  `review_hash` or `evidence_hash` from the decision to `POST /invoices/{id}/approval` and get 409 `result_changed`.
  Both are optional, and without them an approval works as before.
- The payment dialog had the same problem: it could show one wallet or amount and pay another. It now pays only what it
  shows. Scripts can send `review_hash` or `evidence_hash` to `POST /invoices/{id}/payment`, and without them nothing
  changes for them.
  That request used to ignore its body. Now it refuses fields it doesn't know with 422.
- When an alert could not be delivered, the Automation page and `/worker/status` showed the full `ALERT_WEBHOOK_URL`, with
  the password many services put in it, to everyone who may read. They now show only the kind of error, such as
  `HTTPStatusError: HTTP 404`. If your alerts ever failed, get a new webhook address: older runs and backups still have
  the old one in them.
- `POST /invoices/{id}/evaluate` also ran on a paid invoice and replaced the result it was paid on. If the accounting
  system was down at that moment, a booked payment was shown as unclear and stayed that way. It now answers 409
  `invoice_already_settled`, and so does an approval or a rejection. A payment that goes through while the checks run
  keeps its result too. While a payment has failed or is unclear, the checks can still run.
- Linking an invoice to another bill while it was being paid replaced its amount and bill afterwards, so the Payments
  page showed an amount that was never paid. The link is now refused with 409 `invoice_already_settled`.
- **Paid** on the Payments page, `totals.value_usdc` in `GET /payments`, also added up failed and unclear payments. It now
  counts only money that went out.
- With more than 25 payments the History page could say "Nothing open" although one was unclear, and with more than 200
  the Payments page left out the open ones first. Open payments are now on top in both, then the failed ones, and both
  pages say when they don't show everything. `GET /payments` has the same order and a new count, `totals.in_flight`.
- With two approvers needed to allow payments again, the agreement of someone who is no longer an approver still counted,
  so one person was enough. It no longer counts, and Setup no longer shows it.
- With single sign-on nobody could use `POST /invoices/upload`, not even an operator. Operators can now.
- With single sign-on the history didn't say who added an invoice through `POST /invoices`, `/invoices/upload` or
  `/invoices/import`. It does now.
- A payment that the provider confirmed without a transaction hash was shown as failed, which invites paying it again.
  It is now shown as unclear, and the text says not to send it again.
- The Overview ended in "Internal Server Error" when the balance could not be read. It opens now, and **Needs attention**
  names the reason if the payment contract is the wrong one.
- After a change to another payment contract, a payment still open on the old one was looked up on the new one and
  reported as not sent. It is now looked up on the contract it was signed for. **Compare now** also checks older
  payments against that contract, and no longer calls an unclear one unpaid because the new contract doesn't know it.
- `arc-payables-verify-arc` and `arc-payables-live-run` passed although the paying wallet of a local key had
  no USDC for gas.
- The service did not start with an unchanged copy of `.env.example`, because two empty lines in it could not be read.
- The database file could be read by every user of the machine.
- **Compare now** and `arc-payables-reconcile` looked at the newest 28 hours only, so an older payment without a
  record was never found. They now cover everything since the contract was created. The worker reads on with every
  pass, the Payments page says up to which date everything was compared, and a payment this app doesn't know
  raises an alert.
- Several matching bills from one supplier could be paid automatically although together they were far above the
  automatic limit. The new limits per supplier and per day stop that, and `SECOND_APPROVER_FROM_USDC` counts
  what the supplier got in the last 7 days too.
- **Needs attention** lists suppliers that need a new sanctions check. It did so only while payments were
  stopped.
- Many started sign-ins no longer stop other people from signing in. A started sign-in now lives in the browser
  instead of a list with 1,000 places.
- The server refuses a request above 4 MB while it is still arriving. Before, it read the whole request into
  memory, even without a key.
- **Compare now** failed against the public Arc node, which refuses quick requests in a row. The app now waits and
  asks again, for at most 30 seconds in total. If the blockchain still can't be read, the page says that nothing was compared
  instead of showing 0 payments.
- The forecast counted open customer invoices of every company in ERPNext. It now counts only those of
  `FRAPPE_COMPANY`. **Load from accounting** also removes invoices from the list that ERPNext no longer reports as
  open.
- The app read only the first 200 open bills and customer invoices from ERPNext and did not say that there were
  more. It now reads all of them, 200 at a time. The worker takes in the bills that are due first, and with
  `WORKER_AUTOPAY` on it keeps half of its actions for payments.
- An invoice could get stuck between two lists of problems. When a new problem appeared after an approval, such as
  a balance below the reserve, accepting it cancelled what the reviewer had accepted before. Both now count as
  long as the evidence behind them is unchanged.
- The audit check crashed on some overwritten signatures instead of naming the entry. `GET /audit/verify`, the
  metrics and the backup check now report it as not signed by the configured key. Checking a payment dossier
  or a permit with such a signature fails the check instead of crashing too.
- The console got slower with every audit entry. Each page, and a refresh every 30 seconds, checked all
  signatures of the history again: 1.4 seconds for 400 entries on a fast computer. The service now keeps the
  result per signature and still recomputes every hash. Pages also no longer request the same data twice at
  the same moment.
- `arc-payables-reconcile` set up the payment provider and the signing key although it only reads. It now needs
  the database and the RPC endpoint only, so it also runs after a key was lost or withdrawn. A database of
  another Arc network exits with 2 instead of 1, the code for a disagreement between the books and the chain.
- A deployment set up for real payments but with a payment setting missing signed its history with the public
  key of the demo, even when its own signing key was set. Anyone can sign with that key, so
  `GET /audit/verify` confirmed entries that anyone with access to the database could have written. The
  history is now signed with the configured key. Without one it stays unsigned, and the check reports
  `signed: 0` and `signature_anchor: not_configured`.
- The README and the docs said a compromised server could not spend past the guard's caps. The caps only
  bind payments made through the guard. Someone who steals access to the paying wallet can transfer its
  USDC directly, so keep it at what upcoming payments need plus `MIN_RESERVE_USDC`. See
  [docs/how-it-works.md](docs/how-it-works.md#what-the-caps-do-not-cover).
- `arc-payables-anchor verify` confirmed a history without saying that nobody had checked its signatures. It now
  needs `AUDIT_ANCHOR_SIGNER` or `PERMIT_SIGNING_ADDRESS` and exits with 2 without them. `--without-signatures`
  compares the hashes only. It also accepts addresses in `PERMIT_SIGNING_RETIRED_ADDRESSES` after a rotation.
- Audit verification accepted entries without a signature. Someone who could write to the database file, but
  had no signing key, could edit an entry, recompute the hashes and remove the signatures, and
  `GET /audit/verify` still answered `ok: true`. Clearing the hashes as well worked too. It now reports
  `signature_is_missing` or `entry_is_not_in_the_chain`. The backup check has no key, so it only notices when
  signing or hashing stops part way through the history.
- The backup check did not compare an audit entry with its hash, so a copy with an edited entry passed. It
  now reports `entry_contents_do_not_match_its_hash`.
- A supplier wallet that is the deployment's own paying wallet, payment guard or token address is refused
  before the payment is authorized, with 409 `payee_is_own_address`. The payment used to be authorized
  first and then stayed in reconciliation.
- The duplicate check skipped invoices dated in the future, so one bill recorded under two spellings of its
  number, such as `INV-1` and `INV-001`, could be paid twice. Both are now held.
- Outside UTC, a payment could be dated a day off. West of UTC, evening payments were left out of the
  unusual-amount check until midnight. East of UTC, morning payments were booked to the day before,
  which at the start of a month is the wrong period. The check now uses the server's local day (`TZ`),
  like due dates, and so do ERPNext entries. If ERPNext runs in another time zone than this server, set
  the new `FRAPPE_TIME_ZONE` to the one in its System Settings, and entries use that calendar's day.
- With `RISK_SUPPLIER_RECORD_REVIEW_DAYS` set, a supplier edited minutes ago was not held for review when
  the accounting system's time zone was already on the next day. The window also reaches one day further
  back, for an accounting system that is behind.
- A supplier paid at two wallets on one day could be switched back to the first one without a review. The
  wallet is now compared with the payment authorized last. For payments made before this version the
  order is not known, so a supplier paid at more than one wallet needs one review after the upgrade.
  A payment to such a supplier that was authorized but not sent when you upgrade is held until its permit
  expires, about seven minutes with the default settings, and its invoice then waits for that review.
- The queue, the Exceptions screen and `next_actions` told a reviewer to acknowledge and approve an
  invoice that also had a check no approval can clear. They now point at what blocks it, and
  `next_actions` answers `resolve_blocking_evidence` with only the blocking checks.
- An invoice held because screening flagged its supplier now says not to pay and to investigate the
  match. The case card, the alert and the draft note used to ask for a record to be corrected.
- After `SCREENING_POSITIVE_MATCH_POLICY` was changed from `review` to `block`, an invoice evaluated
  before the change still offered to approve its sanctions match, and the approval was recorded
  before the fresh check refused the payment. A match approved before the change still offered the
  payment. The setting now applies at once to every unpaid invoice, such an approval is refused with
  422 `invalid_review_scope`, and the worker's next pass evaluates those invoices again, which
  reopens their cases and sends the alert.
- A payment that was refused because the evidence had changed left the invoice without an exception
  case, so no alert was sent. It now opens one, as an evaluation does.
- A rejected invoice stays rejected until a reviewer reopens or approves it. The invoice page says so,
  and the payment plan and the forecast list it as rejected, not as payable. The worker used to evaluate
  it as soon as its evidence changed, which could make it payable again and, with automatic payments on,
  pay it.
- An authorized payment with no transaction on record was sent again without a new check, even if
  its supplier had been flagged or put on hold, or the invoice paid by hand, in the meantime. It now
  has to pass the policy again, apart from timing and the cash reserve. If it does not, it is withheld,
  and `withheld_reason` says why: `WITHHELD_SCREENING`, `WITHHELD_WALLET_CHANGED`,
  `WITHHELD_CHECKS_FAILED`, `WITHHELD_REJECTED` or `WITHHELD_CHECK_UNAVAILABLE`. When its authorization expires the payment
  closes as failed and the invoice is evaluated again, which opens a case for whatever still fails.
- `POST /invoices/{id}/approval` recorded an approval that could not release the invoice, because a
  check no approval can clear was also failing. It now answers 409 `blocked_by_evidence` and names
  the check. Rejecting such an invoice still works.
- An invoice whose supplier record is missing offered an approval form that the server always
  refused. It now asks for the record.
- The forecast called the total of unpayable invoices a shortfall, as if that much cash were
  missing. The console now says what those invoices are worth. The API field is unchanged.
- One held, escalated, failed or unreconciled invoice with cents in its amount made `GET /attention`
  answer 500, and the console's Overview and Exceptions screens showed only an error.
- With no approval credential set, the invoice page offered an approval form that could never
  succeed. It now says human approval is off and points at `APPROVAL_TOKEN`, and Setup shows that
  setting as off rather than not needed. `/setup` reports how approval works under
  `deployment.approval` (`oidc`, `token` or `off`).
- A failed check on the invoice page was explained with the words for a passing one: a failed
  reserve check read "Paying leaves the configured treasury reserve untouched". Each check now says
  what it checks, and a failed one also says what to do next.
- The invoice page no longer says a held invoice will be paid. The destination panel says where the
  money would go if the invoice is paid.
- The overview's attention count now matches the list under it, including notes.
- The console footer no longer says Arc Testnet is the only network for real payments.
- Find a payment works with an invoice number that contains a slash. When several suppliers use the same number,
  it lists their invoices. Before, it showed the first one. `GET /payments/{reference}` answers 409
  `payment_reference_ambiguous` with the matches, and `arc-payables-dossier export` names the invoice ids to use.
- The hosted demo no longer marks its automation yellow. It runs once there, on purpose.
- `script/erpnext-sandbox-setup.sh` treats `localhost` and `127.0.0.1` as the same sandbox, and makes new access keys
  when the ones in its settings file are not the ones in ERPNext, for example after the sandbox was deleted.
- An invoice in another currency no longer counts as if its amount were USDC. With an exchange rate it counts with the
  converted amount. Without one it is listed in its own currency, and the forecast and the supplier list say that it is
  not counted. `GET /forecast`, `/plan` and `/attention` have `amount` and `currency` for every invoice, and `amount_usdc`
  is null without a rate. The Payments page and its CSV show what was paid, also when the invoice names another amount.
- ERPNext entries are dated by the block the payment is in. Before, a payment the app noticed days later was booked on
  that later day.
- The network fee of a payment that failed on the blockchain is booked too. Failed Circle payments from before this
  version are caught up on by the worker, dated by their own transaction. If that day is in a closed period, ERPNext
  refuses the entry, and the worker's report says so.
- With an exchange rate other than 1, ERPNext refused the entry for the network fee because its two lines did not
  balance. The fee is now converted.
- A simulated payment keeps its `SIMULATED` reference in ERPNext when real payments were switched on before it was
  booked, and a real one keeps its real reference.

## [0.2.0] - 2026-12-21

### Upgrading

Read these before you deploy this version over an existing one.

- **API keys are read from the `X-API-Key` header only.** A key passed as `?api_key=` in a URL is
  refused, because uvicorn wrote it into the access log. Update any script or bookmark that used it.
- **`/events/stream` is gone.** It held one server thread per open console tab. The console already
  refreshes every 30 seconds.
- **Two migrations run on start-up:** `012_payment_attempts.sql` (earlier attempts of a retried
  payment) and `013_deployment_settings.sql` (which Arc network a database belongs to). Back up the
  database first, as for any migration.
- **A database is bound to one Arc network.** The first start records the network. An existing
  database that already holds records counts as testnet, so a mainnet deployment needs its own
  `DATABASE_PATH`.
- **ERPNext Purchase Invoices must name the configured company.** One whose `company` is different
  or missing reports the status `OTHER COMPANY` and is not paid.
- **`POST /invoices/{id}/payment/reconcile` no longer starts a payment.** It returns 409
  `no_payment_to_reconcile` for an invoice without one. Use `POST /invoices/{id}/payment` to pay.
- **The settlement CSV has a new last column, `attempt`** (`live` or `replaced`). Sum only `live`
  rows to count each invoice once.
- **New settings,** all documented in `.env.example`: `ARC_NETWORK`,
  `ARC_MAINNET_ACKNOWLEDGE_UNAUDITED_GUARD`, `WORKER_MAINNET_AUTOPAY`,
  `PAYMENT_RESUME_AFTER_SECONDS` and `PERMIT_EXPIRY_MARGIN_SECONDS`. `CIRCLE_RPC_URL` and
  `LOCAL_PAYMENT_RPC_URL` may now be left empty to use the network's public endpoint.

### Added

- **A published container image**, `ghcr.io/minh-tg/arc-payables`, for amd64 and arm64, tagged
  with each release's version. `docker run -p 127.0.0.1:8000:8000 ghcr.io/minh-tg/arc-payables:0.2.0`
  starts the mock deployment with no settings. Releases also attach the wheel and source archive.
- **Arc mainnet** (chain ID 5042), opt-in with `ARC_NETWORK=mainnet`. It refuses to start without
  `ARC_MAINNET_ACKNOWLEDGE_UNAUDITED_GUARD=true`, individual sign-in (`AUTH_MODE=oidc`), a real
  payment provider and a real accounting provider. See [docs/mainnet.md](docs/mainnet.md). No
  payment has been made on Arc mainnet itself yet.
- The guard and the audit anchor deploy on Arc mainnet as well as testnet, and still refuse every
  other chain. The deploy script can take the policy signer's address (`PERMIT_SIGNING_ADDRESS`),
  so a key on a hardware token never has to be exported.
- A failed payment can be retried once its permit has expired. The failed attempt stays in the
  settlement log, the metrics and the audit chain. The console offers Evaluate, Approve and Pay
  again after a failure. The worker never retries on its own.
- Every payment records who or what authorized it (`authorized_by`): the signed-in person, the
  credential mode, the worker, or the operator named on the command line.
- A new `supplier_wallet_changed` check holds a payment for a person when the supplier's wallet
  differs from where they were last paid.
- On mainnet, worker autopay also needs `WORKER_MAINNET_AUTOPAY=true`, and
  `arc-payables-live-run --confirm` needs `--operator <name>`.
- `/setup` reports `network` and `network_label`, and explorer links follow each payment's own chain.
- **Accounting connector plug-ins.** A package can add an accounting system by registering a
  connector in the `arc_payables.accounting_connectors` entry-point group, and
  `ACCOUNTING_PROVIDER` selects any installed connector by name. The package ships a conformance
  kit, `arc_payables.testing.connector_contract`, that every connector must pass. On Arc mainnet a
  connector must also declare `supports_mainnet = True` and implement `configured` and `probe()`;
  ERPNext does. See [docs/connectors.md](docs/connectors.md).

### Changed

- ERPNext references take their network prefix from the chain each payment was signed for.
- The simulated ledger marks a payable as paid once its payment is recorded, as ERPNext does.
- Settings in `.env` that start with an installed plug-in connector's name (for example `XERO_` for
  a connector named `xero`) are left to that connector instead of being refused.
- The README is written for people running the service. Its detailed sections moved to pages under
  `docs/` (how it works, decision layers, console, worker, testnet, ERPNext, limitations), and the
  hackathon judging material moved to `docs/hackathon.md`.

### Fixed

- `/openapi.json` reports the installed version instead of always saying 0.1.0.
- A payment that a crash left mid-submission is resumed by the worker instead of stalling the queue.
- A permit that expired before it was sent no longer blocks every later payment.
- An approval is no longer voided when only the treasury balance changed, for example after another
  invoice was paid.
- On-chain reconciliation compares replaced attempts too, so a "failed" attempt that actually
  settled is reported as `settled_but_recorded_failed` against its invoice.
- A failed invoice stays in the attention list, the payment plan and the forecast, counts as live in
  the duplicate-number check, gets an exception case when it escalates, and can be relinked to its
  ERPNext record.

### Security

- A refused configuration no longer prints settings values. Pydantic's error echoed the input, so a
  refused start could print part of the policy signing key.
- ERPNext discovery and payment are limited to the configured company.

## [0.1.0] - 2026-10-18

The version submitted to the Arc Canteen hackathon: Arc Testnet only, with Circle
Developer-Controlled Wallets, a local-key executor, the ERPNext connector, the PaymentGuard
contract and the operator console. [HISTORY.md](HISTORY.md) records how it was built. No version
tag exists for it.
