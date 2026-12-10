// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {HashBond} from "../src/HashBond.sol";
import {HashEscrow} from "../src/HashEscrow.sol";
import {MockToken} from "./MockToken.sol";

interface Vm {
    function warp(uint256) external;
    function prank(address) external;
    function startPrank(address) external;
    function stopPrank() external;
    function deal(address, uint256) external;
    function expectRevert(bytes4) external;
    function expectRevert() external;
    function assume(bool) external;
}

/// Takes a bond payout, and tries to settle the same bond again while being paid.
contract GreedyReceiver {
    HashEscrow public escrow;
    bytes32 public bondId;
    bool public reentered;

    constructor(HashEscrow e) {
        escrow = e;
    }

    function setBond(bytes32 id) external {
        bondId = id;
    }

    function lock(address token, bytes32 h, address payee, uint128 amount, uint64 deadline) external payable {
        escrow.lock{value: msg.value}(token, h, payee, amount, deadline);
    }

    receive() external payable {
        try escrow.settleBond(bondId) {
            reentered = true;
        } catch {}
    }
}

/// Bonds (HashBond), tested through HashEscrow: a bond goes back to its depositor unless the lock
/// it names was made as agreed and not completed within the window; then it goes to the lock's
/// maker. Never to anyone else, and only once.
contract HashBondTest {
    Vm private constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));

    HashEscrow private escrow;
    MockToken private usdc;
    address private constant LOCKER = address(0xA11CE); // makes the lock (pays)
    address private constant DEPOSITOR = address(0xB0B); // bonds on it, and is paid by it
    address private constant TREASURY = address(0x7EA);
    bytes32 private constant SECRET = keccak256("secret");
    bytes32 private constant HASH = keccak256(abi.encodePacked(SECRET));
    uint128 private constant AMOUNT = 100e6;
    uint128 private constant BOND = 0.01 ether;
    uint32 private constant WINDOW = 60;
    uint64 private t0;

    function setUp() public {
        vm.warp(1_000_000);
        t0 = uint64(block.timestamp);
        escrow = new HashEscrow(TREASURY, 50);
        usdc = new MockToken("USDC", 6, true, 0);
        usdc.mint(LOCKER, 1_000e6);
        vm.prank(LOCKER);
        usdc.approve(address(escrow), type(uint256).max);
        vm.deal(DEPOSITOR, 1 ether);
        vm.deal(LOCKER, 1 ether);
    }

    function _lockId(address locker) private pure returns (bytes32) {
        return keccak256(abi.encode(locker, HASH));
    }

    function _terms(address token, address payee) private pure returns (bytes32) {
        return keccak256(abi.encode(token, payee));
    }

    function _bond(uint64 lockBy) private returns (bytes32 id) {
        vm.prank(DEPOSITOR);
        id = escrow.bond{value: BOND}(_lockId(LOCKER), _terms(address(usdc), DEPOSITOR), AMOUNT, lockBy, WINDOW);
    }

    function _lock(address payee, uint128 amount, uint64 deadline) private returns (bytes32 id) {
        vm.prank(LOCKER);
        id = escrow.lock(address(usdc), HASH, payee, amount, deadline);
    }

    function _eq(uint256 a, uint256 b, string memory what) private pure {
        require(a == b, what);
    }

    function test_completedInTheWindowGoesBack() public {
        bytes32 b = _bond(t0 + 30);
        vm.warp(t0 + 10);
        bytes32 l = _lock(DEPOSITOR, AMOUNT, t0 + 600);
        vm.warp(t0 + 10 + WINDOW); // the last second of the window
        escrow.claim(l, SECRET);
        escrow.settleBond(b);
        _eq(DEPOSITOR.balance, 1 ether, "the depositor has its bond back");
        _eq(address(escrow).balance, 0, "nothing left");
    }

    function test_notCompletedGoesToTheLocker() public {
        bytes32 b = _bond(t0 + 30);
        _lock(DEPOSITOR, AMOUNT, t0 + 600);
        vm.warp(t0 + WINDOW);
        vm.expectRevert(HashBond.BondOpen.selector);
        escrow.settleBond(b);
        vm.warp(t0 + WINDOW + 1);
        escrow.settleBond(b);
        _eq(LOCKER.balance, 1 ether + BOND, "the locker got the bond");
        _eq(DEPOSITOR.balance, 1 ether - BOND, "the depositor lost it");
    }

    function test_completedLateGoesToTheLocker() public {
        bytes32 b = _bond(t0 + 30);
        bytes32 l = _lock(DEPOSITOR, AMOUNT, t0 + 600);
        vm.warp(t0 + WINDOW + 1); // past the window, before the deadline: the trade still settles
        escrow.claim(l, SECRET);
        escrow.settleBond(b);
        _eq(LOCKER.balance, 1 ether + BOND, "a late completion costs the bond");
    }

    function test_noLockByTheTimeGoesBack() public {
        bytes32 b = _bond(t0 + 30);
        vm.warp(t0 + 30);
        vm.expectRevert(HashBond.BondOpen.selector);
        escrow.settleBond(b); // the lock may still come
        vm.warp(t0 + 31);
        escrow.settleBond(b);
        _eq(DEPOSITOR.balance, 1 ether, "back to the depositor");
    }

    function test_aLockMadeTooLateDoesNotCount() public {
        bytes32 b = _bond(t0 + 30);
        vm.warp(t0 + 31);
        _lock(DEPOSITOR, AMOUNT, t0 + 600);
        escrow.settleBond(b);
        _eq(DEPOSITOR.balance, 1 ether, "back to the depositor");
    }

    function test_otherTermsDoNotCount() public {
        // another payee
        bytes32 b = _bond(t0 + 30);
        _lock(address(0xD00D), AMOUNT, t0 + 600);
        escrow.settleBond(b); // decided at once: no other lock can take this id
        _eq(DEPOSITOR.balance, 1 ether, "another payee: back");
    }

    function test_lessThanAgreedDoesNotCount() public {
        bytes32 b = _bond(t0 + 30);
        _lock(DEPOSITOR, AMOUNT - 1, t0 + 600);
        escrow.settleBond(b);
        _eq(DEPOSITOR.balance, 1 ether, "less than agreed: back");
    }

    function test_moreThanAgreedCounts() public {
        bytes32 b = _bond(t0 + 30);
        _lock(DEPOSITOR, AMOUNT + 1, t0 + 600);
        vm.warp(t0 + WINDOW + 1);
        escrow.settleBond(b);
        _eq(LOCKER.balance, 1 ether + BOND, "more than agreed still binds the depositor");
    }

    function test_aDeadlineInsideTheWindowDoesNotCount() public {
        bytes32 b = _bond(t0 + 30);
        _lock(DEPOSITOR, AMOUNT, t0 + WINDOW - 1); // the depositor could not use its whole window
        vm.warp(t0 + 600);
        escrow.settleBond(b);
        _eq(DEPOSITOR.balance, 1 ether, "a deadline inside the window: back");
    }

    function test_anotherTokenDoesNotCount() public {
        bytes32 b = _bond(t0 + 30);
        vm.prank(LOCKER);
        escrow.lock{value: AMOUNT}(address(0), HASH, DEPOSITOR, AMOUNT, t0 + 600);
        escrow.settleBond(b);
        _eq(DEPOSITOR.balance, 1 ether, "another token: back");
    }

    function test_badBondsAreRefused() public {
        bytes32 lid = _lockId(LOCKER);
        bytes32 terms = _terms(address(usdc), DEPOSITOR);
        vm.startPrank(DEPOSITOR);
        vm.expectRevert(HashBond.BadBond.selector);
        escrow.bond{value: 0}(lid, terms, AMOUNT, t0 + 30, WINDOW);
        vm.expectRevert(HashBond.BadBond.selector);
        escrow.bond{value: 999 gwei}(lid, terms, AMOUNT, t0 + 30, WINDOW); // under MIN_BOND
        vm.expectRevert(HashBond.BadBond.selector);
        escrow.bond{value: 1 gwei + 1}(lid, terms, AMOUNT, t0 + 30, WINDOW);
        vm.expectRevert(HashBond.BadBond.selector);
        escrow.bond{value: BOND}(lid, terms, AMOUNT, t0 + 30, 0);
        vm.expectRevert(HashBond.BadBond.selector);
        escrow.bond{value: BOND}(lid, terms, AMOUNT, t0 - 1, WINDOW);
        escrow.bond{value: BOND}(lid, terms, AMOUNT, t0 + 30, WINDOW);
        vm.expectRevert(HashBond.BondTaken.selector);
        escrow.bond{value: BOND}(lid, terms, AMOUNT, t0 + 30, WINDOW);
        vm.stopPrank();
        vm.expectRevert(HashBond.BadBond.selector);
        escrow.settleBond(keccak256("no such bond"));
    }

    /// A bond on a lock already made could be past its window, and taken by the locker at once.
    function test_aBondOnALockAlreadyMadeIsRefused() public {
        _lock(DEPOSITOR, AMOUNT, t0 + 300);
        vm.prank(DEPOSITOR);
        vm.expectRevert(HashBond.BadBond.selector);
        escrow.bond{value: BOND}(_lockId(LOCKER), _terms(address(usdc), DEPOSITOR), AMOUNT, t0 + 30, WINDOW);
    }

    function test_paysOnce() public {
        bytes32 b = _bond(t0 + 30);
        vm.warp(t0 + 31);
        escrow.settleBond(b);
        vm.expectRevert(HashBond.BadBond.selector);
        escrow.settleBond(b);
        vm.prank(DEPOSITOR);
        vm.expectRevert(HashBond.BondTaken.selector); // and the id cannot be bonded again
        escrow.bond{value: BOND}(_lockId(LOCKER), _terms(address(usdc), DEPOSITOR), AMOUNT, t0 + 60, WINDOW);
    }

    function test_reenteringTheSettleDoesNotPayTwice() public {
        GreedyReceiver r = new GreedyReceiver(escrow);
        usdc.mint(address(r), AMOUNT);
        vm.prank(address(r));
        usdc.approve(address(escrow), AMOUNT);
        vm.prank(DEPOSITOR);
        bytes32 b = escrow.bond{value: BOND}(keccak256(abi.encode(address(r), HASH)),
            _terms(address(usdc), DEPOSITOR), AMOUNT, t0 + 30, WINDOW);
        r.setBond(b);
        r.lock(address(usdc), HASH, DEPOSITOR, AMOUNT, t0 + 600);
        vm.warp(t0 + WINDOW + 1);
        escrow.settleBond(b);
        _eq(address(r).balance, BOND, "the locker got the bond once");
        require(!r.reentered(), "the reentered settle failed");
        _eq(address(escrow).balance, 0, "nothing left");
    }

    function test_aBondNeverTouchesLockedCoins() public {
        vm.prank(LOCKER);
        escrow.lock{value: 0.5 ether}(address(0), keccak256("other"), DEPOSITOR, 0.5 ether, t0 + 600);
        bytes32 b = _bond(t0 + 30);
        vm.warp(t0 + 31);
        escrow.settleBond(b);
        _eq(address(escrow).balance, 0.5 ether, "the other lock's native coin is untouched");
    }

    /// Whatever the timing, the bond goes to the depositor or the locker, once, in full.
    function testFuzz_onlyDepositorOrLocker(uint32 lockAt, uint32 doneAt, uint32 settleAt, bool claim) public {
        lockAt = lockAt % 120;
        bytes32 b = _bond(t0 + 30);
        vm.warp(t0 + lockAt);
        bytes32 l = _lock(DEPOSITOR, AMOUNT, t0 + lockAt + 300);
        if (claim) {
            doneAt = lockAt + doneAt % 300;
            vm.warp(t0 + doneAt);
            escrow.claim(l, SECRET);
        }
        vm.warp(t0 + lockAt + 1 + WINDOW + settleAt % 1000);
        escrow.settleBond(b);
        bool kept = claim && lockAt <= 30 && doneAt <= lockAt + WINDOW;
        bool back = lockAt > 30 || kept;
        _eq(DEPOSITOR.balance, back ? 1 ether : 1 ether - BOND, "depositor");
        _eq(LOCKER.balance, back ? 1 ether : 1 ether + BOND, "locker");
        _eq(address(escrow).balance, 0, "nothing left");
    }
}
