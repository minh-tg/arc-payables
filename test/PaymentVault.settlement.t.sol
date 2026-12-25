// SPDX-License-Identifier: MIT
pragma solidity ^0.8.28;

import {PaymentVault} from "../src/PaymentVault.sol";
import {VaultTestUSDC, VmVaultTest} from "./PaymentVault.t.sol";

interface VmSettlementTest is VmVaultTest {
    function etch(address target, bytes calldata code) external;
    function expectEmit(bool topic1, bool topic2, bool topic3, bool data, address emitter) external;
}

/// @notice What one payment does to the supplier, the contract and the budgets, against numbers kept by the test.
contract PaymentVaultSettlementTest {
    VmSettlementTest private constant vm = VmSettlementTest(address(uint160(uint256(keccak256("hevm cheat code")))));
    uint256 private constant TEST_KEY = 0xA11CE;
    address private constant PAYER = 0x1111111111111111111111111111111111111111;
    address private constant SUPPLIER = 0x2222222222222222222222222222222222222222;
    VaultTestUSDC private constant TOKEN = VaultTestUSDC(0x3600000000000000000000000000000000000000);
    PaymentVault private constant VAULT = PaymentVault(0x5555555555555555555555555555555555555555);
    uint256 private constant START = 1_800_000_000;

    event PaymentExecuted(
        bytes32 indexed paymentId,
        bytes32 indexed evidenceHash,
        address indexed payer,
        address recipient,
        address token,
        uint256 amount
    );
    event BudgetConsumed(bytes32 indexed paymentId, uint64 indexed epoch, uint256 total, uint256 recipientTotal);

    function setUp() public {
        vm.chainId(5_042_002);
        vm.warp(START);
        // Fixed addresses keep the external typed signature independent of Foundry's deployment nonce.
        vm.etch(address(TOKEN), type(VaultTestUSDC).runtimeCode);
        PaymentVault template =
            new PaymentVault(address(TOKEN), vm.addr(TEST_KEY), address(10), address(11), 2e6, 8e6, 4e6, 3600);
        vm.etch(address(VAULT), address(template).code);
        TOKEN.mint(address(VAULT), 16e6);
    }

    function test_a_permit_signed_outside_solidity_pays_and_names_the_payment_in_both_events() public {
        PaymentVault.Permit memory permit = PaymentVault.Permit(
            PAYER,
            address(TOKEN),
            SUPPLIER,
            1_234_567,
            hex"3333333333333333333333333333333333333333333333333333333333333333",
            hex"4444444444444444444444444444444444444444444444444444444444444444",
            1_800_000_001
        );
        // Made with EIP712PermitSigner in security.py and TEST_KEY.
        bytes memory signature =
            hex"aa34b06d1389664082165a8889467fcce6318f8e8735102d606fa2c6cfcf75096711e4143723e01d476312e5472552f6fe195a663a6fcf24f27b330c216e82cc1c";
        // Hash of what encode_permit_call in evm.py returns for this permit.
        require(
            keccak256(abi.encodeCall(PaymentVault.pay, (permit, signature)))
                == 0x24e870ee1fdd0e59dea41a6534d2c131a54cb83621d56d1e2c8c604e9a898d05,
            "calldata mismatch"
        );
        vm.expectEmit(true, true, true, true, address(VAULT));
        emit PaymentExecuted(permit.paymentId, permit.evidenceHash, PAYER, SUPPLIER, address(TOKEN), 1_234_567);
        vm.expectEmit(true, true, false, true, address(VAULT));
        emit BudgetConsumed(permit.paymentId, 500_000, 1_234_567, 1_234_567);
        vm.prank(PAYER);
        VAULT.pay(permit, signature);
        require(TOKEN.balanceOf(SUPPLIER) == 1_234_567, "supplier credit");
        require(TOKEN.balanceOf(address(VAULT)) == 16e6 - 1_234_567, "vault debit");
        require(VAULT.used(permit.paymentId), "missing settlement");
    }

    function testFuzz_every_payment_reaches_its_supplier_and_its_budget(uint96[8] memory seeds) public {
        uint256[2] memory balances;
        uint256 total;
        for (uint256 period = 0; period < 2; period++) {
            vm.warp(START + period * 3600);
            uint256[2] memory spent;
            uint256 epochTotal;
            for (uint256 i = 0; i < 4; i++) {
                uint256 index = period * 4 + i;
                uint256 amount = 1 + seeds[index] % 2_000_000;
                uint256 supplier = i % 2;
                address recipient = supplier == 0 ? SUPPLIER : address(12);
                bytes32 id = bytes32(index + 1);
                PaymentVault.Permit memory permit = PaymentVault.Permit(
                    PAYER, address(TOKEN), recipient, amount, keccak256(abi.encode(id)), id, 1_800_007_200
                );
                (uint8 v, bytes32 r, bytes32 s) = vm.sign(TEST_KEY, VAULT.hashPermit(permit));
                vm.prank(PAYER);
                VAULT.pay(permit, abi.encodePacked(r, s, v));
                balances[supplier] += amount;
                spent[supplier] += amount;
                total += amount;
                epochTotal += amount;
                uint64 epoch = period == 0 ? 500_000 : 500_001;
                require(TOKEN.balanceOf(recipient) == balances[supplier], "supplier balance");
                require(TOKEN.balanceOf(address(VAULT)) == 16e6 - total, "vault balance");
                require(VAULT.recipientEpochSpent(epoch, recipient) == spent[supplier], "recipient budget");
                require(VAULT.epochSpent(epoch) == epochTotal, "global budget");
                require(VAULT.used(id), "missing payment");
            }
        }
    }
}
