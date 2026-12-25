# Verified, unverified and not built

**Live-evidence scope:** Arc Testnet test USDC and a disposable ERPNext sandbox. The
[submission evidence packet](submission-evidence.md) distinguishes directly observed chain,
Circle and ledger records from reported historical workflow behavior. The original application's
state/approval audit and production assurance remain unverified by that packet.

**The payment contract is new.** `PaymentVault` holds the money itself. It has paid two real bills so far, 0.01 test
USDC each on Arc Testnet, sent through Circle on 25 December 2026 and booked in the ERPNext sandbox (contract
`0x6200109Fc1cf41Ff68Fbd7B01A71cfc68FC5b951`, tx `0x52aeb229270fda49faa6fb057d13b59cc0421b45f10a212c7b5fed3739849c19`
and `0x48e2a23a6b0bbc792d1a3d0efdc4e72e500e72c6c72848e2e64657c8fead984f`).
Between the two it was paused, started again and emptied there. During the pause the contract said it would refuse a
signed payment (asked, not sent). The withdrawal moved 0.04 test USDC to the treasurer's address (tx
`0xe501e1c6db54de0b5edd4b20f6cee9e3a1edad3e32a4f1a175f693a9ae9bccb5`). Everything below was paid with the first
contract, `PaymentGuard`, which took the money from the wallet and is no longer in the repository.

*Arc Testnet, test USDC.* `PaymentGuard` at
`0xbe0477081f90e68b6699a585d5d31ad93d96f318` (deploy tx `0xb0e3b5fbc6a41db4dd6243b7454fe9dde31d305674f9e641f8f43d0d005139fe`, block 64882475) carries immutable budgets of 0.05 USDC per payment, 0.20 USDC per epoch and 0.05 USDC per recipient per epoch. An earlier guard at `0x79f4735b5cfb604bb7e3039b48e0e3f41892866b` held 2/5/2 USDC caps and settled three payments (2 USDC, 1 USDC, 0.01 USDC). Each recipient's ERC-20 balance rose by exactly the authorized amount, `arc-payables-verify-arc` read the deployed caps back off the chain and confirmed the chain id, the USDC bytecode, `decimals() == 6`, `symbol() == USDC`, the guard's policy signer and its payment token, and a 250 USDC invoice was refused by the preflight before anything was signed because the old contract's per-payment cap was 2 USDC.

*ERPNext.* Both payments were written back as a Payment Entry for exactly the supplier's amount plus
a network-fee Journal Entry, and the invoice reached `ERP_RECORDED`. A worker pass then paid a nano invoice unattended: tx `0x801b2ad9eb90b08e916fa65dea94d2dba70187532f1cc76d102876cccd53333b` sent 0.01 USDC through the nano-cap guard, and the sandbox holds `ACC-PAY-2026-00011` plus fee entry `ACC-JV-2026-00005` behind it. The bootstrap, the balanced GL
entries and an idempotent re-run were verified in the same sandbox.

*Circle Developer-Controlled Wallets.* A Circle SCA wallet on Arc Testnet settled 0.01 USDC through
the same guard: tx `0x007678e3a08575390a39b8a77ac7598847db3ca7f0fb8a01eae39a1b61741db0` (Circle operation
`f419795e-6677-5131-85e9-f7db1f429807`), and the recipient's balance rose by exactly the authorized
amount. The ledger took it as `ACC-PAY-2026-00012` with zero deductions plus fee entry
`ACC-JV-2026-00006`; invoice `ACC-PINV-2026-00015` is Paid. Those submitted documents and
balanced GL entries were independently inspected. The original application's reported
`ERP_RECORDED` state remains unverified. `arc-payables-verify-arc` implements a configured
`ARC-TESTNET` SCA check before signing. Public operation logs identify a nonzero paymaster;
its ownership, ultimate funding/billing and economic fee-expense treatment remain unverified.
The journal's $0.02 matches settlement-only rounding, not a verified aggregate operation cost.

The live runs also found four defects that no mock had: the native-gas to ERC-20 fee conversion was
off by a factor of 10\*\*6 (the first payment reported 1 micro-USDC where the chain says 3489, and the
corrected code then reported 3130 for the second against the chain's 3130), a misnamed trade limit
was silently ignored because settings accepted unknown fields, the deployment script used a
cheatcode this forge build does not have so it had never actually run, and the Circle adapter
accepted only a `networkFeeUsdc` object where Circle returns a plain 18-decimal `networkFee` scalar,
which left the first Circle settlement unbookable.

**Not verified live:**

- The **Circle Developer-Controlled Wallet** path has now settled real testnet USDC and reached
  `ERP_RECORDED`, but only on Arc Testnet. Circle's own `transactionScreeningEvaluation` returns no
  verdict, so address screening stays unavailable and invoices still escalate for a human. The fee
  recorded is the total Circle-reported cost of *every* operation that settled the payment, with the
  per-operation split kept in `fee_breakdown`, exactly as on the local-key path. Both providers run on mainnet only with
  `ARC_NETWORK=mainnet` and the unaudited-guard acknowledgement, and no mainnet payment has been made.
- The fee we absorb is booked rounded up to the company currency's smallest unit, because a ledger in USD cannot represent a fraction of a cent. The entry's remark records the measured figure, and the rounding can overstate our own cost by less than one unit per payment. A company whose base currency is the stablecoin needs no rounding.
- The live writeback above was verified on a **disposable local sandbox**. A production chart of accounts, a least-privilege runtime user, and an accountant's review of the mapping are still the operator's job; [docs/accounting.md](accounting.md) states exactly what evidence closes each of those.
- Address screening's OpenSanctions provider is implemented behind its interface with deterministic evidence and fail-closed behavior, but no live call has been made (no API key configured), so a real deployment still relies on human review until it is exercised.
- The fee is measured from the transaction receipt's `gasUsed * effectiveGasPrice`, which Arc reports as 18-decimal native USDC against a 6-decimal token. That conversion is now pinned by a test using a real receipt's numbers. A fee the ledger cannot represent is booked rounded up, and a company whose base currency is the settlement asset needs no rounding at all.

**Not built:** no mainnet payment has been made (the mainnet path is tested against a local chain with mainnet's chain ID, see [docs/mainnet.md](mainnet.md)), only USDC settlement (currency support is extensible but unimplemented), and there is no hosted-KMS signer implementation: `SIGNER_BACKEND=kms` fails closed instead of pretending to sign. The policy key can instead live on a [PKCS#11 token](signing.md) (`SIGNER_BACKEND=pkcs11`), where it cannot be exported; that path is tested against a SoftHSM2 software double, which is not hardware assurance, and a real HSM exercise plus independent review are still release gates. The console now supports [OIDC individual identity, MFA proof, approval roles, attribution and revocation](identity.md) for one business per deployment. That implementation is tested with a cryptographic local IdP fixture; real-provider SSO/MFA enforcement and deprovisioning still need deployment validation and independent security review. Demo/shared testnet credentials are not production identity.

**Operational prerequisites left to the operator:** replace and human-verify the demo supplier wallet (currently an unverified placeholder), create a narrowly scoped runtime ERPNext user, and decide address-screening vendor/keys.

- The sample policy limits, supplier, invoices, wallet, and mock tx hashes are demo data only.
- A new or unverified Supplier wallet cannot be supplied by an invoice. The only possible reviewed payment destination remains the address in the trusted Supplier record; updating that record is a separate privileged business process outside this agent.
