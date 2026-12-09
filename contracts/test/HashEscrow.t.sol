// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {HashEscrow, IERC20} from "../src/HashEscrow.sol";
import {MockUSDC} from "../src/MockUSDC.sol";

/// Foundry's cheatcodes, declared here (the project has no forge-std).
interface Vm {
    function warp(uint256) external;
    function prank(address) external;
    function expectRevert(bytes4) external;
    function assume(bool) external;
}

/// Unit tests of HashEscrow: only the payee (on the secret) or the payer (after the deadline)
/// can ever receive locked USDC, and only once.
contract HashEscrowTest {
    Vm private constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));

    MockUSDC private usdc;
    HashEscrow private escrow;
    address private constant PAYER = address(0xA11CE);
    address private constant PAYEE = address(0xB0B);
    address private constant TREASURY = address(0x7EA);
    address private constant OUTSIDER = address(0xBAD);
    bytes32 private constant SECRET = keccak256("secret");
    bytes32 private constant HASH = keccak256(abi.encodePacked(SECRET));
    uint128 private constant AMOUNT = 100e6;
    uint64 private deadline;

    function setUp() public {
        vm.warp(1_000_000);
        usdc = new MockUSDC();
        escrow = new HashEscrow(IERC20(address(usdc)), TREASURY, 50);
        usdc.mint(PAYER, 1_000e6);
        vm.prank(PAYER);
        usdc.approve(address(escrow), type(uint256).max);
        deadline = uint64(block.timestamp + 600);
    }

    function _lock() private returns (bytes32 id) {
        vm.prank(PAYER);
        id = escrow.lock(HASH, PAYEE, AMOUNT, deadline);
    }

    function _eq(uint256 a, uint256 b, string memory what) private pure {
        require(a == b, what);
    }

    function test_claimByAnyonePaysOnlyThePayeeAndTheFee() public {
        bytes32 id = _lock();
        _eq(usdc.balanceOf(address(escrow)), AMOUNT, "escrow holds the USDC");
        vm.prank(OUTSIDER);
        escrow.claim(id, SECRET);
        _eq(usdc.balanceOf(PAYEE), AMOUNT - AMOUNT * 50 / 10_000, "payee gets the amount minus the fee");
        _eq(usdc.balanceOf(TREASURY), AMOUNT * 50 / 10_000, "treasury gets the fee");
        _eq(usdc.balanceOf(OUTSIDER), 0, "the sender of the claim gets nothing");
        _eq(usdc.balanceOf(address(escrow)), 0, "escrow is empty");
    }

    function test_wrongSecretReverts() public {
        bytes32 id = _lock();
        vm.expectRevert(HashEscrow.WrongSecret.selector);
        escrow.claim(id, keccak256("guess"));
    }

    function test_claimAfterDeadlineReverts() public {
        bytes32 id = _lock();
        vm.warp(deadline + 1);
        vm.expectRevert(HashEscrow.DeadlinePassed.selector);
        escrow.claim(id, SECRET);
    }

    function test_refundOnlyAfterDeadlineAndOnlyToThePayer() public {
        bytes32 id = _lock();
        vm.expectRevert(HashEscrow.DeadlineNotPassed.selector);
        escrow.refund(id);
        vm.warp(deadline + 1);
        vm.prank(OUTSIDER);
        escrow.refund(id);
        _eq(usdc.balanceOf(PAYER), 1_000e6, "payer has everything back");
        _eq(usdc.balanceOf(OUTSIDER), 0, "the sender of the refund gets nothing");
    }

    function test_settlesOnlyOnce() public {
        bytes32 id = _lock();
        escrow.claim(id, SECRET);
        vm.expectRevert(HashEscrow.AlreadySettled.selector);
        escrow.claim(id, SECRET);
        vm.warp(deadline + 1);
        vm.expectRevert(HashEscrow.AlreadySettled.selector);
        escrow.refund(id);
    }

    function test_refundedLockCannotBeClaimed() public {
        bytes32 id = _lock();
        vm.warp(deadline + 1);
        escrow.refund(id);
        vm.expectRevert(HashEscrow.AlreadySettled.selector);
        escrow.claim(id, SECRET);
    }

    function test_idIsPerPayer() public {
        bytes32 id = _lock();
        vm.prank(PAYER);
        vm.expectRevert(HashEscrow.IdTaken.selector);
        escrow.lock(HASH, PAYEE, AMOUNT, deadline);
        // Someone else locking under the same public hash gets its own id and cannot touch the payer's lock.
        usdc.mint(OUTSIDER, AMOUNT);
        vm.prank(OUTSIDER);
        usdc.approve(address(escrow), AMOUNT);
        vm.prank(OUTSIDER);
        bytes32 other = escrow.lock(HASH, OUTSIDER, AMOUNT, deadline);
        require(other != id, "a different payer gets a different id");
        (address payer,,, address payee,,) = escrow.locks(id);
        require(payer == PAYER && payee == PAYEE, "the payer's lock is unchanged");
    }

    function test_badLocksRevert() public {
        vm.prank(PAYER);
        vm.expectRevert(HashEscrow.BadLock.selector);
        escrow.lock(HASH, address(0), AMOUNT, deadline);
        vm.prank(PAYER);
        vm.expectRevert(HashEscrow.BadLock.selector);
        escrow.lock(HASH, PAYEE, 0, deadline);
        vm.prank(PAYER);
        vm.expectRevert(HashEscrow.BadLock.selector);
        escrow.lock(HASH, PAYEE, AMOUNT, uint64(block.timestamp));
    }

    function test_feeIsCapped() public {
        vm.expectRevert(HashEscrow.FeeTooHigh.selector);
        new HashEscrow(IERC20(address(usdc)), TREASURY, 1_001);
    }

    function testFuzz_feeSplitAddsUp(uint128 amount) public {
        vm.assume(amount > 0 && amount <= 1_000e6);
        vm.prank(PAYER);
        bytes32 id = escrow.lock(HASH, PAYEE, amount, deadline);
        escrow.claim(id, SECRET);
        _eq(usdc.balanceOf(PAYEE) + usdc.balanceOf(TREASURY), amount, "payee + fee = amount");
        _eq(usdc.balanceOf(address(escrow)), 0, "nothing left");
    }
}
