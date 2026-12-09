// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {IGamma, IGAMMA_ADDRESS} from "./interfaces/IGamma.sol";
import {
    INeuron,
    IStakingV2,
    IAddressMapping,
    INEURON_ADDRESS,
    ISTAKING_ADDRESS,
    IADDRESS_MAPPING_ADDRESS
} from "./interfaces/ISubtensor.sol";

interface IERC20 {
    function transfer(address to, uint256 value) external returns (bool);
    function transferFrom(address from, address to, uint256 value) external returns (bool);
}

/// Test B (the match): a buyer escrows USDC for a subnet's Gamma; a seller fills the
/// order with alpha stake. In one transaction the contract pulls the seller's alpha,
/// burns it into Gamma (no trade in the subnet's pool), sends the Gamma to the buyer's
/// deposit, pays the seller the USDC minus the fee, and pays the fee to the treasury.
/// If any part fails, the whole transaction reverts.
contract Match {
    IGamma private constant GAMMA = IGamma(IGAMMA_ADDRESS);
    IStakingV2 private constant STAKING = IStakingV2(ISTAKING_ADDRESS);
    uint256 private constant BPS = 10_000;

    struct Order {
        address buyer; // EVM account that escrowed the USDC
        uint16 netuid; // the service subnet whose Gamma is wanted
        bool open;
        bytes32 coldkey; // owner of the receiving Gamma deposit
        bytes32 hotkey; // hotkey of the receiving Gamma deposit
        uint128 usdc; // escrowed amount (USDC base units)
        uint64 minGamma; // the buyer's price: at least this much Gamma for the USDC
    }

    IERC20 public immutable usdc;
    address public immutable treasury;
    uint16 public immutable feeBps;
    bytes32 public immutable poolHotkey; // owned on-chain by `self`
    bytes32 public immutable self; // this contract's mapped Substrate account

    uint256 public nextOrderId;
    mapping(uint256 => Order) public orders;

    event OrderPlaced(
        uint256 indexed id, address indexed buyer, uint16 netuid, bytes32 coldkey, bytes32 hotkey,
        uint128 usdc, uint64 minGamma
    );
    event OrderCancelled(uint256 indexed id);
    event Matched(
        uint256 indexed id, address indexed seller, bytes32 stakeHotkey, uint64 alphaBurned, uint64 gamma,
        uint128 usdcToSeller, uint128 fee
    );

    error PoolHotkeyNotOwned();
    error FeeTooHigh();
    error OrderNotOpen();
    error NotBuyer();
    error NoAlphaReceived();
    error NothingMinted();
    error TokenTransferFailed();

    constructor(IERC20 usdc_, address treasury_, uint16 feeBps_, bytes32 poolHotkey_) {
        if (feeBps_ > 1_000) revert FeeTooHigh();
        usdc = usdc_;
        treasury = treasury_;
        feeBps = feeBps_;
        poolHotkey = poolHotkey_;
        self = IAddressMapping(IADDRESS_MAPPING_ADDRESS).addressMapping(address(this));

        INeuron(INEURON_ADDRESS).tryAssociateHotkey(poolHotkey_);
        (bool exists, bytes32 owner) = STAKING.getHotkeyOwner(poolHotkey_);
        if (!exists || owner != self) revert PoolHotkeyNotOwned();
    }

    /// Escrows `amount` USDC (approve this contract first) for at least `minGamma` Gamma of
    /// `netuid`, to be delivered to `coldkey`'s deposit at `hotkey`.
    function placeOrder(uint16 netuid, bytes32 coldkey, bytes32 hotkey, uint128 amount, uint64 minGamma)
        external
        returns (uint256 id)
    {
        id = nextOrderId++;
        orders[id] = Order(msg.sender, netuid, true, coldkey, hotkey, amount, minGamma);
        _pull(msg.sender, amount);
        emit OrderPlaced(id, msg.sender, netuid, coldkey, hotkey, amount, minGamma);
    }

    /// Returns the escrowed USDC of an unfilled order to its buyer.
    function cancelOrder(uint256 id) external {
        Order storage o = orders[id];
        if (!o.open) revert OrderNotOpen();
        if (msg.sender != o.buyer) revert NotBuyer();
        o.open = false;
        _send(o.buyer, o.usdc);
        emit OrderCancelled(id);
    }

    /// Fills order `id` with `alpha` of the caller's stake on `stakeHotkey` (approve this
    /// contract for the order's subnet on the staking precompile first). The caller is paid
    /// the escrowed USDC minus the fee. Reverts if the alpha mints less than the order's minGamma.
    function fill(uint256 id, bytes32 stakeHotkey, uint64 alpha) external returns (uint64 minted) {
        Order storage o = orders[id];
        if (!o.open) revert OrderNotOpen();
        o.open = false;
        uint16 netuid = o.netuid;

        // 1. Pull the seller's alpha into this contract's mapped account (no pool trade).
        uint256 stakeBefore = STAKING.getStake(stakeHotkey, self, netuid);
        STAKING.transferStakeFrom(msg.sender, address(this), stakeHotkey, netuid, netuid, alpha);
        uint256 received = STAKING.getStake(stakeHotkey, self, netuid) - stakeBefore;
        if (received == 0 || received > type(uint64).max) revert NoAlphaReceived();

        // 2. Burn exactly that alpha into Gamma in the contract's own deposit.
        uint64 gammaBefore = poolBalance(netuid);
        GAMMA.mintGammaWithStake(stakeHotkey, poolHotkey, netuid, uint64(received), o.minGamma, false, 0);
        minted = poolBalance(netuid) - gammaBefore;
        if (minted == 0) revert NothingMinted();

        // 3. Send exactly the minted Gamma to the buyer's deposit.
        GAMMA.transferGamma(o.coldkey, true, poolHotkey, true, o.hotkey, netuid, minted);

        // 4. Pay the seller, and the fee to the treasury.
        uint128 fee = uint128(uint256(o.usdc) * feeBps / BPS);
        uint128 toSeller = o.usdc - fee;
        _send(msg.sender, toSeller);
        if (fee > 0) _send(treasury, fee);

        emit Matched(id, msg.sender, stakeHotkey, uint64(received), minted, toSeller, fee);
    }

    /// Gamma in the contract's own deposit on `netuid` (0 between fills).
    function poolBalance(uint16 netuid) public view returns (uint64 balance) {
        (, , balance, , , ) = GAMMA.getGammaDeposit(netuid, poolHotkey);
    }

    function _pull(address from, uint256 amount) private {
        if (!usdc.transferFrom(from, address(this), amount)) revert TokenTransferFailed();
    }

    function _send(address to, uint256 amount) private {
        if (!usdc.transfer(to, amount)) revert TokenTransferFailed();
    }
}
