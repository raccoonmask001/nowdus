// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

interface IERC20 {
    function balanceOf(address) external view returns (uint256);
    function transfer(address to, uint256 value) external returns (bool);
    function transferFrom(address from, address to, uint256 value) external returns (bool);
}

/// EIP-3009, as USDC has it: a transfer the holder signs, that only `to` may carry out.
interface IERC3009 {
    function receiveWithAuthorization(
        address from,
        address to,
        uint256 value,
        uint256 validAfter,
        uint256 validBefore,
        bytes32 nonce,
        uint8 v,
        bytes32 r,
        bytes32 s
    ) external;
}

/// Hash lock on an outside EVM chain (Base, Ethereum, Arbitrum, ...) for any ERC-20 token, or
/// the chain's native coin (token = address(0)). No attester, and no bonds.
///
/// A payer locks coins for a payee under a hash of two secrets, one from each side of the trade:
/// `hashlock = hashOf(fillerSecret, customerSecret)`. Anyone who shows both before the deadline
/// pays the payee, minus the fee, which is kept for the treasury. After the deadline, if nobody
/// did, anyone can send the coins back to the payer. The other side of the trade is locked on
/// Bittensor under the same hash (HashPayIn), so the secrets shown on one chain settle the other.
///
/// A customer can lock without sending a transaction: it signs an EIP-3009 authorization whose
/// nonce names the lock (`lockNonce`), and anyone, usually the filler, sends it with
/// `lockWithAuthorization`, paying the gas. The lock is then the customer's, exactly as signed.
///
/// Locked coins can only ever go to the payee or back to the payer, and fees only to the
/// treasury. No owner, no admin, no upgrade path; settings are fixed at deployment. A lock must
/// receive exactly its amount, so tokens that take a fee on transfer or rebase are refused.
contract HashEscrow {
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
    event Claimed(
        bytes32 indexed id, address indexed payee, uint128 toPayee, uint128 fee, bytes32 fillerSecret,
        bytes32 customerSecret
    );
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

    /// The hash a lock is opened with: keccak256(keccak256(fillerSecret) ‖ keccak256(customerSecret)).
    /// Each side shares only the hash of its own secret, so either can compute it.
    function hashOf(bytes32 fillerSecret, bytes32 customerSecret) public pure returns (bytes32) {
        return keccak256(abi.encodePacked(keccak256(abi.encodePacked(fillerSecret)),
            keccak256(abi.encodePacked(customerSecret))));
    }

    /// The EIP-3009 nonce a payer signs to authorize the lock (hashlock, payee, deadline).
    function lockNonce(bytes32 hashlock, address payee, uint64 deadline) public pure returns (bytes32) {
        return keccak256(abi.encode(hashlock, payee, deadline));
    }

    /// Locks `amount` of `token` (approve this contract first), or of the native coin sent with
    /// the call, for `payee` until `deadline`. The id is keccak256(abi.encode(payer, hashlock)).
    function lock(address token, bytes32 hashlock, address payee, uint128 amount, uint64 deadline)
        external
        payable
        returns (bytes32 id)
    {
        if (msg.value != (token == address(0) ? amount : 0)) revert BadLock();
        id = _store(msg.sender, token, hashlock, payee, amount, deadline);
        if (token != address(0)) {
            _pull(token, amount, abi.encodeCall(IERC20.transferFrom, (msg.sender, address(this), amount)));
        }
    }

    /// Locks `amount` of `token` from `payer`, who signed an EIP-3009 ReceiveWithAuthorization to this
    /// contract, valid from 0 until `validBefore`, with nonce `lockNonce(hashlock, payee, deadline)`.
    /// Anyone may send it; the lock is the payer's, exactly as it signed, and nothing else can be
    /// done with the signature.
    function lockWithAuthorization(
        address token,
        address payer,
        bytes32 hashlock,
        address payee,
        uint128 amount,
        uint64 deadline,
        uint256 validBefore,
        uint8 v,
        bytes32 r,
        bytes32 s
    ) external returns (bytes32 id) {
        if (token == address(0)) revert BadLock();
        id = _store(payer, token, hashlock, payee, amount, deadline);
        bytes32 nonce = lockNonce(hashlock, payee, deadline);
        _pull(token, amount, abi.encodeCall(IERC3009.receiveWithAuthorization,
            (payer, address(this), amount, 0, validBefore, nonce, v, r, s)));
    }

    /// Pays the payee (minus the fee) when the two secrets match the hash, before the deadline.
    /// Anyone may send it; only the payee is paid. Both secrets are published in the event.
    function claim(bytes32 id, bytes32 fillerSecret, bytes32 customerSecret) external {
        Lock storage l = _open(id);
        if (block.timestamp > l.deadline) revert DeadlinePassed();
        if (hashOf(fillerSecret, customerSecret) != l.hashlock) revert WrongSecret();
        l.claimedAt = uint64(block.timestamp);
        uint128 fee = uint128(uint256(l.amount) * feeBps / 10_000);
        fees[l.token] += fee;
        _send(l.token, l.payee, l.amount - fee);
        emit Claimed(id, l.payee, l.amount - fee, fee, fillerSecret, customerSecret);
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

    function _store(address payer, address token, bytes32 hashlock, address payee, uint128 amount, uint64 deadline)
        private
        returns (bytes32 id)
    {
        if (payee == address(0) || amount == 0 || deadline <= block.timestamp || locking) revert BadLock();
        id = keccak256(abi.encode(payer, hashlock));
        if (locks[id].payer != address(0)) revert IdTaken();
        locks[id] = Lock(payer, deadline, false, payee, uint64(block.timestamp), token, 0, amount, hashlock);
        emit Locked(id, payer, payee, token, amount, deadline, hashlock);
    }

    /// Makes the token call that brings `amount` in, and checks exactly that much arrived. The
    /// balance read first fails if the token has no code.
    function _pull(address token, uint128 amount, bytes memory data) private {
        locking = true;
        uint256 before = IERC20(token).balanceOf(address(this));
        _call(token, data);
        if (IERC20(token).balanceOf(address(this)) - before != amount) revert BadLock();
        locking = false;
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

    /// A token call that must succeed and return true or nothing (as USDT does).
    function _call(address token, bytes memory data) private {
        (bool ok, bytes memory ret) = token.call(data);
        if (!ok || (ret.length != 0 && !abi.decode(ret, (bool)))) revert TransferFailed();
    }
}
