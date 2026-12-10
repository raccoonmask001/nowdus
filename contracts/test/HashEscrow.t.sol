// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {HashEscrow} from "../src/HashEscrow.sol";
import {MockToken, ReentrantToken} from "./MockToken.sol";

/// Foundry's cheatcodes, declared here (the project has no forge-std).
interface Vm {
    function warp(uint256) external;
    function prank(address) external;
    function deal(address, uint256) external;
    function expectRevert(bytes4) external;
    function expectRevert() external;
    function assume(bool) external;
}

/// Unit tests of HashEscrow: only the payee (on the secret) or the payer (after the deadline) can
/// ever receive locked coins, only once, for any ERC-20 or the native coin.
contract HashEscrowTest {
    Vm private constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));

    MockToken private usdc;
    HashEscrow private escrow;
    address private constant NATIVE = address(0);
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
        escrow = new HashEscrow(TREASURY, 50);
        usdc = _token("USDC", 6, true, 0);
        deadline = uint64(block.timestamp + 600);
    }

    function _token(string memory symbol, uint8 decimals, bool returnsBool, uint16 feeBps)
        private
        returns (MockToken t)
    {
        t = new MockToken(symbol, decimals, returnsBool, feeBps);
        t.mint(PAYER, 1_000 * 10 ** decimals);
        vm.prank(PAYER);
        t.approve(address(escrow), type(uint256).max);
    }

    function _lock(address token, uint128 amount) private returns (bytes32 id) {
        vm.prank(PAYER);
        id = escrow.lock{value: token == NATIVE ? amount : 0}(token, HASH, PAYEE, amount, deadline);
    }

    function _eq(uint256 a, uint256 b, string memory what) private pure {
        require(a == b, what);
    }

    function test_claimByAnyonePaysOnlyThePayeeAndKeepsTheFee() public {
        bytes32 id = _lock(address(usdc), AMOUNT);
        vm.prank(OUTSIDER);
        escrow.claim(id, SECRET);
        uint256 fee = AMOUNT * 50 / 10_000;
        _eq(usdc.balanceOf(PAYEE), AMOUNT - fee, "payee gets the amount minus the fee");
        _eq(usdc.balanceOf(OUTSIDER), 0, "the sender of the claim gets nothing");
        _eq(escrow.fees(address(usdc)), fee, "the fee is held for the treasury");
        vm.prank(OUTSIDER);
        escrow.sendFees(address(usdc));
        _eq(usdc.balanceOf(TREASURY), fee, "only the treasury gets the fee");
        _eq(usdc.balanceOf(address(escrow)), 0, "escrow is empty");
    }

    function test_nativeCoin() public {
        vm.deal(PAYER, 1 ether);
        vm.prank(PAYER);
        vm.expectRevert(HashEscrow.BadLock.selector);
        escrow.lock{value: 1}(NATIVE, HASH, PAYEE, 0.5 ether, deadline);
        bytes32 id = _lock(NATIVE, 0.5 ether);
        escrow.claim(id, SECRET);
        _eq(PAYEE.balance, 0.5 ether - 0.5 ether * 50 / 10_000, "payee gets the coin minus the fee");
        escrow.sendFees(NATIVE);
        _eq(TREASURY.balance, 0.5 ether * 50 / 10_000, "treasury gets the fee");
        _eq(address(escrow).balance, 0, "escrow is empty");
        vm.prank(PAYER);
        escrow.lock{value: 0.25 ether}(NATIVE, keccak256("other"), PAYEE, 0.25 ether, deadline);
        vm.warp(deadline + 1);
        escrow.refund(keccak256(abi.encode(PAYER, keccak256("other"))));
        _eq(PAYER.balance, 0.5 ether, "payer has the refund back");
    }

    function test_tokensWithoutReturnValueOrOtherDecimals() public {
        MockToken usdt = _token("USDT", 6, false, 0);
        MockToken wbtc = _token("WBTC", 8, true, 0);
        bytes32 id = _lock(address(usdt), AMOUNT);
        escrow.claim(id, SECRET);
        _eq(usdt.balanceOf(PAYEE), AMOUNT - AMOUNT * 50 / 10_000, "USDT-style token is paid out");
        vm.prank(PAYER);
        id = escrow.lock(address(wbtc), keccak256("btc"), PAYEE, 1e8, deadline);
        vm.warp(deadline + 1);
        escrow.refund(id);
        _eq(wbtc.balanceOf(PAYER), 1_000e8, "8-decimal token refunded in full");
    }

    function test_feeOnTransferTokenRefused() public {
        MockToken taxed = _token("TAX", 18, true, 100);
        vm.prank(PAYER);
        vm.expectRevert(HashEscrow.BadLock.selector);
        escrow.lock(address(taxed), HASH, PAYEE, 1e18, deadline);
    }

    function test_noCodeTokenRefused() public {
        vm.prank(PAYER);
        vm.expectRevert();
        escrow.lock(OUTSIDER, HASH, PAYEE, AMOUNT, deadline);
    }

    function test_wrongSecretReverts() public {
        bytes32 id = _lock(address(usdc), AMOUNT);
        vm.expectRevert(HashEscrow.WrongSecret.selector);
        escrow.claim(id, keccak256("guess"));
    }

    function test_claimAfterDeadlineReverts() public {
        bytes32 id = _lock(address(usdc), AMOUNT);
        vm.warp(deadline + 1);
        vm.expectRevert(HashEscrow.DeadlinePassed.selector);
        escrow.claim(id, SECRET);
    }

    function test_refundOnlyAfterDeadlineAndOnlyToThePayer() public {
        bytes32 id = _lock(address(usdc), AMOUNT);
        vm.expectRevert(HashEscrow.DeadlineNotPassed.selector);
        escrow.refund(id);
        vm.warp(deadline + 1);
        vm.prank(OUTSIDER);
        escrow.refund(id);
        _eq(usdc.balanceOf(PAYER), 1_000e6, "payer has everything back");
        _eq(usdc.balanceOf(OUTSIDER), 0, "the sender of the refund gets nothing");
    }

    function test_settlesOnlyOnce() public {
        bytes32 id = _lock(address(usdc), AMOUNT);
        escrow.claim(id, SECRET);
        vm.expectRevert(HashEscrow.WrongState.selector);
        escrow.claim(id, SECRET);
        vm.warp(deadline + 1);
        vm.expectRevert(HashEscrow.WrongState.selector);
        escrow.refund(id);
    }

    function test_idIsPerPayer() public {
        bytes32 id = _lock(address(usdc), AMOUNT);
        vm.prank(PAYER);
        vm.expectRevert(HashEscrow.IdTaken.selector);
        escrow.lock(address(usdc), HASH, PAYEE, AMOUNT, deadline);
        // Someone else locking under the same public hash gets its own id and cannot touch the payer's lock.
        usdc.mint(OUTSIDER, AMOUNT);
        vm.prank(OUTSIDER);
        usdc.approve(address(escrow), AMOUNT);
        vm.prank(OUTSIDER);
        bytes32 other = escrow.lock(address(usdc), HASH, OUTSIDER, AMOUNT, deadline);
        require(other != id, "a different payer gets a different id");
        (address payer,,, address payee,,,,,) = escrow.locks(id);
        require(payer == PAYER && payee == PAYEE, "the payer's lock is unchanged");
    }

    function test_badLocksRevert() public {
        vm.prank(PAYER);
        vm.expectRevert(HashEscrow.BadLock.selector);
        escrow.lock(address(usdc), HASH, address(0), AMOUNT, deadline);
        vm.prank(PAYER);
        vm.expectRevert(HashEscrow.BadLock.selector);
        escrow.lock(address(usdc), HASH, PAYEE, 0, deadline);
        vm.prank(PAYER);
        vm.expectRevert(HashEscrow.BadLock.selector);
        escrow.lock(address(usdc), HASH, PAYEE, AMOUNT, uint64(block.timestamp));
        vm.deal(PAYER, 1);
        vm.prank(PAYER);
        vm.expectRevert(HashEscrow.BadLock.selector);
        escrow.lock{value: 1}(address(usdc), HASH, PAYEE, AMOUNT, deadline);
    }

    function test_feeIsCapped() public {
        vm.expectRevert(HashEscrow.FeeTooHigh.selector);
        new HashEscrow(TREASURY, 1_001);
    }

    function testFuzz_feeSplitAddsUp(uint128 amount) public {
        vm.assume(amount > 0 && amount <= 1_000e6);
        escrow.claim(_lock(address(usdc), amount), SECRET);
        escrow.sendFees(address(usdc));
        _eq(usdc.balanceOf(PAYEE) + usdc.balanceOf(TREASURY), amount, "payee + fee = amount");
        _eq(usdc.balanceOf(address(escrow)), 0, "nothing left");
    }

    function test_aTokenCannotLockInsideItsOwnTransfer() public {
        ReentrantToken t = new ReentrantToken();
        t.mint(address(t), 1_000); // the inner lock is the token's own, paid from its own balance
        t.mint(PAYER, 1_000);
        vm.prank(PAYER);
        t.approve(address(escrow), type(uint256).max);
        vm.prank(PAYER);
        vm.expectRevert(HashEscrow.TransferFailed.selector); // the inner lock is refused, so the transfer fails
        escrow.lock(address(t), HASH, PAYEE, 100, deadline);
        _eq(t.balanceOf(address(escrow)), 0, "no lock made, nothing moved");
    }

    function test_treasuryRequired() public {
        vm.expectRevert(HashEscrow.NoTreasury.selector);
        new HashEscrow(address(0), 50);
    }
}
