// SPDX-License-Identifier: MIT
pragma solidity ^0.8.28;

import {PaymentVault} from "../src/PaymentVault.sol";

interface VmVaultTest {
    function addr(uint256 privateKey) external returns (address);
    function sign(uint256 privateKey, bytes32 digest) external returns (uint8 v, bytes32 r, bytes32 s);
    function warp(uint256 timestamp) external;
    function chainId(uint256 newChainId) external;
    function getBlockTimestamp() external view returns (uint256);
    function prank(address sender) external;
}

/// @notice A 6-decimal token that can also misbehave, so the contract's answer to that is tested.
contract VaultTestUSDC {
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;
    bool public answersFalse;
    bytes public callback;
    bool public callbackSucceeded;

    function mint(address to, uint256 amount) external {
        balanceOf[to] += amount;
    }

    function setAnswersFalse(bool value) external {
        answersFalse = value;
    }

    function setCallback(bytes calldata data) external {
        callback = data;
    }

    function approve(address spender, uint256 amount) external returns (bool) {
        allowance[msg.sender][spender] = amount;
        return true;
    }

    function transfer(address to, uint256 amount) external returns (bool) {
        if (answersFalse) return false;
        if (callback.length > 0) (callbackSucceeded,) = msg.sender.call(callback);
        return _move(msg.sender, to, amount);
    }

    function transferFrom(address from, address to, uint256 amount) external returns (bool) {
        require(allowance[from][msg.sender] >= amount, "allowance");
        allowance[from][msg.sender] -= amount;
        return _move(from, to, amount);
    }

    function _move(address from, address to, uint256 amount) private returns (bool) {
        require(balanceOf[from] >= amount, "balance");
        balanceOf[from] -= amount;
        balanceOf[to] += amount;
        return true;
    }
}

/// @dev This test contract is the paying wallet.
contract PaymentVaultTest {
    VmVaultTest private constant vm = VmVaultTest(address(uint160(uint256(keccak256("hevm cheat code")))));
    uint256 private constant POLICY_KEY = 0xA11CE;
    uint256 private constant CHAIN_ID = 5_042_002;
    uint64 private constant DAY = 86_400;
    uint256 private constant START = 20_000 * uint256(DAY) + 1_000;
    uint96 private constant PAYMENT_CAP = 5_000_000;
    uint96 private constant DAY_CAP = 12_000_000;
    uint96 private constant SUPPLIER_CAP = 8_000_000;
    uint256 private constant FUNDS = 100_000_000;

    VaultTestUSDC private token;
    PaymentVault private vault;
    address private signer;
    address private supplier = address(0xBEEF);
    address private otherSupplier = address(0xF00D);
    address private pauser = address(0x5a5);
    address private treasurer = address(0x7EA);
    address private stranger = address(0xBAD);

    function setUp() public {
        vm.chainId(CHAIN_ID);
        vm.warp(START);
        token = new VaultTestUSDC();
        signer = vm.addr(POLICY_KEY);
        vault = _deploy();
        token.mint(address(vault), FUNDS);
    }

    // ---- a payment ---------------------------------------------------------------------

    function test_pays_the_signed_amount_from_its_own_balance() public {
        PaymentVault.Permit memory permit = _permit(1, supplier, 2_500_000);
        _pay(permit);
        require(token.balanceOf(supplier) == 2_500_000, "wrong amount arrived");
        require(token.balanceOf(address(vault)) == FUNDS - 2_500_000, "wrong amount left");
        require(token.balanceOf(address(this)) == 0, "the paying wallet needed money");
        require(vault.used(permit.paymentId), "payment id not used up");
    }

    function test_a_payment_goes_out_once() public {
        PaymentVault.Permit memory permit = _permit(1, supplier, 100);
        _pay(permit);
        _refused(permit, _sign(permit), PaymentVault.PaymentAlreadyUsed.selector);
        require(token.balanceOf(supplier) == 100, "paid twice");
    }

    function test_every_field_of_the_permit_is_signed() public {
        PaymentVault.Permit memory permit = _permit(1, supplier, 100);
        bytes memory signature = _sign(permit);
        bytes4 wrong = PaymentVault.InvalidSignature.selector;

        permit.recipient = otherSupplier;
        _refused(permit, signature, wrong);
        permit = _permit(1, supplier, 101);
        _refused(permit, signature, wrong);
        permit = _permit(2, supplier, 100);
        permit.evidenceHash = _permit(1, supplier, 100).evidenceHash;
        _refused(permit, signature, wrong);
        permit = _permit(1, supplier, 100);
        permit.evidenceHash = keccak256("other evidence");
        _refused(permit, signature, wrong);
        permit = _permit(1, supplier, 100);
        permit.expiry += 1;
        _refused(permit, signature, wrong);
        permit = _permit(1, supplier, 100);
        permit.payer = stranger;
        vm.prank(stranger);
        _refused(permit, signature, wrong);
        require(token.balanceOf(address(vault)) == FUNDS, "a changed permit moved money");
    }

    /// @dev Built here from the EIP-712 text, so wallets and hardware keys show and sign the same thing.
    function test_the_signed_text_is_standard_eip712() public view {
        PaymentVault.Permit memory permit = _permit(1, supplier, 100);
        bytes32 domain = keccak256(
            abi.encode(
                keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"),
                keccak256("ArcPayables"),
                keccak256("1"),
                CHAIN_ID,
                address(vault)
            )
        );
        bytes32 content = keccak256(
            abi.encode(
                keccak256(
                    "Permit(address payer,address token,address recipient,uint256 amount,bytes32 evidenceHash,bytes32 paymentId,uint64 expiry)"
                ),
                permit
            )
        );
        require(vault.hashPermit(permit) == keccak256(abi.encodePacked(hex"1901", domain, content)), "other text");
    }

    function test_refuses_wrong_or_empty_fields_even_when_signed() public {
        PaymentVault.Permit memory permit = _permit(1, supplier, 100);
        permit.token = address(0x1234);
        _refusedSigned(permit, PaymentVault.InvalidToken.selector);
        permit = _permit(1, supplier, 100);
        permit.payer = stranger;
        _refusedSigned(permit, PaymentVault.InvalidPayer.selector);
        _refusedSigned(_permit(1, address(0), 100), PaymentVault.InvalidRecipient.selector);
        _refusedSigned(_permit(1, address(vault), 100), PaymentVault.InvalidRecipient.selector);
        _refusedSigned(_permit(1, supplier, 0), PaymentVault.InvalidPermit.selector);
        _refusedSigned(_permit(0, supplier, 100), PaymentVault.InvalidPermit.selector);
        permit = _permit(1, supplier, 100);
        permit.evidenceHash = bytes32(0);
        _refusedSigned(permit, PaymentVault.InvalidPermit.selector);
    }

    function test_a_permit_ends_at_its_expiry() public {
        PaymentVault.Permit memory permit = _permit(1, supplier, 100);
        vm.warp(permit.expiry);
        _refusedSigned(permit, PaymentVault.ExpiredPermit.selector);
        vm.warp(permit.expiry - 1);
        _pay(permit);
    }

    function test_a_permit_counts_for_one_chain_and_one_contract() public {
        PaymentVault.Permit memory permit = _permit(1, supplier, 100);
        bytes memory signature = _sign(permit);
        PaymentVault first = vault;

        vm.chainId(5_042);
        _refused(permit, signature, PaymentVault.InvalidSignature.selector);
        vm.chainId(CHAIN_ID);

        vault = _deploy();
        token.mint(address(vault), FUNDS);
        _refused(permit, signature, PaymentVault.InvalidSignature.selector);

        vault = first;
        _pay(permit);
    }

    function test_refuses_other_signers_and_malformed_signatures() public {
        PaymentVault.Permit memory permit = _permit(1, supplier, 100);
        bytes4 wrong = PaymentVault.InvalidSignature.selector;
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(0xB0B, vault.hashPermit(permit));
        _refused(permit, abi.encodePacked(r, s, v), wrong);
        (v, r, s) = vm.sign(POLICY_KEY, vault.hashPermit(permit));
        _refused(permit, abi.encodePacked(r, s), wrong);
        _refused(permit, abi.encodePacked(r, s, v, uint8(0)), wrong);
        _refused(permit, abi.encodePacked(r, s, v - 27), wrong);
        _refused(permit, "", wrong);
        // The other valid form of the same signature. Accepting both would make signatures ambiguous.
        uint256 order = 0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141;
        _refused(permit, abi.encodePacked(r, bytes32(order - uint256(s)), v == 27 ? uint8(28) : uint8(27)), wrong);
        // ecrecover answers address(0) for garbage, which must never count as a signer.
        _refused(permit, abi.encodePacked(bytes32(0), bytes32(uint256(1)), uint8(27)), wrong);
        require(!vault.used(permit.paymentId) && vault.epochSpent(_day()) == 0, "a refused permit left a trace");
    }

    // ---- what a thief can do -----------------------------------------------------------

    /// @dev This contract is the paying wallet, so everything here is what a stolen wallet could try.
    function test_the_paying_wallet_alone_cannot_move_the_money() public {
        PaymentVault.Permit memory permit = _permit(1, stranger, 100);
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(0xB0B, vault.hashPermit(permit));
        _refused(permit, abi.encodePacked(r, s, v), PaymentVault.InvalidSignature.selector);
        _fails(address(vault), abi.encodeCall(PaymentVault.withdraw, (1)), PaymentVault.NotTreasurer.selector);
        (bool pulled,) =
            address(token).call(abi.encodeCall(VaultTestUSDC.transferFrom, (address(vault), address(this), 1)));
        require(!pulled, "the wallet pulled money out");
        require(token.balanceOf(address(vault)) == FUNDS, "money left");
    }

    function test_a_stolen_permit_is_useless_to_anyone_else() public {
        PaymentVault.Permit memory permit = _permit(1, supplier, 100);
        bytes memory signature = _sign(permit);
        vm.prank(stranger);
        _refused(permit, signature, PaymentVault.InvalidPayer.selector);
    }

    /// @dev Wallet and signing key together: the limits are all that is left, so they have to hold.
    function test_with_both_keys_a_thief_gets_one_daily_budget() public {
        uint256 id = 1;
        // Many receiving addresses, so only the total can stop it.
        for (uint160 i = 0; i < 20; i++) {
            PaymentVault.Permit memory permit = _permit(id++, address(0xD000 + i), 1_000_000);
            if (i < 12) _pay(permit);
            else _refusedSigned(permit, PaymentVault.EpochCapExceeded.selector);
        }
        require(token.balanceOf(address(vault)) == FUNDS - DAY_CAP, "more than one budget left");
    }

    /// @dev Documented in the contract: the budget starts again at a fixed time.
    function test_around_the_reset_two_budgets_can_go_out_and_no_more() public {
        uint256 id = 1;
        vm.warp((uint256(_day()) + 1) * DAY - 1);
        for (uint160 i = 0; i < 3; i++) {
            _pay(_permit(id++, address(0xD000 + i), 4_000_000));
        }
        _refusedSigned(_permit(id, stranger, 1), PaymentVault.EpochCapExceeded.selector);
        vm.warp(vm.getBlockTimestamp() + 1);
        for (uint160 i = 0; i < 3; i++) {
            _pay(_permit(id++, address(0xD000 + i), 4_000_000));
        }
        vm.warp(vm.getBlockTimestamp() + DAY - 1);
        _refusedSigned(_permit(id, stranger, 1), PaymentVault.EpochCapExceeded.selector);
        require(token.balanceOf(address(vault)) == FUNDS - 2 * uint256(DAY_CAP), "more than two budgets left");
    }

    // ---- limits ------------------------------------------------------------------------

    function test_one_payment_stays_within_its_limit() public {
        _refusedSigned(_permit(1, supplier, PAYMENT_CAP + 1), PaymentVault.PerPaymentCapExceeded.selector);
        _refusedSigned(_permit(1, supplier, type(uint256).max), PaymentVault.PerPaymentCapExceeded.selector);
        _pay(_permit(1, supplier, PAYMENT_CAP));
    }

    function test_one_supplier_stays_within_its_daily_limit() public {
        _pay(_permit(1, supplier, PAYMENT_CAP));
        require(vault.remainingEpochBudget(supplier) == 3_000_000, "wrong budget for the supplier");
        _refusedSigned(_permit(2, supplier, 3_000_001), PaymentVault.RecipientEpochCapExceeded.selector);
        _pay(_permit(2, supplier, 3_000_000));
        _refusedSigned(_permit(3, supplier, 1), PaymentVault.RecipientEpochCapExceeded.selector);
        require(vault.remainingEpochBudget(supplier) == 0, "budget left for the supplier");
        require(vault.remainingEpochBudget(otherSupplier) == 4_000_000, "wrong budget for the other supplier");
        _pay(_permit(3, otherSupplier, 4_000_000));
        require(vault.recipientEpochSpent(_day(), supplier) == SUPPLIER_CAP, "supplier total is wrong");
        require(vault.epochSpent(_day()) == DAY_CAP, "daily total is wrong");
    }

    function test_the_next_day_has_a_new_budget() public {
        _pay(_permit(1, supplier, PAYMENT_CAP));
        _pay(_permit(2, supplier, 3_000_000));
        _refusedSigned(_permit(3, supplier, 1), PaymentVault.RecipientEpochCapExceeded.selector);
        vm.warp((uint256(_day()) + 1) * DAY);
        _pay(_permit(3, supplier, PAYMENT_CAP));
    }

    // ---- when the transfer fails -------------------------------------------------------

    function test_a_failed_transfer_uses_nothing_up() public {
        PaymentVault.Permit memory permit = _permit(1, supplier, 100);
        token.setAnswersFalse(true);
        _refusedSigned(permit, PaymentVault.TokenTransferFailed.selector);
        vm.prank(treasurer);
        _fails(address(vault), abi.encodeCall(PaymentVault.withdraw, (1)), PaymentVault.TokenTransferFailed.selector);
        token.setAnswersFalse(false);
        require(!vault.used(permit.paymentId), "a failed payment used its id up");
        require(vault.epochSpent(_day()) == 0, "a failed payment used budget up");
        require(vault.recipientEpochSpent(_day(), supplier) == 0, "a failed payment used the supplier's budget up");
        _pay(permit);
    }

    function test_an_empty_vault_pays_after_it_was_filled() public {
        vm.prank(treasurer);
        vault.withdraw(FUNDS);
        PaymentVault.Permit memory permit = _permit(1, supplier, 100);
        (bool success,) = address(vault).call(abi.encodeCall(PaymentVault.pay, (permit, _sign(permit))));
        require(!success && !vault.used(permit.paymentId), "an empty vault paid");
        token.mint(address(vault), 100);
        _pay(permit);
    }

    function test_the_token_cannot_call_back_into_the_same_payment() public {
        PaymentVault.Permit memory permit = _permit(1, supplier, 100);
        permit.payer = address(token);
        bytes memory signature = _sign(permit);
        token.setCallback(abi.encodeCall(PaymentVault.pay, (permit, signature)));
        vm.prank(address(token));
        vault.pay(permit, signature);
        require(!token.callbackSucceeded(), "the same permit paid inside itself");
        require(token.balanceOf(supplier) == 100, "paid twice");
    }

    // ---- stopping, starting, taking money out ------------------------------------------

    function test_the_pauser_stops_and_the_treasurer_starts() public {
        PaymentVault.Permit memory permit = _permit(1, supplier, 100);
        vm.prank(pauser);
        vault.pause();
        _refusedSigned(permit, PaymentVault.Paused.selector);
        require(!vault.used(permit.paymentId) && vault.epochSpent(_day()) == 0, "a refused payment left a trace");
        vm.prank(pauser);
        _fails(address(vault), abi.encodeCall(PaymentVault.pause, ()), PaymentVault.AlreadyPaused.selector);
        vm.prank(pauser);
        _fails(address(vault), abi.encodeCall(PaymentVault.unpause, ()), PaymentVault.NotTreasurer.selector);
        vm.prank(treasurer);
        vault.unpause();
        vm.prank(treasurer);
        _fails(address(vault), abi.encodeCall(PaymentVault.unpause, ()), PaymentVault.NotPaused.selector);
        _pay(permit);
    }

    function test_nobody_else_can_stop_start_or_withdraw() public {
        address[4] memory others = [address(this), stranger, signer, treasurer];
        for (uint256 i = 0; i < others.length; i++) {
            vm.prank(others[i]);
            _fails(address(vault), abi.encodeCall(PaymentVault.pause, ()), PaymentVault.NotPauser.selector);
        }
        vm.prank(pauser);
        vault.pause();
        others[3] = pauser;
        for (uint256 i = 0; i < others.length; i++) {
            vm.prank(others[i]);
            _fails(address(vault), abi.encodeCall(PaymentVault.unpause, ()), PaymentVault.NotTreasurer.selector);
            vm.prank(others[i]);
            _fails(address(vault), abi.encodeCall(PaymentVault.withdraw, (1)), PaymentVault.NotTreasurer.selector);
        }
        require(vault.paused() && token.balanceOf(address(vault)) == FUNDS, "someone else changed something");
    }

    function test_the_treasurer_takes_money_out_even_during_a_pause() public {
        vm.prank(pauser);
        vault.pause();
        vm.prank(treasurer);
        _fails(address(vault), abi.encodeCall(PaymentVault.withdraw, (0)), PaymentVault.InvalidAmount.selector);
        vm.prank(treasurer);
        (bool tooMuch,) = address(vault).call(abi.encodeCall(PaymentVault.withdraw, (FUNDS + 1)));
        require(!tooMuch, "more came out than was in");
        // Far above every payment limit: those are for payments.
        vm.prank(treasurer);
        vault.withdraw(FUNDS);
        require(token.balanceOf(treasurer) == FUNDS && token.balanceOf(address(vault)) == 0, "wrong amount came out");
        require(vault.epochSpent(_day()) == 0, "a withdrawal counted as a payment");
    }

    function test_does_not_take_native_transfers() public {
        (bool accepted,) = address(vault).call{value: 1}("");
        require(!accepted, "took a native transfer");
    }

    // ---- deployment --------------------------------------------------------------------

    function test_deploys_on_arc_only() public {
        uint256[4] memory foreign = [uint256(1), 5_042_001, 5_041, 42_161];
        for (uint256 i = 0; i < foreign.length; i++) {
            vm.chainId(foreign[i]);
            _deploymentRefused(token, signer, pauser, treasurer, 1, 1, 1, DAY, PaymentVault.UnsupportedChain.selector);
        }
        vm.chainId(5_042);
        _deploy();
        vm.chainId(CHAIN_ID);
        _deploy();
    }

    function test_refuses_missing_or_shared_roles() public {
        bytes4 wrong = PaymentVault.InvalidConfiguration.selector;
        _deploymentRefused(VaultTestUSDC(address(0)), signer, pauser, treasurer, 1, 1, 1, DAY, wrong);
        _deploymentRefused(token, address(0), pauser, treasurer, 1, 1, 1, DAY, wrong);
        _deploymentRefused(token, signer, address(0), treasurer, 1, 1, 1, DAY, wrong);
        _deploymentRefused(token, signer, pauser, address(0), 1, 1, 1, DAY, wrong);
        _deploymentRefused(token, signer, signer, treasurer, 1, 1, 1, DAY, wrong);
        _deploymentRefused(token, signer, pauser, signer, 1, 1, 1, DAY, wrong);
        _deploymentRefused(token, signer, pauser, pauser, 1, 1, 1, DAY, wrong);
    }

    function test_refuses_missing_or_contradictory_limits() public {
        bytes4 wrong = PaymentVault.InvalidConfiguration.selector;
        _deploymentRefused(token, signer, pauser, treasurer, 0, 10, 10, DAY, wrong);
        _deploymentRefused(token, signer, pauser, treasurer, 10, 0, 10, DAY, wrong);
        _deploymentRefused(token, signer, pauser, treasurer, 10, 10, 0, DAY, wrong);
        _deploymentRefused(token, signer, pauser, treasurer, 11, 10, 10, DAY, wrong);
        _deploymentRefused(token, signer, pauser, treasurer, 10, 10, 11, DAY, wrong);
        _deploymentRefused(token, signer, pauser, treasurer, 10, 10, 10, 0, wrong);
        _deploymentRefused(token, signer, pauser, treasurer, 10, 10, 10, 3_599, wrong);
        new PaymentVault(address(token), signer, pauser, treasurer, 10, 10, 10, 3_600);
    }

    // ---- helpers -----------------------------------------------------------------------

    function _deploy() private returns (PaymentVault) {
        return new PaymentVault(address(token), signer, pauser, treasurer, PAYMENT_CAP, DAY_CAP, SUPPLIER_CAP, DAY);
    }

    function deploy(
        address token_,
        address signer_,
        address pauser_,
        address treasurer_,
        uint96 payment,
        uint96 day,
        uint96 recipient,
        uint64 length
    ) external {
        new PaymentVault(token_, signer_, pauser_, treasurer_, payment, day, recipient, length);
    }

    function _deploymentRefused(
        VaultTestUSDC token_,
        address signer_,
        address pauser_,
        address treasurer_,
        uint96 payment,
        uint96 day,
        uint96 recipient,
        uint64 length,
        bytes4 reason
    ) private {
        _fails(
            address(this),
            abi.encodeCall(
                this.deploy, (address(token_), signer_, pauser_, treasurer_, payment, day, recipient, length)
            ),
            reason
        );
    }

    function _day() private view returns (uint64) {
        return vault.epochAt(vm.getBlockTimestamp());
    }

    function _pay(PaymentVault.Permit memory permit) private {
        vault.pay(permit, _sign(permit));
    }

    function _refusedSigned(PaymentVault.Permit memory permit, bytes4 reason) private {
        _refused(permit, _sign(permit), reason);
    }

    function _refused(PaymentVault.Permit memory permit, bytes memory signature, bytes4 reason) private {
        _fails(address(vault), abi.encodeCall(PaymentVault.pay, (permit, signature)), reason);
    }

    /// @dev The exact reason counts. A call that fails for another reason has not tested what it says.
    function _fails(address target, bytes memory data, bytes4 reason) private {
        (bool success, bytes memory answer) = target.call(data);
        require(!success, "a call that must fail went through");
        require(answer.length == 4 && bytes4(answer) == reason, "failed for another reason");
    }

    function _permit(uint256 nonce, address to, uint256 amount) private view returns (PaymentVault.Permit memory) {
        return PaymentVault.Permit({
            payer: address(this),
            token: address(token),
            recipient: to,
            amount: amount,
            evidenceHash: keccak256(abi.encode("evidence", nonce)),
            paymentId: bytes32(nonce),
            expiry: uint64(vm.getBlockTimestamp() + 300)
        });
    }

    function _sign(PaymentVault.Permit memory permit) private returns (bytes memory) {
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(POLICY_KEY, vault.hashPermit(permit));
        return abi.encodePacked(r, s, v);
    }
}
