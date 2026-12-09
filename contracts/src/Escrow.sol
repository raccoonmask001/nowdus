// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

interface IERC20 {
    function transfer(address to, uint256 value) external returns (bool);
    function transferFrom(address from, address to, uint256 value) external returns (bool);
}

/// USDC escrow on the outside chain (Base; anvil in the prototype).
///
/// A payer locks USDC for a payee, for one delivery on the Bittensor chain described by
/// `terms` (a hash the gateway and the validator both compute). The payee claims once the
/// delivery is proven; after the deadline the payer can take the USDC back. A filler that
/// does not deliver can never take the buyer's USDC.
///
/// PLACEHOLDER: in this prototype a delivery is proven by a signature from one test
/// validator key (`attester`). In production this is replaced by an existing cross-chain
/// messaging layer. This contract is not a bridge design.
contract Escrow {
    uint256 private constant BPS = 10_000;
    // secp256k1n / 2: signatures with a higher s are rejected (no malleable duplicates).
    uint256 private constant HALF_N = 0x7FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF5D576E7357A4501DDFE92F46681B20A0;

    struct Lock {
        address payer;
        uint64 deadline;
        bool settled;
        address payee;
        uint128 amount;
        bytes32 terms;
    }

    IERC20 public immutable usdc;
    /// PLACEHOLDER test validator key; see the contract comment.
    address public immutable attester;
    address public immutable treasury;
    uint16 public immutable feeBps;

    mapping(bytes32 => Lock) public locks;

    event Locked(
        bytes32 indexed id, address indexed payer, address indexed payee, uint128 amount, uint64 deadline,
        bytes32 terms
    );
    event Claimed(bytes32 indexed id, address indexed payee, uint128 toPayee, uint128 fee);
    event Refunded(bytes32 indexed id, address indexed payer, uint128 amount);

    error FeeTooHigh();
    error BadLock();
    error IdTaken();
    error NotLocked();
    error AlreadySettled();
    error DeadlinePassed();
    error DeadlineNotPassed();
    error BadSignature();
    error TokenTransferFailed();

    constructor(IERC20 usdc_, address attester_, address treasury_, uint16 feeBps_) {
        if (feeBps_ > 1_000) revert FeeTooHigh();
        usdc = usdc_;
        attester = attester_;
        treasury = treasury_;
        feeBps = feeBps_;
    }

    /// Locks `amount` USDC (approve this contract first) for `payee` until `deadline`.
    function lock(bytes32 id, address payee, uint128 amount, uint64 deadline, bytes32 terms) external {
        if (payee == address(0) || amount == 0 || deadline <= block.timestamp) revert BadLock();
        if (locks[id].payer != address(0)) revert IdTaken();
        locks[id] = Lock(msg.sender, deadline, false, payee, amount, terms);
        if (!usdc.transferFrom(msg.sender, address(this), amount)) revert TokenTransferFailed();
        emit Locked(id, msg.sender, payee, amount, deadline, terms);
    }

    /// What the attester signs (EIP-191 personal message over this hash) for lock `id`.
    function digest(bytes32 id) public view returns (bytes32) {
        Lock storage l = locks[id];
        return keccak256(abi.encode("nowdus.delivered.v1", block.chainid, address(this), id, l.payee, l.amount, l.terms));
    }

    /// Pays the payee (minus the fee, which goes to the treasury) once the attester has
    /// signed that the delivery happened. Anyone may submit it; only the payee is paid.
    function claim(bytes32 id, bytes calldata signature) external {
        Lock storage l = locks[id];
        if (l.payer == address(0)) revert NotLocked();
        if (l.settled) revert AlreadySettled();
        if (block.timestamp > l.deadline) revert DeadlinePassed();
        if (_recover(_ethSigned(digest(id)), signature) != attester) revert BadSignature();

        l.settled = true;
        uint128 fee = uint128(uint256(l.amount) * feeBps / BPS);
        uint128 toPayee = l.amount - fee;
        _send(l.payee, toPayee);
        if (fee > 0) _send(treasury, fee);
        emit Claimed(id, l.payee, toPayee, fee);
    }

    /// After the deadline, returns unclaimed USDC to the payer. Anyone may submit it.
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

    function _ethSigned(bytes32 h) private pure returns (bytes32) {
        return keccak256(abi.encodePacked("\x19Ethereum Signed Message:\n32", h));
    }

    function _recover(bytes32 h, bytes calldata sig) private pure returns (address) {
        if (sig.length != 65) return address(0);
        bytes32 r = bytes32(sig[0:32]);
        bytes32 s = bytes32(sig[32:64]);
        uint8 v = uint8(sig[64]);
        if (uint256(s) > HALF_N || (v != 27 && v != 28)) return address(0);
        return ecrecover(h, v, r, s);
    }
}
