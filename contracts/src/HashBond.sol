// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

/// Bonds that make walking away from a hash-locked trade cost money. Shared by HashEscrow and
/// HashPayIn, which say what a lock is (`_lockFacts`) and how to pay the native coin out.
///
/// Whoever holds the secret could otherwise wait after the other side has locked, and finish the
/// trade only if the price moved its way (a free option); and the other side could win a trade
/// and never lock, holding the customer's money until its deadline. So before any lock, each side
/// puts up a bond in the native coin on the chain where the other side will lock, on that lock.
/// If the other side then makes the lock as agreed, the depositor must complete it (reveal or
/// claim with the secret) within `window` seconds, or the bond goes to whoever made the lock.
/// Deadlines can stay long, for safety if a chain halts: the window, not the deadline, limits
/// how long anyone can wait for free.
///
/// A bond can only ever go back to its depositor or to the maker of the lock it names.
///
/// Who completes a lock is up to the secret holder, so the other side's bond only stays safe if
/// it locks early enough to complete within its window however late the secret holder completes
/// within its own; and the secret holder's bond must be the larger, or walking away would cost it
/// nothing (the two bonds would just change hands). Both are for the parties to check: each
/// contract sees one chain.
abstract contract HashBond {
    struct Bond {
        address depositor;
        uint64 lockBy;
        uint32 window;
        uint128 amount;
        uint128 minAmount;
        bytes32 lockId;
        bytes32 terms;
    }

    /// Least bond, in wei: 1000 rao on Bittensor, above the existential deposit, so paying it out to
    /// a new account cannot fail for being too small.
    uint256 public constant MIN_BOND = 1e12;

    mapping(bytes32 => Bond) public bonds;

    event Bonded(bytes32 indexed id, bytes32 indexed lockId, address indexed depositor, uint128 amount);
    event BondPaid(bytes32 indexed id, address indexed to, uint128 amount);

    error BadBond();
    error BondTaken();
    error BondOpen();

    /// Puts up the native coin sent (whole gwei) as a bond on the lock `lockId`, which the other
    /// side is to make by `lockBy` with `terms` (see `_lockFacts`) and at least `minAmount`. The
    /// lock must not exist yet: a bond comes before the lock it is on (one made after could be
    /// past its window, and taken at once). The id is keccak256(abi.encode(depositor, lockId)).
    function bond(bytes32 lockId, bytes32 terms, uint128 minAmount, uint64 lockBy, uint32 window)
        external
        payable
        returns (bytes32 id)
    {
        if (msg.value < MIN_BOND || msg.value % 1 gwei != 0 || msg.value > type(uint128).max || window == 0
                || lockBy < block.timestamp) revert BadBond();
        (address locker,,,,,) = _lockFacts(lockId);
        if (locker != address(0)) revert BadBond();
        id = keccak256(abi.encode(msg.sender, lockId));
        if (bonds[id].depositor != address(0)) revert BondTaken();
        bonds[id] = Bond(msg.sender, lockBy, window, uint128(msg.value), minAmount, lockId, terms);
        emit Bonded(id, lockId, msg.sender, uint128(msg.value));
    }

    /// Pays a bond out once its outcome is known. Anyone may send it.
    ///   the lock was made as agreed, and completed within the window   -> back to the depositor
    ///   the lock was made as agreed, and not completed within the window -> to whoever made it
    ///   no lock as agreed: none by `lockBy`, or another one               -> back to the depositor
    /// "As agreed": the bond's terms, at least its amount, made by `lockBy`, and a deadline that
    /// leaves the depositor the whole window.
    function settleBond(bytes32 id) external {
        Bond storage b = bonds[id];
        uint128 amount = b.amount;
        if (amount == 0) revert BadBond();
        (address locker, bytes32 terms, uint256 locked, uint256 lockedAt, uint256 deadline, uint256 doneAt) =
            _lockFacts(b.lockId);
        address to = b.depositor;
        uint256 end = lockedAt + b.window;
        if (locker == address(0)) {
            if (block.timestamp <= b.lockBy) revert BondOpen();
        } else if (terms == b.terms && locked >= b.minAmount && lockedAt <= b.lockBy && deadline >= end) {
            if (doneAt == 0 || doneAt > end) {
                if (block.timestamp <= end) revert BondOpen();
                to = locker;
            }
        }
        b.amount = 0;
        _payNative(to, amount);
        emit BondPaid(id, to, amount);
    }

    /// Who made the lock (0 if none), the hash of its terms, its amount, when it was made, its
    /// deadline, and when it was completed (0 if not).
    function _lockFacts(bytes32 lockId)
        internal
        view
        virtual
        returns (address locker, bytes32 terms, uint256 amount, uint256 lockedAt, uint256 deadline, uint256 doneAt);

    function _payNative(address to, uint256 amount) internal virtual;
}
