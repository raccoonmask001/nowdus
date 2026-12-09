// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {GammaPool} from "./GammaPool.sol";
import {
    IAddressMapping,
    IBalanceTransfer,
    IADDRESS_MAPPING_ADDRESS,
    IBALANCE_TRANSFER_ADDRESS
} from "./interfaces/ISubtensor.sol";

/// Bittensor side of a hash-locked trade, for any subnet. No attester.
///
/// The party delivering on Bittensor locks here under the same hash as the USDC lock on Base
/// (HashEscrow). Revealing the secret here before the deadline commits the lock to its
/// recipient; after the deadline, an unrevealed lock goes back to whoever locked it.
///
///   lockTaoForGamma    TAO, minted into Gamma for the recipient's deposit (pay-in, Gamma subnet)
///   lockAlphaForGamma  alpha, burned into Gamma for the recipient's deposit, no pool trade (match)
///   lockAlpha          alpha, sent to the recipient's coldkey (cash-out; or a buyer who wants
///                      alpha, for example on a subnet without Gamma)
///   lockTao            TAO, sent to the recipient's coldkey (a buyer who wants TAO)
///
/// Revealing and delivering are separate calls, so a reveal can never fail because of the
/// delivery: if a mint cannot happen (for example, the TAO/USD price is stale or the subnet
/// turned Gamma off), the reveal still stands, anyone can retry `deliver`, and after
/// `fallbackDelay` anyone can send the recipient the plain TAO or alpha instead (`deliverPlain`).
///
/// Locked TAO or alpha can only ever go to the lock's recipient or back to whoever locked it.
/// The contract has no owner, no admin, no upgrade path and no other way to move funds; its
/// settings are fixed at deployment.
contract HashPayIn is GammaPool {
    enum Kind {
        None,
        TaoToGamma,
        AlphaToGamma,
        Alpha,
        Tao
    }

    enum State {
        None,
        Locked,
        Revealed,
        Delivered,
        Refunded
    }

    struct Lock {
        Kind kind;
        State state;
        uint16 netuid;
        address locker;
        uint64 deadline;
        /// Rao of TAO (TaoToGamma, Tao) or alpha put in (AlphaToGamma, Alpha).
        uint64 amount;
        uint64 minGamma;
        uint64 revealedAt;
        bytes32 hashlock;
        /// The recipient's coldkey.
        bytes32 coldkey;
        /// The recipient's deposit hotkey (Gamma kinds).
        bytes32 hotkey;
        /// The hotkey the alpha is staked on (alpha kinds).
        bytes32 stakeHotkey;
    }

    /// Seconds after a reveal before the plain TAO or alpha may be sent instead of Gamma.
    uint64 public immutable fallbackDelay;

    mapping(bytes32 => Lock) public locks;
    /// Alpha the open alpha locks put in, per subnet and stake hotkey. The stake earns emission
    /// while it is locked; each lock takes its share of what is held when it is released, so
    /// emission goes with the alpha and nothing is left behind.
    mapping(uint16 => mapping(bytes32 => uint256)) public lockedAlpha;

    event Locked(
        bytes32 indexed id,
        address indexed locker,
        Kind kind,
        uint16 netuid,
        bytes32 hashlock,
        uint64 amount,
        uint64 deadline
    );
    event Revealed(bytes32 indexed id, bytes32 secret);
    event Delivered(bytes32 indexed id, uint64 amount, bool plain);
    event Refunded(bytes32 indexed id, address indexed locker, uint64 amount);

    error NotWholeRao();
    error AmountTooLarge();
    error BadLock();
    error IdTaken();
    error WrongState();
    error DeadlinePassed();
    error DeadlineNotPassed();
    error WrongSecret();
    error TooEarly();
    error NoFallback();
    error RefundFailed();

    constructor(bytes32 poolHotkey_, uint64 fallbackDelay_) GammaPool(poolHotkey_) {
        fallbackDelay = fallbackDelay_;
    }

    /// A lock's id: one lock per locker and hash, so nobody else can take a locker's id.
    function lockId(address locker, bytes32 hashlock) public pure returns (bytes32) {
        return keccak256(abi.encode(locker, hashlock));
    }

    /// Locks all the TAO sent, to be minted into Gamma of `netuid` for `coldkey`'s deposit at
    /// `hotkey` (at least `minGamma`).
    function lockTaoForGamma(
        bytes32 hashlock,
        uint16 netuid,
        bytes32 coldkey,
        bytes32 hotkey,
        uint64 minGamma,
        uint64 deadline
    ) external payable returns (bytes32 id) {
        Lock memory l = _base(Kind.TaoToGamma, hashlock, netuid, coldkey, _rao(), deadline);
        l.hotkey = hotkey;
        l.minGamma = minGamma;
        id = _store(l);
    }

    /// Locks all the TAO sent, to be sent to `coldkey`.
    function lockTao(bytes32 hashlock, bytes32 coldkey, uint64 deadline) external payable returns (bytes32 id) {
        id = _store(_base(Kind.Tao, hashlock, 0, coldkey, _rao(), deadline));
    }

    /// Locks `alpha` of the caller's stake on `stakeHotkey` in `netuid` (approve this contract on
    /// the staking precompile first), to be burned into Gamma for `coldkey`'s deposit at `hotkey`.
    function lockAlphaForGamma(
        bytes32 hashlock,
        uint16 netuid,
        bytes32 coldkey,
        bytes32 hotkey,
        bytes32 stakeHotkey,
        uint64 alpha,
        uint64 minGamma,
        uint64 deadline
    ) external returns (bytes32 id) {
        Lock memory l = _base(Kind.AlphaToGamma, hashlock, netuid, coldkey, _pullAlpha(netuid, stakeHotkey, alpha),
            deadline);
        l.hotkey = hotkey;
        l.stakeHotkey = stakeHotkey;
        l.minGamma = minGamma;
        id = _store(l);
    }

    /// Locks `alpha` of the caller's stake on `stakeHotkey` in `netuid`, to be sent to `coldkey`
    /// (staked on the same hotkey).
    function lockAlpha(
        bytes32 hashlock,
        uint16 netuid,
        bytes32 coldkey,
        bytes32 stakeHotkey,
        uint64 alpha,
        uint64 deadline
    ) external returns (bytes32 id) {
        Lock memory l = _base(Kind.Alpha, hashlock, netuid, coldkey, _pullAlpha(netuid, stakeHotkey, alpha), deadline);
        l.stakeHotkey = stakeHotkey;
        id = _store(l);
    }

    /// Commits the lock to its recipient when `secret` matches the hash, before the deadline.
    /// Anyone may send it. It touches nothing but this lock's state, so it cannot fail for any
    /// other reason. The secret is published in the event.
    function reveal(bytes32 id, bytes32 secret) external {
        Lock storage l = locks[id];
        if (l.state != State.Locked) revert WrongState();
        if (block.timestamp > l.deadline) revert DeadlinePassed();
        if (keccak256(abi.encodePacked(secret)) != l.hashlock) revert WrongSecret();
        l.state = State.Revealed;
        l.revealedAt = uint64(block.timestamp);
        emit Revealed(id, secret);
    }

    /// Delivers a revealed lock. Anyone may send it, and retry it if it fails.
    function deliver(bytes32 id) external returns (uint64 out) {
        Lock storage l = locks[id];
        if (l.state != State.Revealed) revert WrongState();
        l.state = State.Delivered;
        Kind kind = l.kind;
        if (kind == Kind.TaoToGamma) {
            out = _mintWithTao(l.netuid, l.amount, l.minGamma);
            _sendGamma(l.coldkey, l.hotkey, l.netuid, out);
        } else if (kind == Kind.AlphaToGamma) {
            out = _mintWithStake(l.stakeHotkey, l.netuid, _releaseAlpha(l), l.minGamma);
            _sendGamma(l.coldkey, l.hotkey, l.netuid, out);
        } else if (kind == Kind.Alpha) {
            out = _releaseAlpha(l);
            STAKING.transferStake(l.coldkey, l.stakeHotkey, l.netuid, l.netuid, out);
        } else {
            out = l.amount;
            _sendTao(l.coldkey, out);
        }
        emit Delivered(id, out, false);
    }

    /// If Gamma could not be delivered within `fallbackDelay` of the reveal, sends the
    /// recipient's coldkey the plain TAO or alpha instead. Anyone may send it.
    function deliverPlain(bytes32 id) external {
        Lock storage l = locks[id];
        if (l.state != State.Revealed) revert WrongState();
        if (l.kind != Kind.TaoToGamma && l.kind != Kind.AlphaToGamma) revert NoFallback();
        if (block.timestamp < uint256(l.revealedAt) + fallbackDelay) revert TooEarly();
        l.state = State.Delivered;
        uint64 out = l.amount;
        if (l.kind == Kind.TaoToGamma) {
            _sendTao(l.coldkey, out);
        } else {
            out = _releaseAlpha(l);
            STAKING.transferStake(l.coldkey, l.stakeHotkey, l.netuid, l.netuid, out);
        }
        emit Delivered(id, out, true);
    }

    /// After the deadline, returns an unrevealed lock to whoever locked it. Anyone may send it.
    function refund(bytes32 id) external {
        Lock storage l = locks[id];
        if (l.state != State.Locked) revert WrongState();
        if (block.timestamp <= l.deadline) revert DeadlineNotPassed();
        l.state = State.Refunded;
        uint64 out = l.amount;
        if (l.kind == Kind.TaoToGamma || l.kind == Kind.Tao) {
            (bool ok,) = payable(l.locker).call{value: uint256(out) * WEI_PER_RAO}("");
            if (!ok) revert RefundFailed();
        } else {
            out = _releaseAlpha(l);
            bytes32 back = IAddressMapping(IADDRESS_MAPPING_ADDRESS).addressMapping(l.locker);
            STAKING.transferStake(back, l.stakeHotkey, l.netuid, l.netuid, out);
        }
        emit Refunded(id, l.locker, out);
    }

    function _rao() private view returns (uint64) {
        if (msg.value % WEI_PER_RAO != 0) revert NotWholeRao();
        uint256 rao = msg.value / WEI_PER_RAO;
        if (rao > type(uint64).max) revert AmountTooLarge();
        return uint64(rao);
    }

    function _pullAlpha(uint16 netuid, bytes32 stakeHotkey, uint64 alpha) private returns (uint64 received) {
        received = _pullStake(msg.sender, stakeHotkey, netuid, alpha);
        lockedAlpha[netuid][stakeHotkey] += received;
    }

    /// This alpha lock's share of what the contract holds on its subnet and hotkey: what it put
    /// in plus the emission that share earned. The last lock there takes all that is left.
    function _releaseAlpha(Lock storage l) private returns (uint64 out) {
        uint256 total = lockedAlpha[l.netuid][l.stakeHotkey];
        uint256 held = STAKING.getStake(l.stakeHotkey, self, l.netuid);
        out = uint64(held * l.amount / total);
        lockedAlpha[l.netuid][l.stakeHotkey] = total - l.amount;
    }

    function _sendTao(bytes32 coldkey, uint64 rao) private {
        IBalanceTransfer(IBALANCE_TRANSFER_ADDRESS).transfer{value: uint256(rao) * WEI_PER_RAO}(coldkey);
    }

    function _base(Kind kind, bytes32 hashlock, uint16 netuid, bytes32 coldkey, uint64 amount, uint64 deadline)
        private
        view
        returns (Lock memory l)
    {
        if (amount == 0 || deadline <= block.timestamp || coldkey == bytes32(0)) revert BadLock();
        l.kind = kind;
        l.state = State.Locked;
        l.netuid = netuid;
        l.locker = msg.sender;
        l.deadline = deadline;
        l.amount = amount;
        l.hashlock = hashlock;
        l.coldkey = coldkey;
    }

    function _store(Lock memory l) private returns (bytes32 id) {
        id = lockId(msg.sender, l.hashlock);
        if (locks[id].state != State.None) revert IdTaken();
        locks[id] = l;
        emit Locked(id, msg.sender, l.kind, l.netuid, l.hashlock, l.amount, l.deadline);
    }
}
