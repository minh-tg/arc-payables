// SPDX-License-Identifier: MIT
pragma solidity ^0.8.28;

import {PaymentVault} from "../src/PaymentVault.sol";
import {VaultTestUSDC} from "./PaymentVault.t.sol";

interface VmVaultInvariant {
    function warp(uint256 timestamp) external;
    function chainId(uint256 newChainId) external;
    function prank(address sender) external;
    function addr(uint256 privateKey) external returns (address);
    function sign(uint256 privateKey, bytes32 digest) external returns (uint8 v, bytes32 r, bytes32 s);
    function getBlockTimestamp() external view returns (uint256);
}

/// @notice The only target of the random calls: payments, withdrawals, pauses, time, and a thief who tries everything.
/// @dev It is the paying wallet. It counts what happened itself, so the contract's own books are checked against it.
contract PaymentVaultHandler {
    VmVaultInvariant private constant vm = VmVaultInvariant(address(uint160(uint256(keccak256("hevm cheat code")))));
    uint256 private immutable policyKey;
    PaymentVault private immutable vault;
    VaultTestUSDC private immutable token;
    address private immutable pauser;
    address private immutable treasurer;

    address[3] public recipients = [address(0xBEEF), address(0xF00D), address(0xCAFE)];
    uint64 public minEpoch;
    uint64 public maxEpoch;
    uint256 public actionCalls;
    uint256 public settled;
    uint256 public withdrawn;
    uint256 public maxSettled;
    uint256 public settledWhilePaused;
    uint256 public payments;
    uint256 public withdrawals;
    uint256 public thefts;
    bool public shouldBePaused;

    constructor(VaultTestUSDC token_, PaymentVault vault_, uint256 policyKey_, address pauser_, address treasurer_) {
        (token, vault, policyKey, pauser, treasurer) = (token_, vault_, policyKey_, pauser_, treasurer_);
        minEpoch = maxEpoch = vault.epochAt(block.timestamp);
    }

    function pay(uint96 amountSeed, uint8 recipientIndex, uint64 expiryOffset, bytes32 paymentId) public {
        actionCalls++;
        // Around the limits of one payment, or nearly every random amount would be far too big.
        uint256 amount = uint256(amountSeed) % (2 * uint256(vault.perPaymentCap()) + 1);
        PaymentVault.Permit memory permit = _permit(recipients[recipientIndex % 3], amount, paymentId);
        permit.expiry += expiryOffset % 3600;
        bytes memory signature = _sign(policyKey, permit);
        try vault.pay(permit, signature) {
            payments++;
            settled += amount;
            if (amount > maxSettled) maxSettled = amount;
            if (shouldBePaused) settledWhilePaused += amount;
        } catch {}
    }

    function withdraw(uint96 amountSeed) public {
        actionCalls++;
        uint256 amount = uint256(amountSeed) % 200e6;
        vm.prank(treasurer);
        try vault.withdraw(amount) {
            withdrawals++;
            withdrawn += amount;
        } catch {}
    }

    function moveTime(uint64 secondsToMove) public {
        actionCalls++;
        vm.warp(vm.getBlockTimestamp() + 1 + (secondsToMove % 7200));
        maxEpoch = vault.epochAt(vm.getBlockTimestamp());
    }

    function pause() public {
        actionCalls++;
        vm.prank(pauser);
        try vault.pause() {
            shouldBePaused = true;
        } catch {}
    }

    function unpause() public {
        actionCalls++;
        vm.prank(treasurer);
        try vault.unpause() {
            shouldBePaused = false;
        } catch {}
    }

    /// @dev Everything somebody without the right key can try. None of it may ever work.
    function steal(address thief, uint96 amountSeed, uint256 key, bytes32 paymentId) public {
        actionCalls++;
        if (thief == pauser || thief == treasurer || thief == address(vm)) return;
        uint256 amount = 1 + uint256(amountSeed) % vault.perPaymentCap();
        vm.prank(thief);
        try vault.withdraw(amount) {
            thefts++;
        } catch {}
        vm.prank(thief);
        try vault.unpause() {
            thefts++;
        } catch {}
        vm.prank(pauser);
        try vault.unpause() {
            thefts++;
        } catch {}
        vm.prank(thief);
        try token.transferFrom(address(vault), thief, amount) {
            thefts++;
        } catch {}
        key = 1 + key % type(uint128).max;
        if (key == policyKey) return;
        PaymentVault.Permit memory permit = _permit(recipients[0], amount, paymentId);
        bytes memory signature = _sign(key, permit);
        try vault.pay(permit, signature) {
            thefts++;
        } catch {}
    }

    function _permit(address recipient, uint256 amount, bytes32 paymentId)
        private
        view
        returns (PaymentVault.Permit memory)
    {
        return PaymentVault.Permit({
            payer: address(this),
            token: address(token),
            recipient: recipient,
            amount: amount,
            evidenceHash: keccak256(abi.encode(paymentId, recipient)),
            paymentId: paymentId,
            expiry: uint64(vm.getBlockTimestamp() + 1)
        });
    }

    function _sign(uint256 key, PaymentVault.Permit memory permit) private returns (bytes memory) {
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(key, vault.hashPermit(permit));
        return abi.encodePacked(r, s, v);
    }
}

contract PaymentVaultInvariantTest {
    VmVaultInvariant private constant vm = VmVaultInvariant(address(uint160(uint256(keccak256("hevm cheat code")))));
    uint256 private constant POLICY_KEY = 0xA11CE;
    uint256 private constant FUNDS = 1_000_000e6;
    uint96 private constant PER_PAYMENT_CAP = 100e6;
    uint96 private constant EPOCH_CAP = 1_000e6;
    uint96 private constant RECIPIENT_CAP = 500e6;
    uint64 private constant EPOCH_LENGTH = 3_600;

    VaultTestUSDC private token;
    PaymentVault private vault;
    PaymentVaultHandler private handler;
    address private pauser = address(0x5a5);
    address private treasurer = address(0x7EA);

    // These ABI getters are Foundry's invariant-target protocol, not Vm cheatcodes.
    struct FuzzSelector {
        address addr;
        bytes4[] selectors;
    }

    function targetContracts() public view returns (address[] memory targets) {
        targets = new address[](1);
        targets[0] = address(handler);
    }

    function targetSelectors() public view returns (FuzzSelector[] memory targets) {
        bytes4[] memory selectors = new bytes4[](6);
        selectors[0] = PaymentVaultHandler.pay.selector;
        selectors[1] = PaymentVaultHandler.moveTime.selector;
        selectors[2] = PaymentVaultHandler.pause.selector;
        selectors[3] = PaymentVaultHandler.unpause.selector;
        selectors[4] = PaymentVaultHandler.withdraw.selector;
        selectors[5] = PaymentVaultHandler.steal.selector;
        targets = new FuzzSelector[](1);
        targets[0] = FuzzSelector(address(handler), selectors);
    }

    function setUp() public {
        vm.chainId(5_042_002);
        token = new VaultTestUSDC();
        vault = new PaymentVault(
            address(token),
            vm.addr(POLICY_KEY),
            pauser,
            treasurer,
            PER_PAYMENT_CAP,
            EPOCH_CAP,
            RECIPIENT_CAP,
            EPOCH_LENGTH
        );
        token.mint(address(vault), FUNDS);
        handler = new PaymentVaultHandler(token, vault, POLICY_KEY, pauser, treasurer);
    }

    /// @dev Fails if the random calls silently stop reaching the handler.
    function afterInvariant() public view {
        require(handler.actionCalls() > 0, "the random calls did not reach the handler");
    }

    /// @dev The random runs only mean something if the handler's actions really work.
    function test_the_handler_really_pays_pauses_withdraws_and_changes_the_day() public {
        handler.pay(PER_PAYMENT_CAP, 0, 0, bytes32(uint256(1)));
        handler.pay(PER_PAYMENT_CAP, 0, 0, bytes32(uint256(1)));
        handler.pay(PER_PAYMENT_CAP + 1, 0, 0, bytes32(uint256(2)));
        require(handler.payments() == 1, "a valid payment failed, or a repeated or too big one went out");
        handler.pause();
        handler.steal(address(0xBAD), 5, 7, bytes32(uint256(9)));
        require(handler.shouldBePaused() && vault.paused(), "the handler did not pause");
        handler.pay(1, 1, 0, bytes32(uint256(3)));
        handler.withdraw(5e6);
        require(handler.payments() == 1 && handler.withdrawals() == 1, "a pause let a payment out or kept money in");
        handler.unpause();
        handler.steal(address(0xBAD), 5, 7, bytes32(uint256(9)));
        handler.pay(1, 1, 0, bytes32(uint256(3)));
        require(handler.payments() == 2, "starting again did not work");
        uint64 epoch = handler.maxEpoch();
        handler.moveTime(EPOCH_LENGTH);
        require(handler.maxEpoch() > epoch, "the day did not change");
        invariant_money_leaves_only_as_payments_and_withdrawals();
        invariant_the_books_match_what_was_paid();
        invariant_nobody_without_the_right_key_gets_anywhere();
    }

    function test_the_handler_reaches_both_budgets_exactly() public {
        uint256 id = 1;
        for (uint8 recipient = 0; recipient < 2; recipient++) {
            for (uint256 count = 0; count < 5; count++) {
                handler.pay(PER_PAYMENT_CAP, recipient, 0, bytes32(id++));
            }
            if (recipient == 0) {
                handler.pay(1, recipient, 0, bytes32(id++));
                require(handler.settled() == RECIPIENT_CAP, "recipient cap allowed one extra unit");
            }
        }
        require(handler.settled() == EPOCH_CAP, "the exact budget did not go out");
        handler.pay(1, 2, 0, bytes32(id++));
        require(handler.settled() == EPOCH_CAP, "epoch cap allowed one extra unit");
    }

    function invariant_money_leaves_only_as_payments_and_withdrawals() public view {
        uint256 received;
        for (uint256 index = 0; index < 3; index++) {
            received += token.balanceOf(handler.recipients(index));
        }
        require(received == handler.settled(), "suppliers got something else than what was paid");
        require(token.balanceOf(treasurer) == handler.withdrawn(), "the treasurer got something else");
        require(token.balanceOf(address(vault)) + received + handler.withdrawn() == FUNDS, "money left in another way");
    }

    function invariant_nobody_without_the_right_key_gets_anywhere() public view {
        require(handler.thefts() == 0, "a thief got something");
        require(vault.paused() == handler.shouldBePaused(), "someone else stopped or started payments");
    }

    function invariant_the_books_match_what_was_paid() public view {
        uint256 total;
        for (uint64 epoch = handler.minEpoch(); epoch <= handler.maxEpoch(); epoch++) {
            uint256 sum;
            for (uint256 index = 0; index < 3; index++) {
                uint256 spent = vault.recipientEpochSpent(epoch, handler.recipients(index));
                require(spent <= RECIPIENT_CAP, "a supplier got more than its budget");
                sum += spent;
            }
            require(sum == vault.epochSpent(epoch), "supplier totals and the daily total differ");
            require(sum <= EPOCH_CAP, "more than the budget went out");
            total += sum;
        }
        require(total == handler.settled(), "the books differ from what was paid");
    }

    function invariant_no_payment_exceeds_its_limit() public view {
        require(handler.maxSettled() <= PER_PAYMENT_CAP, "a payment exceeded the per-payment cap");
    }

    function invariant_nothing_is_paid_while_paused() public view {
        require(handler.settledWhilePaused() == 0, "a payment settled while paused");
    }
}
