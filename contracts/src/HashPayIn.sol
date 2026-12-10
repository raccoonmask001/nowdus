// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {HashBond} from "./HashBond.sol";

// The Subtensor precompiles used (signatures from precompiles/src/solidity at release 498). Each
// call acts as this contract's mapped Substrate account, `self`.
interface IGamma {
    function mintGamma(bytes32 hotkey, uint16 netuid, uint64 amount, uint64 minOut, bool hasCap, uint64 cap) external;
    function mintGammaWithStake(
        bytes32 originHotkey, bytes32 hotkey, uint16 netuid, uint64 alpha, uint64 minOut, bool hasCap, uint64 cap
    ) external;
    function transferGamma(
        bytes32 coldkey, bool hasOrigin, bytes32 originHotkey, bool hasDest, bytes32 hotkey, uint16 netuid, uint64 amount
    ) external;
    function getGammaDeposit(uint16 netuid, bytes32 hotkey)
        external view returns (bool, bytes32, uint64 balance, bool, uint64, uint64);
}

interface IStaking {
    function transferStake(bytes32 coldkey, bytes32 hotkey, uint256 fromNetuid, uint256 toNetuid, uint256 amount)
        external payable;
    function transferStakeFrom(
        address from, address to, bytes32 hotkey, uint256 fromNetuid, uint256 toNetuid, uint256 amount
    ) external;
    function getStake(bytes32 hotkey, bytes32 coldkey, uint256 netuid) external view returns (uint256);
    function getHotkeyOwner(bytes32 hotkey) external view returns (bool exists, bytes32 owner);
}

interface INeuron {
    /// Makes the caller the owner of `hotkey` if it has none; does nothing if another coldkey owns it.
    function tryAssociateHotkey(bytes32 hotkey) external;
}

interface IAddressMapping {
    function addressMapping(address) external view returns (bytes32);
}

interface IBalanceTransfer {
    /// Sends msg.value (TAO) to the Substrate account `coldkey`.
    function transfer(bytes32 coldkey) external payable;
}

/// Bittensor side of a hash-locked trade, for any subnet. No attester.
///
/// The party delivering on Bittensor locks TAO or alpha here under the same hash as the lock on
/// the outside chain (HashEscrow). Revealing the secret before the deadline commits the lock to
/// its recipient's coldkey; after the deadline, an unrevealed lock goes back to whoever locked it.
/// A lock delivers Gamma to the recipient's deposit at `hotkey` (TAO minted, or alpha burned with
/// no pool trade), or, when `hotkey` is zero, the plain TAO or alpha.
///
/// Revealing and delivering are separate calls, so a reveal never fails because of the delivery:
/// if Gamma cannot be minted (a stale TAO/USD price, or the subnet turned Gamma off), anyone can
/// retry `deliver`, and `fallbackDelay` after the reveal anyone can send the plain TAO or alpha
/// instead (`deliverPlain`).
///
/// Locked TAO or alpha can only ever go to the lock's recipient or back to whoever locked it. No
/// owner, no admin, no upgrade path; settings are fixed at deployment. Bonds (HashBond) are in
/// TAO, paid to the EVM address's account; a lock's terms for a bond are its kind, subnet,
/// coldkey, hotkey, stake hotkey and minimum Gamma.
contract HashPayIn is HashBond {
    enum Kind { None, TaoToGamma, AlphaToGamma, Alpha, Tao }
    enum State { None, Locked, Revealed, Delivered, Refunded }

    struct Lock {
        Kind kind;
        State state;
        uint16 netuid;
        address locker;
        uint64 deadline;
        /// Rao of TAO, or of alpha put in.
        uint64 amount;
        uint64 minGamma;
        uint64 revealedAt;
        /// Alpha kinds: the lock's shares of the alpha held on its subnet and stake hotkey.
        uint64 shares;
        uint64 lockedAt;
        bytes32 hashlock;
        bytes32 coldkey;
        bytes32 hotkey;
        bytes32 stakeHotkey;
    }

    IGamma private constant GAMMA = IGamma(0x0000000000000000000000000000000000000814);
    IStaking private constant STAKING = IStaking(0x0000000000000000000000000000000000000805);
    uint256 private constant WEI_PER_RAO = 1e9;

    /// The hotkey of the contract's own Gamma deposits, owned on-chain by `self`, so no other
    /// coldkey can open a deposit at it.
    bytes32 public immutable poolHotkey;
    bytes32 public immutable self;
    /// Seconds after a reveal before the plain TAO or alpha may be sent instead of Gamma.
    uint64 public immutable fallbackDelay;

    mapping(bytes32 => Lock) public locks;
    /// Shares of the alpha held per subnet and stake hotkey. The stake earns emission while it is
    /// locked; each lock takes its shares' part of what is held, so emission goes with its alpha.
    mapping(uint16 => mapping(bytes32 => uint256)) public alphaShares;

    event Locked(
        bytes32 indexed id, address indexed locker, Kind kind, uint16 netuid, bytes32 hashlock, uint64 amount,
        uint64 deadline
    );
    event Revealed(bytes32 indexed id, bytes32 secret);
    event Delivered(bytes32 indexed id, uint64 amount, bool plain);
    event Refunded(bytes32 indexed id, address indexed locker, uint64 amount);

    error PoolHotkeyNotOwned();
    error BadLock();
    error IdTaken();
    error WrongState();
    error DeadlinePassed();
    error DeadlineNotPassed();
    error WrongSecret();
    error TooEarly();
    error NoFallback();
    error NothingMinted();

    constructor(bytes32 poolHotkey_, uint64 fallbackDelay_) {
        poolHotkey = poolHotkey_;
        fallbackDelay = fallbackDelay_;
        self = IAddressMapping(0x000000000000000000000000000000000000080C).addressMapping(address(this));
        INeuron(0x0000000000000000000000000000000000000804).tryAssociateHotkey(poolHotkey_);
        (bool exists, bytes32 owner) = STAKING.getHotkeyOwner(poolHotkey_);
        if (!exists || owner != self) revert PoolHotkeyNotOwned();
    }

    /// Locks all the TAO sent, for `coldkey`: minted into at least `minGamma` of `netuid`'s Gamma
    /// at its deposit at `hotkey`, or sent as TAO when `hotkey` is zero.
    function lockTao(bytes32 hashlock, uint16 netuid, bytes32 coldkey, bytes32 hotkey, uint64 minGamma, uint64 deadline)
        external
        payable
        returns (bytes32)
    {
        uint256 rao = msg.value / WEI_PER_RAO;
        if (msg.value % WEI_PER_RAO != 0 || rao > type(uint64).max) revert BadLock();
        Kind kind = hotkey == 0 ? Kind.Tao : Kind.TaoToGamma;
        return _store(Lock(kind, State.Locked, netuid, msg.sender, deadline, uint64(rao), minGamma, 0, 0,
            uint64(block.timestamp), hashlock, coldkey, hotkey, 0));
    }

    /// Locks `alpha` of the caller's stake on `stakeHotkey` in `netuid` (approve this contract on
    /// the staking precompile first), for `coldkey`: burned into at least `minGamma` Gamma at its
    /// deposit at `hotkey`, or sent as alpha on the same stake hotkey when `hotkey` is zero.
    function lockAlpha(
        bytes32 hashlock,
        uint16 netuid,
        bytes32 coldkey,
        bytes32 hotkey,
        bytes32 stakeHotkey,
        uint64 alpha,
        uint64 minGamma,
        uint64 deadline
    ) external returns (bytes32) {
        uint256 held = STAKING.getStake(stakeHotkey, self, netuid);
        STAKING.transferStakeFrom(msg.sender, address(this), stakeHotkey, netuid, netuid, alpha);
        uint256 got = STAKING.getStake(stakeHotkey, self, netuid) - held;
        uint256 total = alphaShares[netuid][stakeHotkey];
        uint256 shares = total == 0 ? got : got * total / held;
        if (shares == 0 || got > type(uint64).max || shares > type(uint64).max) revert BadLock();
        alphaShares[netuid][stakeHotkey] = total + shares;
        Kind kind = hotkey == 0 ? Kind.Alpha : Kind.AlphaToGamma;
        return _store(Lock(kind, State.Locked, netuid, msg.sender, deadline, uint64(got), minGamma, 0, uint64(shares),
            uint64(block.timestamp), hashlock, coldkey, hotkey, stakeHotkey));
    }

    /// Commits the lock to its recipient when `secret` matches the hash, before the deadline.
    /// Anyone may send it; it touches only this lock. The secret is published in the event.
    function reveal(bytes32 id, bytes32 secret) external {
        Lock storage l = _move(id, State.Locked, State.Revealed);
        if (block.timestamp > l.deadline) revert DeadlinePassed();
        if (keccak256(abi.encodePacked(secret)) != l.hashlock) revert WrongSecret();
        l.revealedAt = uint64(block.timestamp);
        emit Revealed(id, secret);
    }

    /// Delivers a revealed lock. Anyone may send it, and retry it if it fails.
    function deliver(bytes32 id) external returns (uint64 out) {
        Lock storage l = _move(id, State.Revealed, State.Delivered);
        if (l.kind == Kind.Tao || l.kind == Kind.Alpha) {
            out = _plain(l, l.coldkey);
        } else {
            uint64 before = poolBalance(l.netuid);
            if (l.kind == Kind.TaoToGamma) GAMMA.mintGamma(poolHotkey, l.netuid, l.amount, l.minGamma, false, 0);
            else GAMMA.mintGammaWithStake(l.stakeHotkey, poolHotkey, l.netuid, _releaseAlpha(l), l.minGamma, false, 0);
            out = poolBalance(l.netuid) - before;
            if (out == 0) revert NothingMinted();
            GAMMA.transferGamma(l.coldkey, true, poolHotkey, true, l.hotkey, l.netuid, out);
        }
        emit Delivered(id, out, false);
    }

    /// `fallbackDelay` after the reveal of a Gamma lock that was not delivered, sends the
    /// recipient's coldkey the plain TAO or alpha instead. Anyone may send it.
    function deliverPlain(bytes32 id) external {
        Lock storage l = _move(id, State.Revealed, State.Delivered);
        if (l.kind == Kind.Tao || l.kind == Kind.Alpha) revert NoFallback();
        if (block.timestamp < uint256(l.revealedAt) + fallbackDelay) revert TooEarly();
        emit Delivered(id, _plain(l, l.coldkey), true);
    }

    /// After the deadline, returns an unrevealed lock to whoever locked it. Anyone may send it.
    function refund(bytes32 id) external {
        Lock storage l = _move(id, State.Locked, State.Refunded);
        if (block.timestamp <= l.deadline) revert DeadlineNotPassed();
        bytes32 back = IAddressMapping(0x000000000000000000000000000000000000080C).addressMapping(l.locker);
        emit Refunded(id, l.locker, _plain(l, back));
    }

    /// Gamma in the contract's own deposit on `netuid` (0 between calls).
    function poolBalance(uint16 netuid) public view returns (uint64 balance) {
        (,, balance,,,) = GAMMA.getGammaDeposit(netuid, poolHotkey);
    }

    function _lockFacts(bytes32 id) internal view override returns (address, bytes32, uint256, uint256, uint256, uint256) {
        Lock storage l = locks[id];
        bytes32 terms = keccak256(abi.encode(l.kind, l.netuid, l.coldkey, l.hotkey, l.stakeHotkey, l.minGamma));
        return (l.locker, terms, l.amount, l.lockedAt, l.deadline, l.revealedAt);
    }

    function _payNative(address to, uint256 amount) internal override {
        bytes32 account = IAddressMapping(0x000000000000000000000000000000000000080C).addressMapping(to);
        IBalanceTransfer(0x0000000000000000000000000000000000000800).transfer{value: amount}(account);
    }

    function _store(Lock memory l) private returns (bytes32 id) {
        if (l.amount == 0 || l.deadline <= block.timestamp || l.coldkey == 0) revert BadLock();
        id = keccak256(abi.encode(msg.sender, l.hashlock));
        if (locks[id].state != State.None) revert IdTaken();
        locks[id] = l;
        emit Locked(id, msg.sender, l.kind, l.netuid, l.hashlock, l.amount, l.deadline);
    }

    function _move(bytes32 id, State from, State to) private returns (Lock storage l) {
        l = locks[id];
        if (l.state != from) revert WrongState();
        l.state = to;
    }

    /// Sends the lock's TAO, or its alpha, to `coldkey`.
    function _plain(Lock storage l, bytes32 coldkey) private returns (uint64 out) {
        if (l.kind == Kind.TaoToGamma || l.kind == Kind.Tao) {
            out = l.amount;
            IBalanceTransfer(0x0000000000000000000000000000000000000800).transfer{value: out * WEI_PER_RAO}(coldkey);
        } else {
            out = _releaseAlpha(l);
            STAKING.transferStake(coldkey, l.stakeHotkey, l.netuid, l.netuid, out);
        }
    }

    /// The lock's part of the alpha held on its subnet and stake hotkey; the last lock takes all.
    function _releaseAlpha(Lock storage l) private returns (uint64 out) {
        uint256 total = alphaShares[l.netuid][l.stakeHotkey];
        out = uint64(STAKING.getStake(l.stakeHotkey, self, l.netuid) * l.shares / total);
        alphaShares[l.netuid][l.stakeHotkey] = total - l.shares;
    }
}
