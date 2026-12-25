// SPDX-License-Identifier: MIT
pragma solidity ^0.8.28;

import {PaymentVault} from "../src/PaymentVault.sol";

interface VmDeploy {
    function envUint(string calldata name) external returns (uint256);
    function envAddress(string calldata name) external returns (address);
    function envOr(string calldata name, address defaultValue) external returns (address);
    function addr(uint256 privateKey) external returns (address);
    function startBroadcast(uint256 privateKey) external;
    function stopBroadcast() external;
}

/// @notice Deploys the contract that holds the payment money. It starts empty.
/// @dev Every limit has to be named, there are no defaults. The contract checks them again itself.
contract DeployPaymentVault {
    VmDeploy private constant vm = VmDeploy(address(uint160(uint256(keccak256("hevm cheat code")))));
    uint256 private constant ARC_MAINNET_CHAIN_ID = 5_042;
    uint256 private constant ARC_TESTNET_CHAIN_ID = 5_042_002;
    /// @dev The USDC ERC-20 interface has the same address on Arc mainnet and testnet.
    address private constant ARC_USDC = 0x3600000000000000000000000000000000000000;

    function run() external returns (PaymentVault vault) {
        // `block.chainid` rather than a cheatcode: the EVM answers this itself, and the contract's
        // Arc-only guarantee must not depend on which forge build is running the script.
        require(
            block.chainid == ARC_MAINNET_CHAIN_ID || block.chainid == ARC_TESTNET_CHAIN_ID,
            "Arc mainnet or testnet only"
        );

        // Amounts are ERC-20 USDC units (6 decimals); the epoch length is in seconds.
        uint256 perPaymentCap = vm.envUint("PAYMENT_VAULT_PER_PAYMENT_CAP");
        uint256 epochCap = vm.envUint("PAYMENT_VAULT_EPOCH_CAP");
        uint256 recipientEpochCap = vm.envUint("PAYMENT_VAULT_RECIPIENT_EPOCH_CAP");
        uint256 epochLength = vm.envUint("PAYMENT_VAULT_EPOCH_LENGTH_SECONDS");

        require(perPaymentCap > 0, "PAYMENT_VAULT_PER_PAYMENT_CAP must be a stated budget");
        require(epochCap >= perPaymentCap, "epoch cap must cover at least one payment");
        require(recipientEpochCap > 0, "PAYMENT_VAULT_RECIPIENT_EPOCH_CAP must be a stated budget");
        require(recipientEpochCap <= epochCap, "recipient cap cannot exceed the epoch cap");
        require(epochLength >= 3600, "epoch must be at least an hour");
        require(epochLength <= type(uint64).max, "epoch length exceeds uint64");
        require(perPaymentCap <= type(uint96).max, "per-payment cap exceeds uint96");
        require(epochCap <= type(uint96).max, "epoch cap exceeds uint96");
        require(recipientEpochCap <= type(uint96).max, "recipient cap exceeds uint96");

        uint256 deployerKey = vm.envUint("DEPLOYER_PRIVATE_KEY");
        // The policy signer can be named by address, so a key held on a hardware token never has to
        // be exported to deploy the contract that trusts it. A raw key is the fallback for testnet.
        address policySigner = vm.envOr("PERMIT_SIGNING_ADDRESS", address(0));
        if (policySigner == address(0)) {
            policySigner = vm.addr(vm.envUint("PERMIT_SIGNING_PRIVATE_KEY"));
        }
        // Separation of duties: the key that pays for deployment must not also be the key
        // whose signature authorizes payments.
        require(vm.addr(deployerKey) != policySigner, "deployer and policy signer must differ");

        // The pauser can only stop payments.
        address pauser = vm.envAddress("PAYMENT_VAULT_PAUSER");
        require(pauser != address(0), "PAYMENT_VAULT_PAUSER must be an address");
        require(pauser != policySigner, "the pauser and the policy signer must differ");

        // The treasurer can take all the money out, so its key must not be on the server, and the wallet that sends
        // the payments must not be the treasurer: that would put the money back within reach of a stolen wallet.
        address treasurer = vm.envAddress("PAYMENT_VAULT_TREASURER");
        address wallet = vm.envAddress("PAYMENT_VAULT_PAYING_WALLET");
        require(treasurer != address(0), "PAYMENT_VAULT_TREASURER must be an address");
        require(wallet != address(0), "PAYMENT_VAULT_PAYING_WALLET must be an address");
        require(treasurer != policySigner, "the treasurer and the policy signer must differ");
        require(treasurer != pauser, "the treasurer and the pauser must differ");
        require(treasurer != wallet, "the treasurer and the paying wallet must differ");
        // Its private key is in the environment of the machine that runs this script.
        require(treasurer != vm.addr(deployerKey), "the treasurer and the deployer must differ");
        // The contract cannot check this one, it does not know the wallet. One stolen key would sign and send.
        require(wallet != policySigner, "the paying wallet and the policy signer must differ");
        require(wallet != pauser, "the paying wallet and the pauser must differ");

        vm.startBroadcast(deployerKey);
        vault = new PaymentVault(
            ARC_USDC,
            policySigner,
            pauser,
            treasurer,
            uint96(perPaymentCap),
            uint96(epochCap),
            uint96(recipientEpochCap),
            uint64(epochLength)
        );
        vm.stopBroadcast();
    }
}
