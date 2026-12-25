# Contributing

## Ground rules

* **One logical change per commit, and per pull request.** If the message needs the word "and",
  it is probably two changes.
* **Tests come with the change, in the same commit.** The suites are hermetic: no credentials, no
  funded wallet, no live third party. There is no reason to defer them.
* **Never commit a secret.** No private keys, entity secrets, API keys or tokens, and no `.env`.
  Credentials live in the environment; `.gitignore` already excludes the usual paths.
* **Do not weaken a fail-closed default to make a path convenient.** If a check has to be relaxed,
  make the relaxation explicit and configurable, keep the strict behaviour the default, and say why
  in the message.
* **A test that cannot fail is worse than no test.** If an assertion cannot distinguish correct
  from incorrect behaviour, delete it or make it discriminating.

## Working

```bash
uv sync                     # dependencies, pinned by uv.lock
uv run pytest -q            # Python suite
uv run pytest -q --cov      # with coverage; CI fails below fail_under in pyproject.toml
uv run ruff check .         # lint; CI fails on any finding
uv run ruff format .        # format; CI checks it with ruff format --check
uv run mypy                 # type check src/arc_payables; CI fails on any error
forge test                  # Solidity suite
forge build && forge lint   # contracts must build and lint clean
uv run arc-payables-verify-arc   # read-only Arc Testnet facts; needs no credentials
```

Trunk-based: branch from `main` with a short, descriptive name (`feat/operator-console`,
`fix/budget-rollover`), keep it short-lived, and open a pull request. CI must be green before
merge.

## Documentation

The pages under `docs/` are also built into a site with MkDocs. Preview it while you edit:

```bash
uv run --only-group docs mkdocs serve   # http://127.0.0.1:8000/
```

Add a new page to `nav` in `mkdocs.yml`. CI builds the site with `--strict`, so a link to a missing
page, heading or repository file fails the pull request, and so does a root-relative link (`/x`),
which would leave the site on Pages. Link with a relative path instead. A link from `docs/` to
another file in the repository, such as `../deploy/arc-payables/README.md`, becomes a link to that
file on GitHub in the site.

Each push to `main` that changes the docs deploys the site to GitHub Pages, once Pages is enabled in
the repository settings with **GitHub Actions** as its source. After enabling it, run the **Docs**
workflow by hand once to publish the current pages.

## Changelog

Every pull request that changes what an operator sees or must do adds its lines to
[CHANGELOG.md](CHANGELOG.md) under **Unreleased**, in the same pull request. Put anything an
operator must act on when upgrading (a breaking API change, a migration, a new required setting,
a changed default) under **Upgrading**, and write it for someone running the service, not for a
reviewer of the diff. Tests, refactors and internal tooling need no entry. A release renames
**Unreleased** to the version number and date.

## Releasing

A maintainer cuts a release from `main`:

1. Open a pull request that sets `version` in `pyproject.toml` to the new X.Y.Z, runs `uv lock`, and
   renames **Unreleased** in `CHANGELOG.md` to `[X.Y.Z] - YYYY-MM-DD` with a new empty
   **Unreleased** above it. Merge it.
2. Tag the merge commit and push the tag: `git tag vX.Y.Z && git push origin vX.Y.Z`. Push one
   release tag at a time.

A patch for an older line, once `main` has moved to a newer version, is cut the same way on a
`release/X.Y` branch made from that line's last tag.

The tag starts `.github/workflows/release.yml`, which runs one tag at a time. It publishes nothing
unless the tag equals `v` plus the pyproject version, the changelog section is dated, the version is
plain X.Y.Z, and the tagged commit is on `main` or a `release/*` branch. It then checks the Python
archives, starts the image on amd64 and arm64, pushes `ghcr.io/minh-tg/arc-payables:X.Y.Z` and
`:X.Y`, and creates the GitHub release with the changelog section as its notes and the wheel and
source archive attached. When the version is higher than every published release, the image also
gets `:latest` and the GitHub release is marked Latest. A patch on an older line gets neither.

A failed run publishes what finished before the failure. Fix the cause, delete the release and the
tag if they were created, and push the tag again. A refused tag publishes nothing and does not
affect `:latest`. Delete it anyway, so every version tag has a release.

After the first release, check that the package at
<https://github.com/users/minh-tg/packages/container/package/arc-payables> is public. GitHub may
create it private, and then `docker pull` fails for everyone else.

## Testing it by hand

Three commands, no credentials, and nothing leaves the machine. The demo adapters are used unless a
provider is explicitly configured, so everything below is a local simulation.

```bash
uv run arc-payables-seed                 # a payable, a blocked invoice, a treasury and a supplier
uv run uvicorn arc_payables.api:app      # API and console on 127.0.0.1:8000
uv run arc-payables-worker --once --intake --autopay
```

Then open <http://127.0.0.1:8000/console/>. Straight after seeding the console is mostly empty; the
worker pass is what fills the settlement log and the invoice's policy checks. `DATABASE_PATH` names
the database, so `rm -f data/arc_payables.sqlite3` starts over.

Reading, evaluating and paying need no credential locally. Linking an invoice and recording an
approval do: both are refused with `human_approval_not_configured` until `API_KEY` and
`APPROVAL_TOKEN` are set, because approving is a human act and the service will not pretend one
happened.

### Flows worth walking

| Flow | How | What to look for |
| --- | --- | --- |
| Refuse a suspicious invoice | Evaluate `demo-invoice-suspicious` | `ESCALATED` with `payee_mismatch` failing, and the destination shown is the verified supplier record rather than the address on the invoice |
| Pay an authorized one | Pay `demo-invoice-legitimate` | `CONFIRMED`, then `ERP_RECORDED`, with the network fee as its own entry |
| Watch it run without a person | `uv run arc-payables-worker --once --intake --autopay` | The Worker view lists every step and what it declined, with the reason |
| A payable that arrives early | `PAYMENT_DUE_WINDOW_DAYS=-1 uv run arc-payables-worker --once --intake` | The discovered payable parks as `WAITING` with only `payment_timing` failing, which is a decision rather than an oversight |
| Then its due date arrives | `PAYMENT_DUE_WINDOW_DAYS=3 uv run arc-payables-worker --once --intake --autopay` | Intake reconsiders it and it is paid and booked, with nobody evaluating it by hand |
| The record can be checked | The verify button on an invoice | The hash chain recomputes, or it names the first entry that fails |
| Refusals | `uv run pytest -q -k "budget or suspicious or reduced"` | Each one shows the system declining instead of trusting |

The console's guided view is part of what is being reviewed. A new session opens with it on: dotted
terms whose definition opens in place, a plain introduction per view, and the suggested next move
beside anything that names a problem. The `Explaining:` control in the header turns it off, and the
words that explain a code stay either way.

### Watching the agent

The default layer is `heuristics`, which is a deterministic rules engine, so the stock demo calls no
model and says so on the Overview screen. To watch the planner work, point it at any
OpenAI-compatible endpoint (a local model is enough, no vendor account), and give it a trade-off to
reason about:

```bash
export DECISION_LAYER=dual_process
export PLANNER_BASE_URL=http://127.0.0.1:11434/v1    # ollama, vLLM, llama.cpp or a hosted gateway
export PLANNER_MODEL=<the model that endpoint serves>
export MIN_RESERVE_USDC=4900                         # the demo treasury holds 5000, so cash is tight
uv run arc-payables-worker --once --intake
```

The reserve floor is the lever: it turns the payment into a trade-off between paying now and keeping
cash, which is the one kind of question the planner is asked. Three things then show it:

* the Overview activity log names the layer and whether it is model-backed,
* the invoice's decision panel gains a deliberation entry with the model, the latency, and the
  prompt and response hashes, and the same decision is in the audit record at
  `GET /invoices/<invoice-id>`,
* `GET /payments/<reference>` carries the decision behind a payment, when there is a payment to ask
  about.

What the planner is asked is a hesitation, and a hesitation is not an authorization. Every case that
reaches it ends as an escalation or a wait, because that is what the fast layer was unsure about, so
the trace appears on an invoice awaiting a person rather than on one that settled. The clean invoice
that pays itself never consults a model at all. That is the design working as intended, and it is
worth knowing before trying to demonstrate the agent on the happy path.

A malformed, slow or off-list answer is rejected and the fast layer's answer stands, so a planner
that is down or confused changes nothing except the recorded trace.

## Commit messages

[Conventional Commits](https://www.conventionalcommits.org/): `type(scope): summary`, imperative
and lower case, under ~72 characters. Use the body to explain **why** the change is correct and
what it cost to get right, including the alternative you rejected and any defect the tests caught
along the way. That context is the part that is expensive to reconstruct later.

Types in use: `feat`, `fix`, `chore`, `docs`, `test`, `ci`, `refactor`, `perf`, `build`.

```
feat(contracts): budget limits the agent cannot exceed, fixed at deployment

The payment contract previously bounded a single payment. It now also enforces cumulative
budgets, all immutable and set at deployment so no key can raise them afterwards.
...
Verified: 19 Foundry tests, including boundaries at the exact cap and epoch rollover.
```

## Review expectations

A change is done when the tests pass, the behaviour is documented where a reader would look for it
(there is no separate docs site), and any limitation it introduces is written down rather than
implied. If something is unverified against a live system, say so in the pull request description.
an honest gap is cheaper than a false claim.
