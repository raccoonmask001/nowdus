// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

/// Test stand-ins for the Subtensor precompiles HashPayIn uses. The same `PrecompileMock` code is
/// placed (vm.etch) at each precompile address and forwards every call, with its caller, to one
/// `SubtensorHub` that keeps the state: stake, hotkey owners, Gamma deposits and Substrate TAO.
/// Not deployed anywhere: tests only.

interface VmDeal {
    function deal(address, uint256) external;
}

contract SubtensorHub {
    VmDeal private constant vm = VmDeal(address(uint160(uint256(keccak256("hevm cheat code")))));

    mapping(uint16 => mapping(bytes32 => mapping(bytes32 => uint256))) public stake; // netuid, hotkey, coldkey
    mapping(bytes32 => bytes32) public owner; // hotkey -> coldkey
    mapping(address => mapping(address => mapping(uint256 => uint256))) public allowance; // from, spender, netuid
    mapping(uint16 => mapping(bytes32 => uint256)) public gamma; // netuid, deposit hotkey -> balance
    mapping(uint16 => mapping(bytes32 => bytes32)) public gammaOwner;
    mapping(bytes32 => uint256) public tao; // Substrate accounts' TAO, in wei
    /// Gamma per TAO and per alpha, in parts per 1e9; 0 stops minting (Gamma off, or a stale price).
    uint256 public gammaPerTao = 1e9;
    uint256 public gammaPerAlpha = 1e9;
    /// Rao a stake move loses to rounding (share-based stake can round down).
    uint256 public moveLoss;
    /// Registrations of each netuid, and subnets being dissolved.
    mapping(uint16 => uint64) public registrations;
    mapping(uint16 => bool) public dissolving;

    function mapped(address a) public pure returns (bytes32) {
        return keccak256(abi.encodePacked("evm:", a));
    }

    function setRates(uint256 perTao, uint256 perAlpha) external {
        (gammaPerTao, gammaPerAlpha) = (perTao, perAlpha);
    }

    function addStake(uint16 netuid, bytes32 hotkey, bytes32 coldkey, uint256 amount) external {
        stake[netuid][hotkey][coldkey] += amount;
    }

    function setOwner(bytes32 hotkey, bytes32 coldkey) external {
        owner[hotkey] = coldkey;
    }

    function setMoveLoss(uint256 loss) external {
        moveLoss = loss;
    }

    function setDissolving(uint16 netuid, bool on) external {
        dissolving[netuid] = on;
    }

    /// The subnet is dissolved: its stakers' alpha is gone (paid out elsewhere), and the netuid is
    /// registered again, empty.
    function reregister(uint16 netuid, bytes32 hotkey, bytes32[] calldata stakers) external {
        for (uint256 i; i < stakers.length; i++) stake[netuid][hotkey][stakers[i]] = 0;
        registrations[netuid] += 1;
        dissolving[netuid] = false;
    }

    /// The owner swaps `oldHk` for `newHk`: every listed staker's stake on it moves along, as
    /// swap_hotkey does, and `oldHk` no longer exists.
    function swapHotkey(uint16 netuid, bytes32 oldHk, bytes32 newHk, bytes32[] calldata stakers) external {
        for (uint256 i; i < stakers.length; i++) {
            stake[netuid][newHk][stakers[i]] += stake[netuid][oldHk][stakers[i]];
            stake[netuid][oldHk][stakers[i]] = 0;
        }
        owner[newHk] = owner[oldHk];
        owner[oldHk] = 0;
    }

    // ---- forwarded calls; `caller` is whoever called the precompile ----

    function tryAssociateHotkey(address caller, bytes32 hotkey) external {
        if (owner[hotkey] == 0) owner[hotkey] = mapped(caller);
    }

    function approve(address caller, address spender, uint256 netuid, uint256 amount) external {
        allowance[caller][spender][netuid] = amount;
    }

    function transferStakeFrom(address caller, address from, address to, bytes32 hotkey, uint256 netuid, uint256 amount)
        external
    {
        require(allowance[from][caller][netuid] >= amount, "allowance");
        allowance[from][caller][netuid] -= amount;
        _move(uint16(netuid), hotkey, mapped(from), mapped(to), amount);
    }

    function transferStake(address caller, bytes32 coldkey, bytes32 hotkey, uint256 netuid, uint256 amount) external {
        _move(uint16(netuid), hotkey, mapped(caller), coldkey, amount);
    }

    /// Moves the caller's stake between two hotkeys on one subnet; both must exist.
    function moveStake(address caller, bytes32 fromHk, bytes32 toHk, uint256 netuid, uint256 amount) external {
        require(owner[fromHk] != 0 && owner[toHk] != 0 && fromHk != toHk, "hotkey");
        bytes32 ck = mapped(caller);
        require(stake[uint16(netuid)][fromHk][ck] >= amount, "stake");
        stake[uint16(netuid)][fromHk][ck] -= amount;
        stake[uint16(netuid)][toHk][ck] += amount > moveLoss ? amount - moveLoss : 0;
    }

    function credit(bytes32 coldkey) external payable {
        tao[coldkey] += msg.value;
    }

    function mintGamma(address caller, bytes32 hotkey, uint16 netuid, uint64 amount, uint64 minOut) external {
        uint256 out = uint256(amount) * gammaPerTao / 1e9;
        require(out > 0 && out >= minOut, "mint");
        require(caller.balance >= uint256(amount) * 1e9, "tao");
        vm.deal(caller, caller.balance - uint256(amount) * 1e9); // the TAO is spent
        _gamma(netuid, hotkey, mapped(caller), out);
    }

    function mintGammaWithStake(address caller, bytes32 origin, bytes32 hotkey, uint16 netuid, uint64 alpha, uint64 minOut)
        external
    {
        uint256 out = uint256(alpha) * gammaPerAlpha / 1e9;
        require(out > 0 && out >= minOut, "mint");
        bytes32 ck = mapped(caller);
        require(stake[netuid][origin][ck] >= alpha, "alpha");
        stake[netuid][origin][ck] -= alpha; // burned, no pool trade
        _gamma(netuid, hotkey, ck, out);
    }

    function transferGamma(address caller, bytes32 coldkey, bytes32 origin, bytes32 hotkey, uint16 netuid, uint64 amount)
        external
    {
        require(gammaOwner[netuid][origin] == mapped(caller) && gamma[netuid][origin] >= amount, "gamma");
        gamma[netuid][origin] -= amount;
        _gamma(netuid, hotkey, coldkey, amount);
    }

    function _gamma(uint16 netuid, bytes32 hotkey, bytes32 coldkey, uint256 amount) private {
        if (gammaOwner[netuid][hotkey] == 0) gammaOwner[netuid][hotkey] = coldkey;
        require(gammaOwner[netuid][hotkey] == coldkey, "deposit owner");
        gamma[netuid][hotkey] += amount;
    }

    function _move(uint16 netuid, bytes32 hotkey, bytes32 from, bytes32 to, uint256 amount) private {
        require(stake[netuid][hotkey][from] >= amount, "stake");
        stake[netuid][hotkey][from] -= amount;
        stake[netuid][hotkey][to] += amount;
    }
}

/// Placed at each precompile address; forwards to the hub.
contract PrecompileMock {
    SubtensorHub private immutable hub;

    constructor(SubtensorHub hub_) {
        hub = hub_;
    }

    // 0x80C
    function addressMapping(address a) external view returns (bytes32) {
        return hub.mapped(a);
    }

    // 0x804
    function tryAssociateHotkey(bytes32 hotkey) external {
        hub.tryAssociateHotkey(msg.sender, hotkey);
    }

    // 0x805
    function approve(address spender, uint256 netuid, uint256 amount) external {
        hub.approve(msg.sender, spender, netuid, amount);
    }

    function transferStakeFrom(address from, address to, bytes32 hotkey, uint256 netuid, uint256 toNetuid, uint256 amount)
        external
    {
        require(netuid == toNetuid);
        hub.transferStakeFrom(msg.sender, from, to, hotkey, netuid, amount);
    }

    function transferStake(bytes32 coldkey, bytes32 hotkey, uint256 netuid, uint256 toNetuid, uint256 amount)
        external
        payable
    {
        require(netuid == toNetuid);
        hub.transferStake(msg.sender, coldkey, hotkey, netuid, amount);
    }

    function moveStake(bytes32 fromHk, bytes32 toHk, uint256 netuid, uint256 toNetuid, uint256 amount) external payable {
        require(netuid == toNetuid);
        hub.moveStake(msg.sender, fromHk, toHk, netuid, amount);
    }

    function getStake(bytes32 hotkey, bytes32 coldkey, uint256 netuid) external view returns (uint256) {
        return hub.stake(uint16(netuid), hotkey, coldkey);
    }

    function getHotkeyOwner(bytes32 hotkey) external view returns (bool, bytes32) {
        bytes32 o = hub.owner(hotkey);
        return (o != 0, o);
    }

    // 0x803
    function getRegisteredSubnetCounter(uint16 netuid) external view returns (uint64) {
        return hub.registrations(netuid);
    }

    function isSubnetDissolving(uint16 netuid) external view returns (bool) {
        return hub.dissolving(netuid);
    }

    // 0x800
    function transfer(bytes32 coldkey) external payable {
        hub.credit{value: msg.value}(coldkey);
    }

    // 0x814
    function mintGamma(bytes32 hotkey, uint16 netuid, uint64 amount, uint64 minOut, bool, uint64) external {
        hub.mintGamma(msg.sender, hotkey, netuid, amount, minOut);
    }

    function mintGammaWithStake(bytes32 origin, bytes32 hotkey, uint16 netuid, uint64 alpha, uint64 minOut, bool, uint64)
        external
    {
        hub.mintGammaWithStake(msg.sender, origin, hotkey, netuid, alpha, minOut);
    }

    function transferGamma(bytes32 coldkey, bool, bytes32 origin, bool, bytes32 hotkey, uint16 netuid, uint64 amount)
        external
    {
        hub.transferGamma(msg.sender, coldkey, origin, hotkey, netuid, amount);
    }

    function getGammaDeposit(uint16 netuid, bytes32 hotkey)
        external
        view
        returns (bool, bytes32, uint64, bool, uint64, uint64)
    {
        bytes32 o = hub.gammaOwner(netuid, hotkey);
        return (o != 0, o, uint64(hub.gamma(netuid, hotkey)), false, 0, 0);
    }
}
