// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

interface IERC20 {
    function transfer(address to, uint256 value) external returns (bool);
    function transferFrom(address from, address to, uint256 value) external returns (bool);
}

/// USDC hash lock on the outside chain (Base; anvil in the prototype). No attester.
///
/// A payer locks USDC for a payee under `hashlock = keccak256(secret)`. Anyone who shows the
/// secret before the deadline pays the payee (minus the fee, which goes to the treasury). After
/// the deadline, if nobody did, anyone can send the USDC back to the payer. The other side of
/// the trade is locked on Bittensor under the same hash (HashPayIn), so the secret revealed on
/// one chain settles the other.
///
/// Locked USDC can only ever go to the payee or back to the payer. The contract has no owner,
/// no admin, no upgrade path and no other way to move funds; its settings are fixed at
/// deployment.
contract HashEscrow {
    uint256 private constant BPS = 10_000;

    struct Lock {
        address payer;
        uint64 deadline;
        bool settled;
        address payee;
        uint128 amount;
        bytes32 hashlock;
    }

    IERC20 public immutable usdc;
    /// Receives only the fee on each claim.
    address public immutable treasury;
    uint16 public immutable feeBps;

    mapping(bytes32 => Lock) public locks;

    event Locked(
        bytes32 indexed id,
        address indexed payer,
        address indexed payee,
        uint128 amount,
        uint64 deadline,
        bytes32 hashlock
    );
    event Claimed(bytes32 indexed id, address indexed payee, uint128 toPayee, uint128 fee, bytes32 secret);
    event Refunded(bytes32 indexed id, address indexed payer, uint128 amount);

    error FeeTooHigh();
    error BadLock();
    error IdTaken();
    error NotLocked();
    error AlreadySettled();
    error DeadlinePassed();
    error DeadlineNotPassed();
    error WrongSecret();
    error TokenTransferFailed();

    constructor(IERC20 usdc_, address treasury_, uint16 feeBps_) {
        if (feeBps_ > 1_000) revert FeeTooHigh();
        usdc = usdc_;
        treasury = treasury_;
        feeBps = feeBps_;
    }

    /// A lock's id: one lock per payer and hash, so nobody else can take a payer's id.
    function lockId(address payer, bytes32 hashlock) public pure returns (bytes32) {
        return keccak256(abi.encode(payer, hashlock));
    }

    /// Locks `amount` USDC (approve this contract first) for `payee` until `deadline`.
    function lock(bytes32 hashlock, address payee, uint128 amount, uint64 deadline) external returns (bytes32 id) {
        if (payee == address(0) || amount == 0 || deadline <= block.timestamp) revert BadLock();
        id = lockId(msg.sender, hashlock);
        if (locks[id].payer != address(0)) revert IdTaken();
        locks[id] = Lock(msg.sender, deadline, false, payee, amount, hashlock);
        if (!usdc.transferFrom(msg.sender, address(this), amount)) revert TokenTransferFailed();
        emit Locked(id, msg.sender, payee, amount, deadline, hashlock);
    }

    /// Pays the payee (minus the fee) when `secret` matches the hash, before the deadline.
    /// Anyone may send it; only the payee is paid. The secret is published in the event.
    function claim(bytes32 id, bytes32 secret) external {
        Lock storage l = locks[id];
        if (l.payer == address(0)) revert NotLocked();
        if (l.settled) revert AlreadySettled();
        if (block.timestamp > l.deadline) revert DeadlinePassed();
        if (keccak256(abi.encodePacked(secret)) != l.hashlock) revert WrongSecret();

        l.settled = true;
        uint128 fee = uint128(uint256(l.amount) * feeBps / BPS);
        uint128 toPayee = l.amount - fee;
        _send(l.payee, toPayee);
        if (fee > 0) _send(treasury, fee);
        emit Claimed(id, l.payee, toPayee, fee, secret);
    }

    /// After the deadline, returns unclaimed USDC to the payer. Anyone may send it.
    function refund(bytes32 id) external {
        Lock storage l = locks[id];
        if (l.payer == address(0)) revert NotLocked();
        if (l.settled) revert AlreadySettled();
        if (block.timestamp <= l.deadline) revert DeadlineNotPassed();
        l.settled = true;
        _send(l.payer, l.amount);
        emit Refunded(id, l.payer, l.amount);
    }

    function _send(address to, uint256 amount) private {
        if (!usdc.transfer(to, amount)) revert TokenTransferFailed();
    }
}
