// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {HashBond} from "./HashBond.sol";

interface IERC20 {
    function balanceOf(address) external view returns (uint256);
    function transfer(address to, uint256 value) external returns (bool);
    function transferFrom(address from, address to, uint256 value) external returns (bool);
}

/// Hash lock on an outside EVM chain (Base, Ethereum, Arbitrum, ...) for any ERC-20 token, or
/// the chain's native coin (token = address(0)). No attester.
///
/// A payer locks coins for a payee under `hashlock = keccak256(secret)`. Anyone who shows the
/// secret before the deadline pays the payee, minus the fee, which is kept for the treasury.
/// After the deadline, if nobody did, anyone can send the coins back to the payer. The other
/// side of the trade is locked on Bittensor under the same hash (HashPayIn), so the secret
/// revealed on one chain settles the other.
///
/// Locked coins can only ever go to the payee or back to the payer, and fees only to the
/// treasury. No owner, no admin, no upgrade path; settings are fixed at deployment. A lock must
/// receive exactly its amount, so tokens that take a fee on transfer or rebase are refused.
/// Bonds (HashBond) are in the native coin; a lock's terms for a bond are its token and payee.
contract HashEscrow is HashBond {
    struct Lock {
        address payer;
        uint64 deadline;
        bool settled;
        address payee;
        uint64 lockedAt;
        address token;
        uint64 claimedAt;
        uint128 amount;
        bytes32 hashlock;
    }

    address public immutable treasury;
    uint16 public immutable feeBps;
    mapping(bytes32 => Lock) public locks;
    /// Fees held for the treasury, per token. Kept apart so that no claim depends on the treasury.
    mapping(address => uint256) public fees;
    /// Set while a lock calls its token: a token cannot make another lock inside that call, which
    /// would count one deposit for both.
    bool private locking;

    event Locked(
        bytes32 indexed id, address indexed payer, address indexed payee, address token, uint128 amount,
        uint64 deadline, bytes32 hashlock
    );
    event Claimed(bytes32 indexed id, address indexed payee, uint128 toPayee, uint128 fee, bytes32 secret);
    event Refunded(bytes32 indexed id, address indexed payer, uint128 amount);

    error FeeTooHigh();
    error NoTreasury();
    error BadLock();
    error IdTaken();
    error WrongState();
    error DeadlinePassed();
    error DeadlineNotPassed();
    error WrongSecret();
    error TransferFailed();

    constructor(address treasury_, uint16 feeBps_) {
        if (feeBps_ > 1_000) revert FeeTooHigh();
        if (treasury_ == address(0)) revert NoTreasury();
        treasury = treasury_;
        feeBps = feeBps_;
    }

    /// Locks `amount` of `token` (approve this contract first), or of the native coin sent with
    /// the call, for `payee` until `deadline`. The id is keccak256(abi.encode(payer, hashlock)).
    function lock(address token, bytes32 hashlock, address payee, uint128 amount, uint64 deadline)
        external
        payable
        returns (bytes32 id)
    {
        if (payee == address(0) || amount == 0 || deadline <= block.timestamp || locking) revert BadLock();
        if (msg.value != (token == address(0) ? amount : 0)) revert BadLock();
        id = keccak256(abi.encode(msg.sender, hashlock));
        if (locks[id].payer != address(0)) revert IdTaken();
        locks[id] = Lock(msg.sender, deadline, false, payee, uint64(block.timestamp), token, 0, amount, hashlock);
        if (token != address(0)) {
            locking = true;
            uint256 before = IERC20(token).balanceOf(address(this));
            _call(token, abi.encodeCall(IERC20.transferFrom, (msg.sender, address(this), amount)));
            if (IERC20(token).balanceOf(address(this)) - before != amount) revert BadLock();
            locking = false;
        }
        emit Locked(id, msg.sender, payee, token, amount, deadline, hashlock);
    }

    /// Pays the payee (minus the fee) when `secret` matches the hash, before the deadline.
    /// Anyone may send it; only the payee is paid. The secret is published in the event.
    function claim(bytes32 id, bytes32 secret) external {
        Lock storage l = _open(id);
        if (block.timestamp > l.deadline) revert DeadlinePassed();
        if (keccak256(abi.encodePacked(secret)) != l.hashlock) revert WrongSecret();
        l.claimedAt = uint64(block.timestamp);
        uint128 fee = uint128(uint256(l.amount) * feeBps / 10_000);
        fees[l.token] += fee;
        _send(l.token, l.payee, l.amount - fee);
        emit Claimed(id, l.payee, l.amount - fee, fee, secret);
    }

    /// After the deadline, returns the coins to the payer. Anyone may send it.
    function refund(bytes32 id) external {
        Lock storage l = _open(id);
        if (block.timestamp <= l.deadline) revert DeadlineNotPassed();
        _send(l.token, l.payer, l.amount);
        emit Refunded(id, l.payer, l.amount);
    }

    /// Sends the fees held in `token` to the treasury. Anyone may send it.
    function sendFees(address token) external {
        uint256 amount = fees[token];
        fees[token] = 0;
        _send(token, treasury, amount);
    }

    function _lockFacts(bytes32 id) internal view override returns (address, bytes32, uint256, uint256, uint256, uint256) {
        Lock storage l = locks[id];
        return (l.payer, keccak256(abi.encode(l.token, l.payee)), l.amount, l.lockedAt, l.deadline, l.claimedAt);
    }

    function _payNative(address to, uint256 amount) internal override {
        _send(address(0), to, amount);
    }

    /// An unsettled lock, marked settled: each lock pays out once.
    function _open(bytes32 id) private returns (Lock storage l) {
        l = locks[id];
        if (l.payer == address(0) || l.settled) revert WrongState();
        l.settled = true;
    }

    function _send(address token, address to, uint256 amount) private {
        if (token != address(0)) return _call(token, abi.encodeCall(IERC20.transfer, (to, amount)));
        (bool ok,) = to.call{value: amount}("");
        if (!ok) revert TransferFailed();
    }

    /// A token call that must succeed and return true or nothing (as USDT does). `lock` reads the
    /// token's balance first, which fails if the token has no code.
    function _call(address token, bytes memory data) private {
        (bool ok, bytes memory ret) = token.call(data);
        if (!ok || (ret.length != 0 && !abi.decode(ret, (bool)))) revert TransferFailed();
    }
}
