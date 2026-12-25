# Running on Arc mainnet

Arc Payables runs on Arc Testnet by default. It can also run on Arc mainnet (chain ID `5042`),
where payments move real USDC. Read this whole page before you set `ARC_NETWORK=mainnet`.

## What you are accepting

- **The PaymentVault contract has not had an external audit, and it holds all the money for suppliers.** It has unit
  tests, random-sequence tests and a check that breaks each rule and expects a failing test, but nobody outside
  this project has reviewed it. A mistake in it could lose the whole balance, so keep only what upcoming payments
  need plus `MIN_RESERVE_USDC` (2,000 USDC by default) in it.
- **Someone who takes over the server can pay out up to the caps.** It has the signing key, or can use it, and the
  paying wallet. See [what a stolen server can still do](how-it-works.md#what-a-stolen-server-can-still-do).
- **It has made one payment with Arc's own USDC contract**, 0.01 test USDC on Arc Testnet. Pausing and taking money out
  were only tested with a local stand-in. Try a payment, a pause and a withdrawal on Arc Testnet before you use mainnet.
- **No mainnet payment has been made by this project.** The mainnet path is tested end to end
  against a local chain that carries mainnet's chain ID, through both the Circle and the local-key
  executors. That proves the code paths, not Arc mainnet or Circle's production API.
- **Keys you hold control real money.** With `PAYMENT_PROVIDER=local` the payer key sits in this
  server's environment. With `SIGNER_BACKEND=env` so does the policy key. Prefer Circle for the
  payer and a [PKCS#11 token](signing.md) for the policy key.

The service refuses to start on mainnet unless `ARC_MAINNET_ACKNOWLEDGE_UNAUDITED_GUARD=true`, and
it logs a warning on every start. It also refuses mainnet with `PAYMENT_PROVIDER=mock` or
`ACCOUNTING_PROVIDER=mock`, with the simulated sanctions check (`SCREENING_PROVIDER=fixture`, the
default), in the hosted demo profile, and without individual sign-in (`AUTH_MODE=oidc`). Simulated accounting is refused because supplier wallets would then come only
from this database, with no accounting system behind them. Shared API tokens are
refused because anyone holding them could pay real USDC and no approval would name a person.

## Who authorizes a payment

Every payment records who or what authorized it, on the payment and in its audit event
(`authorized_by`). Only the console and the API tie that to a signed-in person:

| Path | Recorded as | What it needs on mainnet |
| --- | --- | --- |
| Console or API | the OIDC identity of the person who paid | `AUTH_MODE=oidc` |
| `arc-payables-worker` with autopay | `worker_autopay`, with no person | `WORKER_AUTOPAY=true` and `WORKER_MAINNET_AUTOPAY=true` |
| `arc-payables-live-run --confirm` | `operator` and the name given | `--operator <name>`; the name is typed, not verified |

Without `WORKER_MAINNET_AUTOPAY=true` the worker's autopay step fails on mainnet, so each pass
reports degraded and alerts fire; nothing is paid.

## Set it up

1. Deploy the payment contract on mainnet. The deploy script accepts chain IDs `5042` and `5042002` and refuses
    every other chain. Name the policy signer by address, so a key on a hardware token never has to
    be exported. Choose small caps for a first deployment:

    ```sh
    export DEPLOYER_PRIVATE_KEY=<a funded mainnet key that pays for the deployment, not the policy key>
    export PERMIT_SIGNING_ADDRESS=<the policy signer's address>
    export PAYMENT_VAULT_PER_PAYMENT_CAP=50000000        # 50 USDC, in 6-decimal units
    export PAYMENT_VAULT_EPOCH_CAP=200000000             # 200 USDC per epoch
    export PAYMENT_VAULT_RECIPIENT_EPOCH_CAP=100000000   # 100 USDC per supplier per epoch
    export PAYMENT_VAULT_EPOCH_LENGTH_SECONDS=86400
    export PAYMENT_VAULT_PAUSER=<an address that may stop payments, and nothing else>
    export PAYMENT_VAULT_TREASURER=<an address whose key stays offline; it can take all the money out>
    export PAYMENT_VAULT_PAYING_WALLET=<the wallet that will send the payments>
    forge script script/DeployPaymentVault.s.sol:DeployPaymentVault --rpc-url https://rpc.mainnet.arc.io --broadcast
    ```

    The script refuses keys that share two of these roles. Caps and keys are fixed at deployment. Changing one
    means deploying a new contract and moving the money with the treasurer key. Nobody can replace a lost
    treasurer key: the money can then only leave as payments.

    Send the money for suppliers to the contract with a normal USDC token transfer (the ERC-20 `transfer`), first a
    small amount. A plain native transfer is refused. The paying wallet only needs a little USDC for gas.
    Circle can pay that for you, on mainnet only after you set up a Gas Station policy in its console. We have not
    tested that on Arc mainnet, so keep some USDC in the wallet.

2. Configure the service:

    ```sh
    ARC_NETWORK=mainnet
    ARC_MAINNET_ACKNOWLEDGE_UNAUDITED_GUARD=true
    AUTH_MODE=oidc                     # plus the OIDC_* settings in docs/identity.md
    SCREENING_PROVIDER=opensanctions   # plus OPENSANCTIONS_API_KEY; or unavailable, then a person reviews every invoice
    PAYMENT_PROVIDER=circle            # or local
    CIRCLE_GUARD_ADDRESS=<the contract from step 1>
    ```

    [docs/identity.md](identity.md) covers the identity provider, MFA and the roles that separate
    approvers from payers.

    For Circle, the wallet must be an SCA on Circle's `ARC` blockchain; a wallet on `ARC-TESTNET` is
    refused. Leave `CIRCLE_RPC_URL` and `LOCAL_PAYMENT_RPC_URL` empty to use
    `https://rpc.mainnet.arc.io`, or set another mainnet endpoint from Arc's RPC list.

3. Check the deployment without sending anything:

    ```sh
    uv run arc-payables-verify-arc                      # chain ID, USDC, the contract's keys, caps and balance
    uv run arc-payables-live-run --invoice <invoice-id> # preflight only, nothing is signed
    ```

4. Make the first payment small, then run `uv run arc-payables-reconcile` and check the
    transaction on [explorer.arc.io](https://explorer.arc.io).

## What keeps testnet and mainnet apart

| Layer | How it refuses the wrong network |
| --- | --- |
| Database | The first start records the network, and a database is refused on the other one. Give each network its own `DATABASE_PATH`. |
| Permit | The EIP-712 domain includes the chain ID and the guard address, so a testnet permit cannot settle on a mainnet guard. |
| Executor | Both executors read `eth_chainId` from the node before they read or send anything, and refuse a node of the other network. |
| Circle wallet | The wallet's blockchain must be `ARC` on mainnet and `ARC-TESTNET` on testnet. |
| Reconciliation | A record signed for another chain is reported as `chain_id_mismatch`, and a node of another chain stops the run. |
| Ledger | ERPNext references start with `ARC:` on mainnet and `ARC-TESTNET:` on testnet. |
| Console | The environment label and the payment dialog name Arc mainnet, and explorer links follow each payment's own chain ID. |

## Not verified

- A payment on Arc mainnet, through either executor.
- Circle's production Wallets API on the `ARC` blockchain.
- Who pays gas on mainnet. The testnet evidence shows a Circle paymaster sponsoring SCA operations;
  `arc-payables-verify-arc`'s paymaster check reads that testnet transaction only.
