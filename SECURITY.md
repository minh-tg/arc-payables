# Security policy

This project moves money, so the interesting failures are the ones that move it wrongly. Please
treat anything in that category as security-relevant rather than as a bug report.

## Reporting

Report privately through GitHub's [security advisories](https://github.com/minh-tg/arc-payables/security/advisories/new) rather than
a public issue. Include what you did, what happened, and what you expected. If a credential may
have been exposed, say so plainly in the first line and rotate it before anything else.

There is no bounty and no formal SLA; this is a testnet project and it is not running anyone's
production treasury.

## What is in scope

* Anything that lets a payment be authorized without the deterministic policy passing.
* Anything that lets a payment destination, or an amount, be set by invoice data, an uploaded
  document, a supplier record that was never verified, or a language model.
* Anything that causes a second payment for one authorization, or that reports a settlement that
  did not happen.
* Anything that lets the audit chain be rewritten without detection, or that makes a rewrite look
  verified.
* Anything that exposes a signing key, a Circle entity secret, or an API credential to a caller,
  a log, the repository, or a model's context.
* Anything that lets the service run on Arc mainnet without `ARC_MAINNET_ACKNOWLEDGE_UNAUDITED_GUARD`,
  or lets a payment signed for one Arc network settle on, or be recorded as, the other.

## What is not in scope

* Chains other than Arc. The guard refuses to deploy anywhere except Arc mainnet and Arc Testnet,
  by construction.
* A local operator with database access deleting or editing their own records. The audit chain
  makes that detectable, not prevented.
* Testnet USDC having no value, which is the point of it. Mainnet USDC does have value, and
  mainnet is opt-in behind an acknowledgement that the guard is unaudited; see
  [docs/mainnet.md](docs/mainnet.md).

## Hard rules the code already assumes

* A signing key is read only by the payment service. The advisory layer has no signing tools and
  never receives one.
* `SIGNER_BACKEND` is a closed set: `kms` fails closed rather than falling back to a local key, and
  an unknown value is refused. With `SIGNER_BACKEND=pkcs11`, start-up refuses a token key that is
  extractable, on the wrong curve, unable to sign, or whose private value can be read.
* Any configuration that would allow an unbounded payment is refused at deployment: the payment
  contract cannot be deployed without explicit caps, and an epoch cap smaller than a single payment is
  rejected.
* Credentials belong in the environment, never in the repository. `LICENSE`, `.gitignore` and CI
  are configured so a secret in the tree is a mistake rather than a convenience.
