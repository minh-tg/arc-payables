# Paying on Arc Testnet

## Sending a real Arc Testnet payment

`arc-payables-live-run` sends one payment, and refuses to guess. It checks the chain id from the
node, the deployed guard's budgets, that the destination is a **human-verified** trusted
Supplier wallet, that the invoice is linked to an acceptable accounting payable, and that the
treasury covers the amount while preserving the reserve. Nothing is signed without `--confirm`,
so the dry run is free:

```bash
uv run arc-payables-verify-arc                        # read-only: is this deployment ready, and what is missing?
uv run arc-payables-live-run --invoice <invoice-id>   # preflight only
uv run arc-payables-live-run --invoice <invoice-id> --confirm
```

Setup, in order. The first three need your keys, which never leave your machine:

```bash
arc-canteen login                                # a funded Arc Testnet wallet and an RPC URL
export RPC=$(arc-canteen rpc-url)
cast wallet new                                  # the supplier destination you control
cast wallet new                                  # the policy signer; must differ from the deployer

export DEPLOYER_PRIVATE_KEY=<arc-canteen wallet key>
export PERMIT_SIGNING_PRIVATE_KEY=<policy signer key>
export PAYMENT_VAULT_PER_PAYMENT_CAP=50000       # 0.05 USDC per payment, in 6-decimal units
export PAYMENT_VAULT_EPOCH_CAP=200000
export PAYMENT_VAULT_RECIPIENT_EPOCH_CAP=50000
export PAYMENT_VAULT_EPOCH_LENGTH_SECONDS=86400
export PAYMENT_VAULT_PAUSER=<an address that may stop payments>
export PAYMENT_VAULT_TREASURER=<an address that may start them again and take the money out>
export PAYMENT_VAULT_PAYING_WALLET=<address of the treasury payer key below>
forge script script/DeployPaymentVault.s.sol --rpc-url $RPC --broadcast

export PAYMENT_PROVIDER=local
export LOCAL_PAYMENT_PRIVATE_KEY=<treasury payer key>
export LOCAL_PAYMENT_GUARD_ADDRESS=<contract from the deploy>
export LOCAL_PAYMENT_RPC_URL=$RPC
# Shared-token access to a real provider must be explicit; the default AUTH_MODE=demo refuses it.
export AUTH_MODE=testnet_tokens
export API_KEY=<shared testnet API key>
export APPROVAL_TOKEN=<shared testnet approval token>
```

The contract starts empty. Send it the USDC for suppliers with a token transfer, and leave the paying wallet a
little for gas. The amount is in 6-decimal units, here 0.20 USDC:

```bash
cast send 0x3600000000000000000000000000000000000000 "transfer(address,uint256)" <contract> 200000 \
  --rpc-url $RPC --interactive
```

With Circle the wallet can stay empty here: Circle pays the gas on testnets, up to a daily limit.

For a real deployment, use `AUTH_MODE=oidc` instead and read [docs/identity.md](identity.md);
the shared-token mode is a testnet migration path, not production identity.

Then set `custom_usdc_wallet_address` on the demo Supplier to the supplier address and tick
`custom_usdc_wallet_verified` **in ERPNext**, by hand. That is deliberately the one step the tooling
will not do: changing a trusted payment destination is a privileged human act, and every payment
is refused until it has happened.

The demo thresholds matter here. The default reserve floor is 2,000 USDC, so either lower
`MIN_RESERVE_USDC`/`MAX_INVOICE_USDC` for a small run or send the contract enough money; a preflight
failure says exactly which limit was hit.

## Optional Arc Testnet setup (not exercised here)

0. Check the hardcoded Arc assumptions against live Arc Testnet before doing anything else. This is read-only, needs no credentials, and never signs or submits:

```bash
uv run arc-payables-verify-arc
```

It verifies the chain ID is `5042002`, that the documented USDC address has bytecode with `decimals() == 6` and `symbol() == USDC`, and, once configured, that the deployed guard's `policySigner()` and `paymentToken()` match your configuration and reports the balances of the contract and the wallet. It exits non-zero with an explicit `TODO` list while live payment is unconfigured.

1. In Circle Console, generate and register a **test** entity secret yourself; store the entity secret and recovery material outside this repo. Create a **Developer-Controlled SCA** on `ARC-TESTNET`; record its wallet ID and address. The Arc testnet faucet is at [faucet.circle.com](https://faucet.circle.com/).
2. Configure the local environment with `PAYMENT_PROVIDER=circle`, a test Circle API key/entity secret, wallet ID/address, `CIRCLE_GUARD_ADDRESS`, `PERMIT_SIGNING_PRIVATE_KEY`, and `CIRCLE_RPC_URL=https://rpc.testnet.arc.io`. `PERMIT_SIGNING_PRIVATE_KEY` is the policy signer corresponding to the guard's `policySigner`; it is separate from Circle's wallet credential. Do not place either secret in model context.
3. Deploy the guard using Foundry only to Arc Testnet. It needs the `PAYMENT_VAULT_*` values from above. The deployer key is local-only; the constructor token is fixed to the documented Arc Testnet USDC address. With the local environment populated, run `forge script script/DeployPaymentVault.s.sol:DeployPaymentVault --rpc-url https://rpc.testnet.arc.io --broadcast` (the script refuses a non-Arc-Testnet chain ID). Save the deployed address in local config and send the contract the money for suppliers.
4. Set `API_KEY` and a separate `APPROVAL_TOKEN`. Test wallet balance, guard signer/token, and Circle's wallet chain/account type. Make a low-value sandbox payment only after the deterministic checks pass; Circle `COMPLETE` is required before ERPNext writeback.
5. Set `ACCOUNTING_PROVIDER=frappe` only after the sandbox mapping below is verified. Live writeback is otherwise disabled.

The backend refuses an RPC whose chain ID is not the configured network's (`5042002` on testnet). For mainnet, follow [docs/mainnet.md](mainnet.md) instead. Circle wallet/entity secrets and the policy signing key are read only by server adapters and never logged or serialized into the agent decision.

## Circle platform usage

Used today, and verified live rather than asserted:

* **Developer-Controlled Wallets.** The payer is a Circle SCA (`accountType: SCA`, wallet core
  `circle_6900_singleowner_v4`) on `ARC-TESTNET`. The adapter reads the wallet back from Circle before
  it signs anything and refuses a wallet that is not the configured Arc smart account, so a
  misconfigured address fails closed instead of sending.
* **USDC** on Arc, settled through the guard.
* **Contracts.** The budget is enforced by an on-chain guard rather than by configuration, and the
  service cannot change it.
* **Gas payer in the checked operation.** Both Circle settlements, made with the first contract, which took the money from the wallet, debited the wallet exactly the
  payment amount and nothing else, and the transaction was relayed by a different address carrying a
  `userOpHash`. The checked UserOperationEvent has a nonzero paymaster address
  (0x03df76c8...63103b), the protocol-level gas payer for that operation. Who owns or funds that
  paymaster, and what the business paid, is not verified here. Run
  `uv run python script/check-paymaster.py` to read that field back from the public receipt; it
  exits nonzero when the receipt cannot be read. The recorded network fee is whatever Circle reports
  for the settling operation, and it is booked as our own cost either way.

Deliberately not used yet, with the reason each one is a decision rather than a gap:

* **USYC.** Available on Arc Testnet with published contract addresses, but restricted to entities
  that are not U.S. persons under Regulation S. Subscribing is an onboarding and eligibility step for
  the operator, not an adapter.
* **Gateway.** Reachable now, since it takes an API key, a wallet and USDC. It is not wired because a
  deposit moves treasury funds into a Gateway contract outside the guard, and adding an uncapped
  money-movement path would weaken the one claim this system rests on. It belongs behind the same
  kind of stated limit as a payment.
* **CCTP and App Kit.** Both need a second chain and a wallet on it, which is a real cross-chain
  deployment rather than a small adapter.
* **EURC.** The mapping supports one settlement currency at a time and refuses anything without an
  explicit rate, so a euro vendor is a configuration and FX question first.

Each is an adapter behind an existing port rather than a redesign, and none of them changes the
policy, the guard, or the audit chain.
