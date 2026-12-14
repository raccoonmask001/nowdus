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
    function expectRevert(bytes calldata) external;
    function assume(bool) external;
    function addr(uint256) external returns (address);
    function sign(uint256, bytes32) external returns (uint8, bytes32, bytes32);
}

/// Unit tests of HashEscrow: only the payee (on both secrets) or the payer (after the deadline) can
/// ever receive locked coins, only once, for any ERC-20 or the native coin; a signed authorization
/// makes exactly the lock it names.
contract HashEscrowTest {
    Vm private constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));

    MockToken private usdc;
    HashEscrow private escrow;
    address private constant NATIVE = address(0);
    address private constant PAYER = address(0xA11CE);
    address private constant PAYEE = address(0xB0B);
    address private constant TREASURY = address(0x7EA);
    address private constant OUTSIDER = address(0xBAD);
    bytes32 private constant FS = keccak256("filler secret");
    bytes32 private constant CS = keccak256("customer secret");
    bytes32 private constant HASH = keccak256(abi.encodePacked(keccak256(abi.encodePacked(FS)), keccak256(abi.encodePacked(CS))));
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
        escrow.claim(id, FS, CS);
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
        escrow.claim(id, FS, CS);
        _eq(PAYEE.balance, 0.5 ether - 0.5 ether * 50 / 10_000, "payee gets the coin minus the fee");
        escrow.sendFees(NATIVE);
        _eq(TREASURY.balance, 0.5 ether * 50 / 10_000, "treasury gets the fee");
        _eq(address(escrow).balance, 0, "escrow is empty");
        vm.prank(PAYER);
        escrow.lock{value: 0.25 ether}(NATIVE, keccak256("other"), PAYEE, 0.25 ether, deadline);
        vm.warp(deadline + 1);
        escrow.refund(keccak256(abi.encode(PAYER, NATIVE, keccak256("other"))));
        _eq(PAYER.balance, 0.5 ether, "payer has the refund back");
    }

    function test_tokensWithoutReturnValueOrOtherDecimals() public {
        MockToken usdt = _token("USDT", 6, false, 0);
        MockToken wbtc = _token("WBTC", 8, true, 0);
        bytes32 id = _lock(address(usdt), AMOUNT);
        escrow.claim(id, FS, CS);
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
        escrow.claim(id, FS, keccak256("guess"));
        vm.expectRevert(HashEscrow.WrongSecret.selector);
        escrow.claim(id, keccak256("guess"), CS);
        vm.expectRevert(HashEscrow.WrongSecret.selector);
        escrow.claim(id, CS, FS); // the order matters
        require(escrow.hashOf(FS, CS) == HASH, "hashOf is the documented hash");
        escrow.claim(id, FS, CS);
    }

    // ---------- locks from a signed authorization (EIP-3009) ----------

    uint256 private constant SIGNER_KEY = 0xC0FFEE;

    function _authorize(address token, uint128 amount, bytes32 hashlock, address payee, uint64 dl, uint256 validBefore)
        private
        returns (uint8 v, bytes32 r, bytes32 s)
    {
        address from = vm.addr(SIGNER_KEY);
        bytes32 structHash = keccak256(abi.encode(MockToken(token).RECEIVE_WITH_AUTHORIZATION_TYPEHASH(), from,
            address(escrow), uint256(amount), uint256(0), validBefore, escrow.lockNonce(hashlock, payee, dl)));
        bytes32 digest = keccak256(abi.encodePacked("\x19\x01", MockToken(token).DOMAIN_SEPARATOR(), structHash));
        (v, r, s) = vm.sign(SIGNER_KEY, digest);
    }

    function test_lockWithAuthorizationMakesThePayersLockForAnyoneSending() public {
        address payer = vm.addr(SIGNER_KEY);
        usdc.mint(payer, AMOUNT);
        uint256 validBefore = block.timestamp + 300;
        (uint8 v, bytes32 r, bytes32 s) = _authorize(address(usdc), AMOUNT, HASH, PAYEE, deadline, validBefore);
        vm.prank(OUTSIDER); // the filler, say: it pays the gas, the lock is the payer's
        bytes32 id = escrow.lockWithAuthorization(address(usdc), payer, HASH, PAYEE, AMOUNT, deadline, validBefore, v, r, s);
        require(id == keccak256(abi.encode(payer, address(usdc), HASH)), "the id is the payer's, in its token");
        (address p,,, address payee,, address token,, uint128 amount, bytes32 h) = escrow.locks(id);
        require(p == payer && payee == PAYEE && token == address(usdc) && amount == AMOUNT && h == HASH, "as signed");
        _eq(usdc.balanceOf(payer), 0, "the payer's coins are locked");
        vm.warp(deadline + 1);
        escrow.refund(id);
        _eq(usdc.balanceOf(payer), AMOUNT, "and come back to the payer, who sent nothing");
    }

    function test_anAuthorizationMakesOnlyTheLockItNames() public {
        address payer = vm.addr(SIGNER_KEY);
        usdc.mint(payer, AMOUNT);
        uint256 validBefore = block.timestamp + 300;
        (uint8 v, bytes32 r, bytes32 s) = _authorize(address(usdc), AMOUNT, HASH, PAYEE, deadline, validBefore);
        vm.expectRevert(HashEscrow.TransferFailed.selector); // another payee
        escrow.lockWithAuthorization(address(usdc), payer, HASH, OUTSIDER, AMOUNT, deadline, validBefore, v, r, s);
        vm.expectRevert(HashEscrow.TransferFailed.selector); // another hash
        escrow.lockWithAuthorization(address(usdc), payer, keccak256("x"), PAYEE, AMOUNT, deadline, validBefore, v, r, s);
        vm.expectRevert(HashEscrow.TransferFailed.selector); // a longer deadline
        escrow.lockWithAuthorization(address(usdc), payer, HASH, PAYEE, AMOUNT, deadline + 1, validBefore, v, r, s);
        vm.expectRevert(HashEscrow.TransferFailed.selector); // more coins
        escrow.lockWithAuthorization(address(usdc), payer, HASH, PAYEE, AMOUNT + 1, deadline, validBefore, v, r, s);
        vm.expectRevert(HashEscrow.TransferFailed.selector); // another payer's coins
        escrow.lockWithAuthorization(address(usdc), PAYER, HASH, PAYEE, AMOUNT, deadline, validBefore, v, r, s);
        escrow.lockWithAuthorization(address(usdc), payer, HASH, PAYEE, AMOUNT, deadline, validBefore, v, r, s);
        vm.expectRevert(HashEscrow.IdTaken.selector); // once
        escrow.lockWithAuthorization(address(usdc), payer, HASH, PAYEE, AMOUNT, deadline, validBefore, v, r, s);
        // and the token will not carry it out for anyone but the escrow
        bytes32 nonce = escrow.lockNonce(HASH, PAYEE, deadline);
        vm.prank(OUTSIDER);
        vm.expectRevert(bytes("caller must be the payee"));
        usdc.receiveWithAuthorization(payer, address(escrow), AMOUNT, 0, validBefore, nonce, v, r, s);
    }

    function test_anExpiredAuthorizationLocksNothing() public {
        address payer = vm.addr(SIGNER_KEY);
        usdc.mint(payer, AMOUNT);
        uint256 validBefore = block.timestamp + 300;
        (uint8 v, bytes32 r, bytes32 s) = _authorize(address(usdc), AMOUNT, HASH, PAYEE, deadline, validBefore);
        vm.warp(validBefore);
        vm.expectRevert(HashEscrow.TransferFailed.selector);
        escrow.lockWithAuthorization(address(usdc), payer, HASH, PAYEE, AMOUNT, deadline, validBefore, v, r, s);
        vm.expectRevert(HashEscrow.BadLock.selector); // and no native-coin lock this way
        escrow.lockWithAuthorization(NATIVE, payer, HASH, PAYEE, AMOUNT, deadline, validBefore, v, r, s);
    }

    function test_claimAfterDeadlineReverts() public {
        bytes32 id = _lock(address(usdc), AMOUNT);
        vm.warp(deadline + 1);
        vm.expectRevert(HashEscrow.DeadlinePassed.selector);
        escrow.claim(id, FS, CS);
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
        escrow.claim(id, FS, CS);
        vm.expectRevert(HashEscrow.WrongState.selector);
        escrow.claim(id, FS, CS);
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
        escrow.claim(_lock(address(usdc), amount), FS, CS);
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

    function test_aFakeTokenCannotTakeALocksId() public {
        // Anyone may send lockWithAuthorization for any payer and token: a token that fakes the
        // deposit makes a lock, but in its own token, under its own id.
        FakeAuthToken fake = new FakeAuthToken();
        vm.prank(OUTSIDER);
        bytes32 squat = escrow.lockWithAuthorization(address(fake), PAYER, HASH, PAYEE, AMOUNT, deadline,
            block.timestamp + 300, 27, bytes32(0), bytes32(0));
        bytes32 id = _lock(address(usdc), AMOUNT);
        require(id != squat, "the payer's real lock still gets its own id");
        escrow.claim(id, FS, CS);
        _eq(usdc.balanceOf(PAYEE), AMOUNT - AMOUNT * 50 / 10_000, "and settles");
    }

    function test_aClaimStandsWhenThePayeeCannotBePaid() public {
        bytes32 id = _lock(address(usdc), AMOUNT);
        usdc.setBlacklisted(PAYEE, true);
        vm.prank(OUTSIDER);
        escrow.claim(id, FS, CS);
        uint256 owed = AMOUNT - AMOUNT * 50 / 10_000;
        _eq(escrow.owed(id), owed, "the claim stands; the payee is owed");
        _eq(usdc.balanceOf(PAYEE), 0, "nothing reached the payee yet");
        vm.warp(deadline + 1);
        vm.expectRevert(HashEscrow.WrongState.selector);
        escrow.refund(id); // the payer can never take it back
        vm.expectRevert(HashEscrow.TransferFailed.selector);
        escrow.pay(id, PAYEE); // still refused
        vm.prank(OUTSIDER);
        vm.expectRevert(HashEscrow.NotPayee.selector);
        escrow.pay(id, OUTSIDER);
        vm.prank(PAYEE);
        escrow.pay(id, address(0xCAFE)); // the payee takes it elsewhere
        _eq(usdc.balanceOf(address(0xCAFE)), owed, "paid to the payee's other address");
        _eq(escrow.owed(id), 0, "nothing owed now");
        vm.expectRevert(HashEscrow.NotOwed.selector);
        escrow.pay(id, PAYEE);
        _eq(usdc.balanceOf(address(escrow)), escrow.fees(address(usdc)), "only the fee is left");
    }

    function test_owedIsPaidOnceTheTokenWorksAgain() public {
        bytes32 id = _lock(address(usdc), AMOUNT);
        usdc.setPaused(true);
        escrow.claim(id, FS, CS);
        usdc.setPaused(false);
        vm.prank(OUTSIDER);
        escrow.pay(id, PAYEE); // anyone may send it to the payee
        _eq(usdc.balanceOf(PAYEE), AMOUNT - AMOUNT * 50 / 10_000, "the payee is paid");
    }

    function test_aPayeeThatRefusesTheNativeCoinIsOwed() public {
        Refuser payee = new Refuser();
        vm.deal(PAYER, 1 ether);
        vm.prank(PAYER);
        bytes32 id = escrow.lock{value: 1 ether}(NATIVE, HASH, address(payee), 1 ether, deadline);
        escrow.claim(id, FS, CS);
        uint256 owed = 1 ether - 1 ether * 50 / 10_000;
        _eq(escrow.owed(id), owed, "owed, not reverted");
        vm.prank(address(payee));
        escrow.pay(id, address(0xCAFE));
        _eq(address(0xCAFE).balance, owed, "paid to an address that takes it");
    }

    function test_treasuryRequired() public {
        vm.expectRevert(HashEscrow.NoTreasury.selector);
        new HashEscrow(address(0), 50);
    }
}

/// Fakes an EIP-3009 deposit: moves nothing, but reports the balance the escrow checks for.
contract FakeAuthToken {
    uint256 private held;

    function balanceOf(address) external view returns (uint256) {
        return held;
    }

    function receiveWithAuthorization(address, address, uint256 value, uint256, uint256, bytes32, uint8, bytes32, bytes32)
        external
    {
        held += value;
    }
}

/// A payee that takes no native coin.
contract Refuser {
    receive() external payable {
        revert();
    }
}
