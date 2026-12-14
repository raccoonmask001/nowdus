// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {HashPayIn} from "../src/HashPayIn.sol";
import {PrecompileMock, SubtensorHub} from "./SubtensorMock.sol";

interface Vm {
    function warp(uint256) external;
    function prank(address) external;
    function startPrank(address) external;
    function stopPrank() external;
    function deal(address, uint256) external;
    function etch(address, bytes calldata) external;
    function expectRevert(bytes4) external;
    function expectRevert() external;
    function assume(bool) external;
    function addr(uint256) external returns (address);
    function sign(uint256, bytes32) external returns (uint8, bytes32, bytes32);
}

/// Puts the precompile stand-ins in place and deploys HashPayIn on them.
abstract contract PayInSetup {
    Vm internal constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    address internal constant BALANCE = 0x0000000000000000000000000000000000000800;
    address internal constant SUBNET = 0x0000000000000000000000000000000000000803;
    address internal constant NEURON = 0x0000000000000000000000000000000000000804;
    address internal constant STAKING = 0x0000000000000000000000000000000000000805;
    address internal constant MAPPING = 0x000000000000000000000000000000000000080C;
    address internal constant GAMMA = 0x0000000000000000000000000000000000000814;
    bytes32 internal constant POOL = keccak256("pool hotkey");
    uint64 internal constant FALLBACK = 30;

    SubtensorHub internal hub;
    HashPayIn internal hp;

    function _deploy() internal {
        hub = new SubtensorHub();
        bytes memory code = address(new PrecompileMock(hub)).code;
        vm.etch(BALANCE, code);
        vm.etch(SUBNET, code);
        vm.etch(NEURON, code);
        vm.etch(STAKING, code);
        vm.etch(MAPPING, code);
        vm.etch(GAMMA, code);
        hp = new HashPayIn(POOL, FALLBACK);
    }

    function _approve(address who, uint16 netuid, uint256 amount) internal {
        vm.prank(who);
        PrecompileMock(STAKING).approve(address(hp), netuid, amount);
    }
}

/// HashPayIn's own logic, on precompile stand-ins: locked TAO or alpha only ever goes to the
/// lock's recipient or back to its locker, once; locked alpha is safe from hotkey swaps.
contract HashPayInTest is PayInSetup {
    address private constant FILLER = address(0xF111);
    address private constant SELLER = address(0x5E11);
    address private constant BUYER = address(0xB0B);
    bytes32 private constant BUYER_CK = keccak256("buyer coldkey");
    bytes32 private constant BUYER_HK = keccak256("buyer deposit hotkey");
    bytes32 private constant STAKE_HK = keccak256("a validator hotkey");
    bytes32 private constant FS = keccak256("filler secret");
    bytes32 private constant CS = keccak256("customer secret");
    bytes32 private constant HASH = keccak256(abi.encodePacked(keccak256(abi.encodePacked(FS)), keccak256(abi.encodePacked(CS))));
    uint16 private constant NET = 2;
    uint64 private t0;

    /// The hash of a lock whose filler secret is `fs` (and customer secret CS).
    function _hash(bytes32 fs) private pure returns (bytes32) {
        return keccak256(abi.encodePacked(keccak256(abi.encodePacked(fs)), keccak256(abi.encodePacked(CS))));
    }

    function setUp() public {
        vm.warp(1_000_000);
        t0 = uint64(block.timestamp);
        _deploy();
        hub.setOwner(STAKE_HK, keccak256("a validator's coldkey"));
        vm.deal(FILLER, 10 ether);
        vm.deal(BUYER, 1 ether);
    }

    function _eq(uint256 a, uint256 b, string memory what) private pure {
        require(a == b, what);
    }

    function _lockTao(bytes32 h, bytes32 hotkey, uint64 minGamma, uint64 deadline) private returns (bytes32) {
        vm.prank(FILLER);
        return hp.lockTao{value: 1 ether}(h, NET, BUYER_CK, hotkey, minGamma, deadline);
    }

    function test_poolHotkeyOwnedByTheContract() public view {
        (bool exists, bytes32 o) = PrecompileMock(STAKING).getHotkeyOwner(POOL);
        require(exists && o == hp.self(), "pool hotkey owned by self");
    }

    function test_taoToGamma() public {
        bytes32 id = _lockTao(HASH, BUYER_HK, 1e9, t0 + 300);
        vm.prank(address(0xBAD)); // anyone may reveal and deliver; only the buyer's deposit gets it
        hp.reveal(id, FS, CS);
        hp.deliver(id);
        _eq(hub.gamma(NET, BUYER_HK), 1e9, "Gamma in the buyer's deposit");
        require(hub.gammaOwner(NET, BUYER_HK) == BUYER_CK, "deposit owned by the buyer");
        _eq(address(hp).balance, 0, "the TAO was spent on the mint");
        _eq(hub.gamma(NET, POOL), 0, "nothing left in the pool deposit");
        vm.expectRevert(HashPayIn.WrongState.selector);
        hp.deliver(id);
    }

    function test_wrongSecretAndLateRevealRevert() public {
        bytes32 id = _lockTao(HASH, BUYER_HK, 1e9, t0 + 300);
        vm.expectRevert(HashPayIn.WrongSecret.selector);
        hp.reveal(id, keccak256("wrong"), CS);
        vm.warp(t0 + 301);
        vm.expectRevert(HashPayIn.DeadlinePassed.selector);
        hp.reveal(id, FS, CS);
    }

    function test_mintShortThenPlainTao() public {
        bytes32 id = _lockTao(HASH, BUYER_HK, 1e9, t0 + 300);
        hp.reveal(id, FS, CS);
        hub.setRates(0.5e9, 1e9); // the price moved: the mint would give less than promised
        vm.expectRevert();
        hp.deliver(id);
        vm.expectRevert(HashPayIn.TooEarly.selector);
        hp.deliverPlain(id);
        vm.warp(t0 + FALLBACK);
        hp.deliverPlain(id);
        _eq(hub.tao(BUYER_CK), 1 ether, "the buyer's coldkey got the TAO instead");
        _eq(address(hp).balance, 0, "nothing left");
    }

    function test_refundGoesToTheLockersAccount() public {
        bytes32 id = _lockTao(HASH, BUYER_HK, 1e9, t0 + 300);
        vm.expectRevert(HashPayIn.DeadlineNotPassed.selector);
        hp.refund(id);
        vm.warp(t0 + 301);
        hp.refund(id);
        _eq(hub.tao(hub.mapped(FILLER)), 1 ether, "back to the filler's account");
        vm.expectRevert(HashPayIn.WrongState.selector);
        hp.reveal(id, FS, CS);
    }

    function test_plainTaoAndAlpha() public {
        bytes32 id = _lockTao(HASH, 0, 0, t0 + 300);
        hp.reveal(id, FS, CS);
        vm.expectRevert(HashPayIn.NoFallback.selector);
        hp.deliverPlain(id);
        hp.deliver(id);
        _eq(hub.tao(BUYER_CK), 1 ether, "plain TAO to the coldkey");

        hub.addStake(NET, STAKE_HK, hub.mapped(SELLER), 5e9);
        _approve(SELLER, NET, 5e9);
        bytes32 h2 = _hash(keccak256("s2"));
        vm.prank(SELLER);
        bytes32 a = hp.lockAlpha(h2, NET, BUYER_CK, 0, STAKE_HK, 5e9, 0, t0 + 300);
        hp.reveal(a, keccak256("s2"), CS);
        hp.deliver(a);
        _eq(hub.stake(NET, STAKE_HK, BUYER_CK), 5e9, "plain alpha to the coldkey, on the stake hotkey");
        _eq(hub.stake(NET, STAKE_HK, hp.self()) + hub.stake(NET, POOL, hp.self()), 0, "none left with the contract");
    }

    function test_alphaToGammaBurns() public {
        hub.addStake(NET, STAKE_HK, hub.mapped(SELLER), 3e9);
        _approve(SELLER, NET, 3e9);
        vm.prank(SELLER);
        bytes32 id = hp.lockAlpha(HASH, NET, BUYER_CK, BUYER_HK, STAKE_HK, 3e9, 3e9, t0 + 300);
        hp.reveal(id, FS, CS);
        hp.deliver(id);
        _eq(hub.gamma(NET, BUYER_HK), 3e9, "the alpha became the buyer's Gamma");
        _eq(hub.stake(NET, STAKE_HK, hp.self()) + hub.stake(NET, POOL, hp.self()), 0, "burned, none left");
    }

    function _lockAlpha(address who, bytes32 h, bytes32 ck, bytes32 hotkey, uint64 alpha) private returns (bytes32) {
        hub.addStake(NET, STAKE_HK, hub.mapped(who), alpha);
        _approve(who, NET, alpha);
        vm.prank(who);
        return hp.lockAlpha(h, NET, ck, hotkey, STAKE_HK, alpha, 0, t0 + 300);
    }

    /// The stake hotkey's owner swaps it (its stakers' stake follows): the locked alpha is on the
    /// contract's own hotkey, so nothing moves, and a lock on the new hotkey gets only its own.
    function test_hotkeySwapCannotTakeLockedAlpha() public {
        bytes32 a = _lockAlpha(SELLER, HASH, BUYER_CK, 0, 100e9);
        _eq(hub.stake(NET, STAKE_HK, hp.self()), 0, "nothing held on the stake hotkey");
        _eq(hub.stake(NET, POOL, hp.self()), 100e9, "held on the contract's own hotkey");
        bytes32 newHk = keccak256("swapped hotkey");
        bytes32[] memory stakers = new bytes32[](2);
        (stakers[0], stakers[1]) = (hp.self(), hub.mapped(SELLER));
        hub.swapHotkey(NET, STAKE_HK, newHk, stakers);
        address attacker = address(0xBAD);
        bytes32 attackerCk = keccak256("attacker coldkey");
        hub.addStake(NET, newHk, hub.mapped(attacker), 1e3);
        _approve(attacker, NET, 1e3);
        bytes32 s = keccak256("attacker secret");
        vm.prank(attacker);
        bytes32 b = hp.lockAlpha(_hash(s), NET, attackerCk, 0, newHk, 1e3, 0, t0 + 300);
        hp.reveal(b, s, CS);
        hp.deliver(b);
        _eq(hub.stake(NET, newHk, attackerCk), 1e3, "the attacker got only its own alpha");
        // The buyer's alpha can't go to the swapped-away hotkey; the fallback sends it on the pool's.
        hp.reveal(a, FS, CS);
        vm.expectRevert();
        hp.deliver(a);
        vm.warp(block.timestamp + FALLBACK);
        hp.deliverPlain(a);
        _eq(hub.stake(NET, POOL, BUYER_CK), 100e9, "the buyer got all its alpha, staked on the pool hotkey");
        _eq(hub.stake(NET, POOL, hp.self()), 0, "none left");
    }

    /// Stake moves that round down: every lock still pays out, the last a rao or two short.
    function test_moveRoundingLeavesNoLockStuck() public {
        hub.setMoveLoss(1);
        bytes32 a = _lockAlpha(SELLER, HASH, BUYER_CK, 0, 5e9);
        bytes32 s2 = keccak256("s2");
        bytes32 b = _lockAlpha(SELLER, _hash(s2), keccak256("ck2"), BUYER_HK, 5e9);
        hp.reveal(b, s2, CS);
        hp.deliver(b);
        hp.reveal(a, FS, CS);
        hp.deliver(a);
        _eq(hub.stake(NET, POOL, hp.self()), 0, "none left");
        require(hub.stake(NET, STAKE_HK, BUYER_CK) >= 5e9 - 3, "the last lock out is at most a few rao short");
    }

    /// A refund of alpha goes to the locker's account, staked on the pool hotkey: it works even
    /// if the stake hotkey is gone.
    function test_alphaRefundWorksWithoutTheStakeHotkey() public {
        bytes32 a = _lockAlpha(SELLER, HASH, BUYER_CK, 0, 5e9);
        bytes32[] memory none = new bytes32[](0);
        hub.swapHotkey(NET, STAKE_HK, keccak256("other"), none);
        vm.warp(t0 + 301);
        hp.refund(a);
        _eq(hub.stake(NET, POOL, hub.mapped(SELLER)), 5e9, "back to the seller's account, on the pool hotkey");
    }

    /// The subnet is dissolved (its alpha leaves with it) and the netuid registered again: an old
    /// alpha lock cannot take the alpha of a lock made on the new subnet, which still pays out.
    function test_aReusedNetuidKeepsOldLocksOffNewAlpha() public {
        bytes32 old = _lockAlpha(SELLER, HASH, BUYER_CK, 0, 5e9);
        bytes32 oldTao = _lockTao(_hash(keccak256("tao")), BUYER_HK, 1e9, t0 + 300);
        bytes32[] memory stakers = new bytes32[](1);
        stakers[0] = hp.self();
        hub.reregister(NET, POOL, stakers);
        bytes32 fresh = _lockAlpha(FILLER, _hash(keccak256("new")), BUYER_CK, 0, 5e9);
        vm.warp(t0 + 301);
        vm.expectRevert(HashPayIn.SubnetGone.selector);
        hp.refund(old);
        hp.refund(fresh);
        _eq(hub.stake(NET, POOL, hub.mapped(FILLER)), 5e9, "the new lock's alpha goes back in full");
        // a TAO lock for the old subnet's Gamma mints nothing on the new one: plain TAO instead
        vm.warp(t0);
        hp.reveal(oldTao, keccak256("tao"), CS);
        vm.expectRevert(HashPayIn.SubnetGone.selector);
        hp.deliver(oldTao);
        vm.warp(t0 + FALLBACK);
        hp.deliverPlain(oldTao);
        _eq(hub.tao(BUYER_CK), 1 ether, "the buyer gets the plain TAO");
    }

    function test_noAlphaLockOnADissolvingSubnet() public {
        hub.setDissolving(NET, true);
        hub.addStake(NET, STAKE_HK, hub.mapped(SELLER), 5e9);
        _approve(SELLER, NET, 5e9);
        vm.prank(SELLER);
        vm.expectRevert(HashPayIn.BadLock.selector);
        hp.lockAlpha(HASH, NET, BUYER_CK, 0, STAKE_HK, 5e9, 0, t0 + 300);
    }

    function test_tooSmallOrPoolHotkeyLocksRefused() public {
        vm.prank(FILLER);
        vm.expectRevert(HashPayIn.BadLock.selector);
        hp.lockTao{value: 999 gwei}(HASH, NET, BUYER_CK, 0, 0, t0 + 300); // under MIN_AMOUNT
        hub.addStake(NET, POOL, hub.mapped(SELLER), 5e9);
        _approve(SELLER, NET, 5e9);
        vm.prank(SELLER);
        vm.expectRevert(HashPayIn.BadLock.selector);
        hp.lockAlpha(HASH, NET, BUYER_CK, 0, POOL, 5e9, 0, t0 + 300);
    }

    function test_revealNeedsBothSecretsInOrder() public {
        bytes32 id = _lockTao(HASH, BUYER_HK, 1e9, t0 + 300);
        vm.expectRevert(HashPayIn.WrongSecret.selector);
        hp.reveal(id, FS, keccak256("guess"));
        vm.expectRevert(HashPayIn.WrongSecret.selector);
        hp.reveal(id, CS, FS);
        require(hp.hashOf(FS, CS) == HASH, "hashOf is the documented hash");
        hp.reveal(id, FS, CS);
    }
}
