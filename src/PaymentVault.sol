// SPDX-License-Identifier: MIT
pragma solidity ^0.8.28;

interface IERC20PaymentVault {
    function transfer(address to, uint256 amount) external returns (bool);
}

/// @notice Holds the USDC that pays suppliers, and pays it out only against a signed permit, inside limits that
///         were fixed at deployment.
/// @dev Deploy a separate instance per chain and policy signer. The EIP-712 domain includes the chain ID and this
///      contract's address, and the payer in the permit has to be the caller.
///
///      Money leaves in two ways only:
///        1. `pay`: the policy signer signed exactly this payment, the wallet named in it calls, and it fits the
///           limits. Whoever holds both keys can still pay anyone, up to the limits.
///        2. `withdraw`: the treasurer takes it out, to the treasurer's own address and nowhere else. No limit applies
///           and a pause does not stop it, so this key has to stay away from the server that pays.
///
///      The wallet that calls `pay` holds no payment money, only what it needs for gas.
///
///      The budget starts again at fixed times (every `epochLength` seconds since 1970), not a full length after the
///      last payment. Up to two budgets can therefore go out in a short time around such a moment. Choose the caps
///      with that in mind.
///
///      Nothing can be changed after deployment. Other limits or another key need a new contract: the treasurer
///      withdraws from the old one and funds the new one. A lost treasurer key cannot be replaced either.
///
///      Send money here with the ERC-20 `transfer` of USDC. There is no `receive`, so a plain native transfer is not
///      accepted. Amounts are ERC-20 USDC units (6 decimals). Arc's 18-decimal native balance is only used for gas.
contract PaymentVault {
    struct Permit {
        address payer;
        address token;
        address recipient;
        uint256 amount;
        bytes32 evidenceHash;
        bytes32 paymentId;
        uint64 expiry;
    }

    bytes32 private constant EIP712_DOMAIN_TYPEHASH =
        keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)");
    bytes32 private constant NAME_HASH = keccak256("ArcPayables");
    bytes32 private constant VERSION_HASH = keccak256("1");
    bytes32 private constant PERMIT_TYPEHASH = keccak256(
        "Permit(address payer,address token,address recipient,uint256 amount,bytes32 evidenceHash,bytes32 paymentId,uint64 expiry)"
    );
    uint256 private constant ARC_MAINNET_CHAIN_ID = 5_042;
    uint256 private constant ARC_TESTNET_CHAIN_ID = 5_042_002;
    uint256 private constant SECP256K1N_HALF = 0x7fffffffffffffffffffffffffffffff5d576e7357a4501ddfe92f46681b20a0;
    /// @dev An epoch shorter than this would reset a budget faster than it can be reviewed.
    uint64 private constant MIN_EPOCH_LENGTH = 1 hours;

    address public immutable paymentToken;
    address public immutable policySigner;
    /// @notice May stop payments and nothing else. Starting them again takes the treasurer.
    address public immutable pauser;
    /// @notice May start payments again after a pause, and take money out to its own address.
    address public immutable treasurer;
    /// @notice When true, `pay` reverts. The treasurer can still withdraw.
    bool public paused;

    /// @notice Maximum size of a single payment in USDC units.
    uint96 public immutable perPaymentCap;
    /// @notice Maximum total USDC units payable per epoch across all recipients.
    uint96 public immutable epochCap;
    /// @notice Maximum total USDC units payable per epoch to one recipient.
    uint96 public immutable recipientEpochCap;
    /// @notice Length of a budget epoch in seconds.
    uint64 public immutable epochLength;

    mapping(bytes32 paymentId => bool consumed) public used;
    /// @notice Consumed budget for an epoch, readable by an operator or an agent.
    mapping(uint64 epoch => uint256 spent) public epochSpent;
    mapping(uint64 epoch => mapping(address recipient => uint256 spent)) public recipientEpochSpent;

    error InvalidConfiguration();
    error UnsupportedChain();
    error InvalidPayer();
    error InvalidToken();
    error InvalidRecipient();
    error InvalidPermit();
    error InvalidAmount();
    error ExpiredPermit();
    error PaymentAlreadyUsed();
    error InvalidSignature();
    error PerPaymentCapExceeded();
    error EpochCapExceeded();
    error RecipientEpochCapExceeded();
    error TokenTransferFailed();
    error NotPauser();
    error NotTreasurer();
    error Paused();
    error AlreadyPaused();
    error NotPaused();

    event PaymentExecuted(
        bytes32 indexed paymentId,
        bytes32 indexed evidenceHash,
        address indexed payer,
        address recipient,
        address token,
        uint256 amount
    );
    event PaymentsPaused(address indexed pauser);
    event PaymentsResumed(address indexed treasurer);
    /// @notice The treasurer took money out. This is not a supplier payment.
    event Withdrawn(address indexed treasurer, uint256 amount);
    /// @notice Budget consumption for a settled payment, so the limit is observable off-chain.
    event BudgetConsumed(
        bytes32 indexed paymentId, uint64 indexed epoch, uint256 epochSpent, uint256 recipientEpochSpent
    );

    constructor(
        address token,
        address signer,
        address pauser_,
        address treasurer_,
        uint96 perPaymentCap_,
        uint96 epochCap_,
        uint96 recipientEpochCap_,
        uint64 epochLength_
    ) {
        // Arc only. A permit is still bound to one chain: the EIP-712 domain includes chainid and
        // this contract's address, so a testnet permit can never settle on mainnet.
        if (block.chainid != ARC_MAINNET_CHAIN_ID && block.chainid != ARC_TESTNET_CHAIN_ID) revert UnsupportedChain();
        if (token == address(0) || signer == address(0) || pauser_ == address(0) || treasurer_ == address(0)) {
            revert InvalidConfiguration();
        }
        // One key with two of these roles would undo the separation between them.
        if (signer == pauser_ || signer == treasurer_ || pauser_ == treasurer_) revert InvalidConfiguration();
        // A zero never means "no limit" here. The limits are what is left when the server is taken over.
        if (perPaymentCap_ == 0 || recipientEpochCap_ == 0 || epochLength_ < MIN_EPOCH_LENGTH) {
            revert InvalidConfiguration();
        }
        if (perPaymentCap_ > epochCap_ || recipientEpochCap_ > epochCap_) revert InvalidConfiguration();
        paymentToken = token;
        policySigner = signer;
        pauser = pauser_;
        treasurer = treasurer_;
        perPaymentCap = perPaymentCap_;
        epochCap = epochCap_;
        recipientEpochCap = recipientEpochCap_;
        epochLength = epochLength_;
    }

    function domainSeparator() public view returns (bytes32) {
        return keccak256(abi.encode(EIP712_DOMAIN_TYPEHASH, NAME_HASH, VERSION_HASH, block.chainid, address(this)));
    }

    function hashPermit(Permit calldata permit) public view returns (bytes32) {
        bytes32 structHash = keccak256(
            abi.encode(
                PERMIT_TYPEHASH,
                permit.payer,
                permit.token,
                permit.recipient,
                permit.amount,
                permit.evidenceHash,
                permit.paymentId,
                permit.expiry
            )
        );
        return keccak256(abi.encodePacked("\x19\x01", domainSeparator(), structHash));
    }

    /// @notice The epoch a timestamp falls in.
    function epochAt(uint256 timestamp) public view returns (uint64) {
        // Casting to 'uint64' is safe because a Unix timestamp divided by at least
        // MIN_EPOCH_LENGTH seconds stays far below 2**64 for any reachable block time.
        // forge-lint: disable-next-line(unsafe-typecast)
        return uint64(timestamp / epochLength);
    }

    /// @notice Budget still available in the current epoch, given a recipient.
    /// @dev Purely informational; `pay` is the authority. It does not look at the balance.
    function remainingEpochBudget(address recipient) external view returns (uint256) {
        uint64 epoch = epochAt(block.timestamp);
        uint256 remaining = epochCap - epochSpent[epoch];
        uint256 recipientRemaining = recipientEpochCap - recipientEpochSpent[epoch][recipient];
        return recipientRemaining < remaining ? recipientRemaining : remaining;
    }

    /// @notice Stop payments. The pauser can do nothing else, so this key may be kept where it is quick to reach.
    function pause() external {
        if (msg.sender != pauser) revert NotPauser();
        if (paused) revert AlreadyPaused();
        paused = true;
        emit PaymentsPaused(msg.sender);
    }

    /// @notice Start payments again, with the same limits as before. A stolen pauser key cannot do this.
    function unpause() external {
        if (msg.sender != treasurer) revert NotTreasurer();
        if (!paused) revert NotPaused();
        paused = false;
        emit PaymentsResumed(msg.sender);
    }

    /// @notice Take money out, to the treasurer's own address. Works during a pause, because that is when it is needed.
    function withdraw(uint256 amount) external {
        if (msg.sender != treasurer) revert NotTreasurer();
        if (amount == 0) revert InvalidAmount();
        emit Withdrawn(msg.sender, amount);
        _transferExact(msg.sender, amount);
    }

    function pay(Permit calldata permit, bytes calldata signature) external {
        if (paused) revert Paused();
        if (permit.payer != msg.sender) revert InvalidPayer();
        if (permit.token != paymentToken) revert InvalidToken();
        // Paying itself would use up budget and look like a paid bill, although no money moved.
        if (permit.recipient == address(0) || permit.recipient == address(this)) revert InvalidRecipient();
        if (permit.amount == 0 || permit.paymentId == bytes32(0) || permit.evidenceHash == bytes32(0)) {
            revert InvalidPermit();
        }
        // The expiry is a policy bound, not a source of randomness; a few seconds of
        // validator drift on an already-expired permit only makes payment fail closed.
        // forge-lint: disable-next-line(block-timestamp)
        if (block.timestamp >= permit.expiry) revert ExpiredPermit();
        if (used[permit.paymentId]) revert PaymentAlreadyUsed();
        if (_recover(hashPermit(permit), signature) != policySigner) revert InvalidSignature();

        // Budget accounting happens only after the authorization is proven, so an unsigned
        // permit can never consume another payment's budget. A later revert (including a
        // failed transfer) rolls all of this back, so a budget is never spent unsettled.
        if (permit.amount > perPaymentCap) revert PerPaymentCapExceeded();
        uint64 epoch = epochAt(block.timestamp);
        uint256 epochTotal = epochSpent[epoch] + permit.amount;
        uint256 recipientTotal = recipientEpochSpent[epoch][permit.recipient] + permit.amount;
        if (epochTotal > epochCap) revert EpochCapExceeded();
        if (recipientTotal > recipientEpochCap) revert RecipientEpochCapExceeded();
        epochSpent[epoch] = epochTotal;
        recipientEpochSpent[epoch][permit.recipient] = recipientTotal;

        // Every effect is written before the only external interaction.
        used[permit.paymentId] = true;
        _transferExact(permit.recipient, permit.amount);
        emit PaymentExecuted(
            permit.paymentId, permit.evidenceHash, permit.payer, permit.recipient, permit.token, permit.amount
        );
        emit BudgetConsumed(permit.paymentId, epoch, epochTotal, recipientTotal);
    }

    /// @dev Sends from this contract's own balance. It never pulls from anyone, so nobody has to approve it.
    function _transferExact(address recipient, uint256 amount) private {
        if (!IERC20PaymentVault(paymentToken).transfer(recipient, amount)) revert TokenTransferFailed();
    }

    function _recover(bytes32 digest, bytes calldata signature) private pure returns (address recovered) {
        if (signature.length != 65) revert InvalidSignature();
        bytes32 r;
        bytes32 s;
        uint8 v;
        assembly ("memory-safe") {
            r := calldataload(signature.offset)
            s := calldataload(add(signature.offset, 32))
            v := byte(0, calldataload(add(signature.offset, 64)))
        }
        if (uint256(s) > SECP256K1N_HALF || (v != 27 && v != 28)) revert InvalidSignature();
        recovered = ecrecover(digest, v, r, s);
        if (recovered == address(0)) revert InvalidSignature();
    }
}
