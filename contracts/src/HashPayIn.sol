// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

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
    function moveStake(bytes32 fromHotkey, bytes32 toHotkey, uint256 fromNetuid, uint256 toNetuid, uint256 amount)
        external payable;
}

interface INeuron {
    /// Makes the caller the owner of `hotkey` if it has none; does nothing if another coldkey owns it.
    function tryAssociateHotkey(bytes32 hotkey) external;
}

interface IAddressMapping {
    function addressMapping(address) external view returns (bytes32);
}

interface ISubnet {
    /// Counts the registrations of `netuid`: it changes when a dissolved subnet's netuid is reused.
    function getRegisteredSubnetCounter(uint16 netuid) external view returns (uint64);
    function isSubnetDissolving(uint16 netuid) external view returns (bool);
}

interface IBalanceTransfer {
    /// Sends msg.value (TAO) to the Substrate account `coldkey`.
    function transfer(bytes32 coldkey) external payable;
}

/// Bittensor side of a hash-locked trade, for any subnet. No attester, and no bonds.
///
/// The party delivering on Bittensor locks TAO or alpha here under the same hash as the lock on
/// the outside chain (HashEscrow): `hashOf(fillerSecret, customerSecret)`, a hash of one secret
/// from each side. Revealing both before the deadline commits the lock to its recipient's
/// coldkey; after the deadline, an unrevealed lock goes back to whoever locked it.
/// A lock delivers Gamma to the recipient's deposit at `hotkey` (TAO minted, or alpha burned with
/// no pool trade), or, when `hotkey` is zero, the plain TAO or alpha.
///
/// Revealing and delivering are separate calls, so a reveal never fails because of the delivery:
/// if Gamma cannot be minted (a stale TAO/USD price, or the subnet turned Gamma off), anyone can
/// retry `deliver`, and `fallbackDelay` after the reveal anyone can send the plain TAO or alpha
/// instead (`deliverPlain`).
///
/// Locked alpha is held on `poolHotkey`, which only this contract owns, and each lock keeps its
/// exact amount: no other hotkey's owner can swap or move it (a hotkey swap moves its stakers'
/// stake). Plain alpha is moved to the stake hotkey named when it is delivered; refunds and the
/// fallback leave it on `poolHotkey`, which works even if that hotkey is gone.
///
/// Each lock keeps the registration of its subnet. If the subnet is dissolved and its netuid
/// reused, the lock never touches the new subnet: an alpha lock cannot pay out (its alpha went with
/// the old subnet), and a TAO lock for Gamma can only send the plain TAO. No alpha lock opens on a
/// subnet that is dissolving.
///
/// Locked TAO or alpha can only ever go to the lock's recipient or back to whoever locked it. No
/// owner, no admin, no upgrade path; settings are fixed at deployment.
contract HashPayIn {
    enum Kind { None, TaoToGamma, AlphaToGamma, Alpha, Tao }
    enum State { None, Locked, Revealed, Delivered, Refunded }

    struct Lock {
        Kind kind;
        State state;
        uint16 netuid;
        address locker;
        uint64 deadline;
        /// Rao of TAO, or of alpha held for it on `poolHotkey`.
        uint64 amount;
        uint64 minGamma;
        uint64 revealedAt;
        uint64 lockedAt;
        bytes32 hashlock;
        bytes32 coldkey;
        bytes32 hotkey;
        bytes32 stakeHotkey;
        /// The subnet's registration count when locked (ISubnet.getRegisteredSubnetCounter).
        uint64 registration;
    }

    IGamma private constant GAMMA = IGamma(0x0000000000000000000000000000000000000814);
    IStaking private constant STAKING = IStaking(0x0000000000000000000000000000000000000805);
    ISubnet private constant SUBNET = ISubnet(0x0000000000000000000000000000000000000803);
    uint256 private constant WEI_PER_RAO = 1e9;
    /// Least rao of TAO or alpha a lock holds: above the existential deposit, so a payout to a new
    /// account cannot fail for being too small.
    uint64 public constant MIN_AMOUNT = 1_000;

    /// The hotkey of the contract's own Gamma deposits and of the alpha it holds, owned on-chain by
    /// `self`, so no other coldkey can open a deposit at it, or swap it.
    bytes32 public immutable poolHotkey;
    bytes32 public immutable self;
    /// Seconds after a reveal before the plain TAO or alpha may be sent instead of Gamma.
    uint64 public immutable fallbackDelay;

    mapping(bytes32 => Lock) public locks;

    event Locked(
        bytes32 indexed id, address indexed locker, Kind kind, uint16 netuid, bytes32 hashlock, uint64 amount,
        uint64 deadline
    );
    event Revealed(bytes32 indexed id, bytes32 fillerSecret, bytes32 customerSecret);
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
    error SubnetGone();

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
        return _store(Lock(kind, State.Locked, netuid, msg.sender, deadline, uint64(rao), minGamma, 0,
            uint64(block.timestamp), hashlock, coldkey, hotkey, 0, kind == Kind.Tao ? 0 : _registration(netuid)));
    }

    /// Locks `alpha` of the caller's stake on `stakeHotkey` in `netuid` (approve this contract on
    /// the staking precompile first), for `coldkey`: burned into at least `minGamma` Gamma at its
    /// deposit at `hotkey`, or sent as alpha on the same stake hotkey when `hotkey` is zero. The
    /// alpha is moved to `poolHotkey` (same subnet: no pool trade).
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
        if (stakeHotkey == poolHotkey || SUBNET.isSubnetDissolving(netuid)) revert BadLock();
        uint256 had = STAKING.getStake(stakeHotkey, self, netuid);
        STAKING.transferStakeFrom(msg.sender, address(this), stakeHotkey, netuid, netuid, alpha);
        uint256 moved = STAKING.getStake(stakeHotkey, self, netuid) - had;
        uint256 held = STAKING.getStake(poolHotkey, self, netuid);
        STAKING.moveStake(stakeHotkey, poolHotkey, netuid, netuid, moved);
        uint256 got = STAKING.getStake(poolHotkey, self, netuid) - held;
        if (got > type(uint64).max) revert BadLock();
        Kind kind = hotkey == 0 ? Kind.Alpha : Kind.AlphaToGamma;
        return _store(Lock(kind, State.Locked, netuid, msg.sender, deadline, uint64(got), minGamma, 0,
            uint64(block.timestamp), hashlock, coldkey, hotkey, stakeHotkey, _registration(netuid)));
    }

    /// The hash a lock is opened with: keccak256(keccak256(fillerSecret) ‖ keccak256(customerSecret)),
    /// as in HashEscrow.
    function hashOf(bytes32 fillerSecret, bytes32 customerSecret) public pure returns (bytes32) {
        return keccak256(abi.encodePacked(keccak256(abi.encodePacked(fillerSecret)),
            keccak256(abi.encodePacked(customerSecret))));
    }

    /// Commits the lock to its recipient when the two secrets match the hash, before the deadline.
    /// Anyone may send it; it touches only this lock. Both secrets are published in the event.
    function reveal(bytes32 id, bytes32 fillerSecret, bytes32 customerSecret) external {
        Lock storage l = _move(id, State.Locked, State.Revealed);
        if (block.timestamp > l.deadline) revert DeadlinePassed();
        if (hashOf(fillerSecret, customerSecret) != l.hashlock) revert WrongSecret();
        l.revealedAt = uint64(block.timestamp);
        emit Revealed(id, fillerSecret, customerSecret);
    }

    /// Delivers a revealed lock. Anyone may send it, and retry it if it fails.
    function deliver(bytes32 id) external returns (uint64 out) {
        Lock storage l = _move(id, State.Revealed, State.Delivered);
        if (l.kind == Kind.Tao) {
            out = _plain(l, l.coldkey);
        } else if (l.kind == Kind.Alpha) {
            out = _sendAlpha(l, l.coldkey, l.stakeHotkey);
        } else {
            _sameSubnet(l);
            uint64 before = poolBalance(l.netuid);
            if (l.kind == Kind.TaoToGamma) GAMMA.mintGamma(poolHotkey, l.netuid, l.amount, l.minGamma, false, 0);
            else GAMMA.mintGammaWithStake(poolHotkey, poolHotkey, l.netuid, _alphaOf(l), l.minGamma, false, 0);
            out = poolBalance(l.netuid) - before;
            if (out == 0) revert NothingMinted();
            GAMMA.transferGamma(l.coldkey, true, poolHotkey, true, l.hotkey, l.netuid, out);
        }
        emit Delivered(id, out, false);
    }

    /// `fallbackDelay` after the reveal of a lock that was not delivered, sends the recipient's
    /// coldkey the plain TAO, or the alpha staked on `poolHotkey` (for a stake hotkey that is gone).
    /// Anyone may send it.
    function deliverPlain(bytes32 id) external {
        Lock storage l = _move(id, State.Revealed, State.Delivered);
        if (l.kind == Kind.Tao) revert NoFallback();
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

    function _registration(uint16 netuid) private view returns (uint64) {
        return SUBNET.getRegisteredSubnetCounter(netuid);
    }

    /// Refuses a lock whose subnet was dissolved and its netuid registered again since it locked.
    function _sameSubnet(Lock storage l) private view {
        if (_registration(l.netuid) != l.registration) revert SubnetGone();
    }

    function _store(Lock memory l) private returns (bytes32 id) {
        if (l.amount < MIN_AMOUNT || l.deadline <= block.timestamp || l.coldkey == 0) revert BadLock();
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

    /// Sends the lock's TAO, or its alpha staked on `poolHotkey`, to `coldkey`.
    function _plain(Lock storage l, bytes32 coldkey) private returns (uint64 out) {
        if (l.kind == Kind.TaoToGamma || l.kind == Kind.Tao) {
            out = l.amount;
            IBalanceTransfer(0x0000000000000000000000000000000000000800).transfer{value: out * WEI_PER_RAO}(coldkey);
        } else {
            out = _sendAlpha(l, coldkey, poolHotkey);
        }
    }

    /// Sends the lock's alpha to `coldkey`, staked on `hotkey`: moved there from `poolHotkey` first
    /// (same subnet: no pool trade).
    function _sendAlpha(Lock storage l, bytes32 coldkey, bytes32 hotkey) private returns (uint64 out) {
        out = _alphaOf(l);
        if (hotkey != poolHotkey) {
            uint256 had = STAKING.getStake(hotkey, self, l.netuid);
            STAKING.moveStake(poolHotkey, hotkey, l.netuid, l.netuid, out);
            // forge-lint: disable-next-line(unsafe-typecast) (what arrived: at most `out`)
            out = uint64(STAKING.getStake(hotkey, self, l.netuid) - had);
        }
        STAKING.transferStake(coldkey, hotkey, l.netuid, l.netuid, out);
    }

    /// The lock's alpha: its amount, or what is left on `poolHotkey` if less (stake moves can round
    /// down a rao, so the last lock out may find a rao or two short).
    function _alphaOf(Lock storage l) private view returns (uint64) {
        _sameSubnet(l);
        uint256 held = STAKING.getStake(poolHotkey, self, l.netuid);
        // forge-lint: disable-next-line(unsafe-typecast) (held < l.amount, a uint64)
        return held < l.amount ? uint64(held) : l.amount;
    }
}
