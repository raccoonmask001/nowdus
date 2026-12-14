// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {HashEscrow} from "../src/HashEscrow.sol";
import {HashPayIn} from "../src/HashPayIn.sol";
import {MockToken} from "./MockToken.sol";
import {PayInSetup, Vm} from "./HashPayIn.t.sol";
import {PrecompileMock, SubtensorHub} from "./SubtensorMock.sol";

/// Random actions on HashEscrow by a few parties: locks in two tokens and the native coin, sent or
/// from signed authorizations, claims, refunds, fee sends and time passing. Keeps the list of ids.
contract EscrowHandler {
    Vm private constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    HashEscrow public escrow;
    MockToken public t6;
    MockToken public t18;
    address[3] public actors;
    bytes32[] public lockIds;
    mapping(bytes32 => bytes32) public secretOf;
    bytes32 public constant CS = keccak256("customer secret");
    uint256 public nonce;
    uint256 public claims;
    uint256 public refunds;
    uint256 public signedLocks;

    constructor(HashEscrow e) {
        escrow = e;
        for (uint256 i; i < 3; i++) {
            actors[i] = vm.addr(0xA1 + i);
        }
        t6 = new MockToken("USDT", 6, false, 0);
        t18 = new MockToken("DAI", 18, true, 0);
        for (uint256 i; i < 3; i++) {
            t6.mint(actors[i], 1e15);
            t18.mint(actors[i], 1e27);
            vm.deal(actors[i], 1e24);
            vm.startPrank(actors[i]);
            t6.approve(address(e), type(uint256).max);
            t18.approve(address(e), type(uint256).max);
            vm.stopPrank();
        }
    }

    function lockCount() external view returns (uint256) {
        return lockIds.length;
    }

    function tokenOf(uint256 i) public view returns (address) {
        return [address(0), address(t6), address(t18)][i % 3];
    }

    function lock(uint256 who, uint256 to, uint256 tok, uint128 amount, uint32 life) external {
        address payer = actors[who % 3];
        address token = tokenOf(tok);
        amount = uint128(1 + amount % 1e12);
        bytes32 secret = keccak256(abi.encode("s", nonce++));
        bytes32 h = escrow.hashOf(secret, CS);
        vm.prank(payer);
        bytes32 id = escrow.lock{value: token == address(0) ? amount : 0}(token, h, actors[to % 3], amount,
            uint64(block.timestamp + 1 + life % 3600));
        lockIds.push(id);
        secretOf[id] = secret;
    }

    /// A lock from a payer's signed authorization, sent by someone else.
    function lockSigned(uint256 who, uint256 to, bool dai, uint128 amount, uint32 life) external {
        MockToken t = dai ? t18 : t6;
        amount = uint128(1 + amount % 1e12);
        bytes32 secret = keccak256(abi.encode("s", nonce++));
        bytes32 h = escrow.hashOf(secret, CS);
        uint64 deadline = uint64(block.timestamp + 1 + life % 3600);
        address payee = actors[to % 3];
        bytes32 digest = keccak256(abi.encodePacked("\x19\x01", t.DOMAIN_SEPARATOR(), keccak256(abi.encode(
            t.RECEIVE_WITH_AUTHORIZATION_TYPEHASH(), actors[who % 3], address(escrow), uint256(amount), uint256(0),
            block.timestamp + 60, escrow.lockNonce(h, payee, deadline)))));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(0xA1 + who % 3, digest);
        bytes32 id = escrow.lockWithAuthorization(address(t), actors[who % 3], h, payee, amount, deadline,
            block.timestamp + 60, v, r, s);
        lockIds.push(id);
        secretOf[id] = secret;
        signedLocks++;
    }

    /// The first lock from `i` that is open and, for a claim, before its deadline, or for a
    /// refund, past it (so most runs claim and refund; the contract still checks both).
    function _pick(uint256 i, bool expired) private view returns (bytes32) {
        for (uint256 k; k < lockIds.length; k++) {
            bytes32 id = lockIds[(i + k) % lockIds.length];
            (, uint64 deadline, bool settled,,,,,,) = escrow.locks(id);
            if (!settled && (block.timestamp > deadline) == expired) return id;
        }
        return lockIds.length > 0 ? lockIds[i % lockIds.length] : bytes32(0);
    }

    function claim(uint256 i, bool wrong) external {
        bytes32 id = _pick(i, false);
        try escrow.claim(id, wrong ? bytes32(uint256(1)) : secretOf[id], CS) {
            claims++;
        } catch {}
    }

    function refund(uint256 i) external {
        try escrow.refund(_pick(i, true)) {
            refunds++;
        } catch {}
    }

    function sendFees(uint256 tok) external {
        escrow.sendFees(tokenOf(tok));
    }

    function wait(uint32 s) external {
        vm.warp(block.timestamp + s % 900);
    }
}

/// The escrow always holds exactly what it owes: open locks and fees.
contract EscrowInvariants {
    Vm private constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    HashEscrow private escrow;
    EscrowHandler private handler;

    function setUp() public {
        vm.warp(1_000_000);
        escrow = new HashEscrow(address(0x7EA), 50);
        handler = new EscrowHandler(escrow);
    }

    function targetContracts() public view returns (address[] memory t) {
        t = new address[](1);
        t[0] = address(handler);
    }

    function invariant_holdsExactlyWhatItOwes() public view {
        uint256[3] memory owed;
        for (uint256 i; i < handler.lockCount(); i++) {
            (,, bool settled,,, address token,, uint128 amount,) = escrow.locks(handler.lockIds(i));
            if (!settled) owed[token == address(0) ? 0 : token == address(handler.t6()) ? 1 : 2] += amount;
        }
        for (uint256 k; k < 3; k++) {
            address token = handler.tokenOf(k);
            uint256 held = token == address(0) ? address(escrow).balance : MockToken(token).balanceOf(address(escrow));
            require(held == owed[k] + escrow.fees(token), "holds exactly the open locks and fees");
        }
    }

    /// Each run really claimed, refunded and locked from a signature (the invariant is not checked on idle state).
    function afterInvariant() public view {
        require(handler.claims() > 0, "no claim");
        require(handler.refunds() > 0, "no refund");
        require(handler.signedLocks() > 0, "no signed lock");
    }
}

/// Random actions on HashPayIn: TAO and alpha locks (with and without Gamma), reveals,
/// deliveries, plain fallbacks, refunds, stake hotkey swaps and time passing.
contract PayInHandler {
    Vm private constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    HashPayIn public hp;
    SubtensorHub public hub;
    address[3] public actors = [address(0xA1), address(0xA2), address(0xA3)];
    bytes32[2] public stakeHotkeys = [keccak256("hk1"), keccak256("hk2")];
    bytes32[] public allHotkeys;
    bytes32[] public lockIds;
    mapping(bytes32 => bytes32) public secretOf;
    bytes32 public constant CS = keccak256("customer secret");
    uint256 public nonce;
    uint256 public delivered;
    uint256 public plain;
    uint256 public refunds;
    uint16 public constant NET = 2;
    address private constant STAKING = 0x0000000000000000000000000000000000000805;

    constructor(HashPayIn hp_, SubtensorHub hub_) {
        hp = hp_;
        hub = hub_;
        for (uint256 k; k < 2; k++) {
            hub.setOwner(stakeHotkeys[k], keccak256("a validator"));
            allHotkeys.push(stakeHotkeys[k]);
        }
        for (uint256 i; i < 3; i++) {
            vm.deal(actors[i], 1e30);
            for (uint256 k; k < 2; k++) {
                hub.addStake(NET, stakeHotkeys[k], hub.mapped(actors[i]), 1e18);
            }
            vm.prank(actors[i]);
            PrecompileMock(STAKING).approve(address(hp_), NET, type(uint256).max);
        }
    }

    function lockCount() external view returns (uint256) {
        return lockIds.length;
    }

    function _hash() private returns (bytes32 h) {
        bytes32 secret = keccak256(abi.encode("s", nonce++));
        h = hp.hashOf(secret, CS);
        secretOf[h] = secret;
    }

    function hotkeyCount() external view returns (uint256) {
        return allHotkeys.length;
    }

    function lockTao(uint256 who, uint64 rao, bool gamma, uint64 minGamma, uint32 life) external {
        rao = 1000 + rao % 1e12;
        bytes32 h = _hash();
        vm.prank(actors[who % 3]);
        bytes32 id = hp.lockTao{value: uint256(rao) * 1e9}(h, NET, keccak256(abi.encode("ck", who)),
            gamma ? keccak256(abi.encode("dep", who)) : bytes32(0), minGamma % (2 * rao), uint64(block.timestamp + 1 + life % 3600));
        lockIds.push(id);
        secretOf[id] = secretOf[h];
    }

    function lockAlpha(uint256 who, uint256 hk, uint64 alpha, bool gamma, uint64 minGamma, uint32 life) external {
        alpha = 1000 + alpha % 1e12;
        bytes32 h = _hash();
        vm.prank(actors[who % 3]);
        try hp.lockAlpha(h, NET, keccak256(abi.encode("ck", who)), gamma ? keccak256(abi.encode("dep", who)) : bytes32(0),
            stakeHotkeys[hk % 2], alpha, minGamma % (2 * alpha), uint64(block.timestamp + 1 + life % 3600))
        returns (bytes32 id) {
            lockIds.push(id);
            secretOf[id] = secretOf[h];
        } catch {}
    }

    function reveal(uint256 i, bool wrong) external {
        if (lockIds.length == 0) return;
        bytes32 id = lockIds[i % lockIds.length];
        try hp.reveal(id, wrong ? bytes32(uint256(1)) : secretOf[id], CS) {} catch {}
    }

    function deliver(uint256 i) external {
        if (lockIds.length == 0) return;
        try hp.deliver(lockIds[i % lockIds.length]) {
            delivered++;
        } catch {}
    }

    function deliverPlain(uint256 i) external {
        if (lockIds.length == 0) return;
        try hp.deliverPlain(lockIds[i % lockIds.length]) {
            plain++;
        } catch {}
    }

    function refund(uint256 i) external {
        if (lockIds.length == 0) return;
        try hp.refund(lockIds[i % lockIds.length]) {
            refunds++;
        } catch {}
    }

    /// The owner of a stake hotkey swaps it: its stakers' stake, the contract's too if it held any
    /// there, follows (as swap_hotkey does), and locks naming the old one can't deliver to it.
    function swap(uint256 hk) external {
        uint256 k = hk % 2;
        bytes32 next = keccak256(abi.encode(stakeHotkeys[k], "swapped"));
        bytes32[] memory stakers = new bytes32[](4);
        for (uint256 i; i < 3; i++) {
            stakers[i] = hub.mapped(actors[i]);
        }
        stakers[3] = hp.self();
        hub.swapHotkey(NET, stakeHotkeys[k], next, stakers);
        stakeHotkeys[k] = next;
        allHotkeys.push(next);
    }

    function setRates(uint64 perTao, uint64 perAlpha) external {
        hub.setRates(perTao % 2e9, perAlpha % 2e9);
    }

    function wait(uint32 s) external {
        vm.warp(block.timestamp + s % 900);
    }
}

/// HashPayIn always holds exactly what it owes: the TAO of open TAO locks, and
/// on its own pool hotkey the alpha of open alpha locks, with none on any other hotkey (where a
/// hotkey swap could move it).
contract PayInInvariants is PayInSetup {
    PayInHandler private handler;

    function setUp() public {
        vm.warp(1_000_000);
        _deploy();
        handler = new PayInHandler(hp, hub);
    }

    function targetContracts() public view returns (address[] memory t) {
        t = new address[](1);
        t[0] = address(handler);
    }

    function invariant_holdsExactlyWhatItOwes() public view {
        uint256 tao;
        uint256 alpha;
        for (uint256 i; i < handler.lockCount(); i++) {
            (HashPayIn.Kind kind, HashPayIn.State state,,,, uint64 amount,,,,,,,,) = hp.locks(handler.lockIds(i));
            bool open = state == HashPayIn.State.Locked || state == HashPayIn.State.Revealed;
            if (!open) continue;
            if (kind == HashPayIn.Kind.TaoToGamma || kind == HashPayIn.Kind.Tao) tao += uint256(amount) * 1e9;
            else alpha += amount;
        }
        require(address(hp).balance == tao, "holds exactly the open TAO locks");
        require(hub.stake(2, hp.poolHotkey(), hp.self()) == alpha, "holds exactly the open alpha locks' on its hotkey");
        for (uint256 k; k < handler.hotkeyCount(); k++) {
            require(hub.stake(2, handler.allHotkeys(k), hp.self()) == 0, "no alpha on any other hotkey");
        }
    }

    function afterInvariant() public view {
        require(handler.lockCount() > 0 && handler.delivered() + handler.plain() + handler.refunds() > 0,
            "no lock paid out");
    }
}
