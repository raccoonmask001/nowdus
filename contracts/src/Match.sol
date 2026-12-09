// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {GammaPool} from "./GammaPool.sol";

interface IERC20 {
    function transfer(address to, uint256 value) external returns (bool);
    function transferFrom(address from, address to, uint256 value) external returns (bool);
}

/// Test B (the match), on one chain: a buyer escrows USDC for a subnet's Gamma; a seller
/// fills the order with alpha stake. In one transaction the contract pulls the seller's
/// alpha, burns it into Gamma (no trade in the subnet's pool), sends the Gamma to the
/// buyer's deposit, pays the seller the USDC minus the fee, and pays the fee to the
/// treasury. If any part fails, the whole transaction reverts.
contract Match is GammaPool {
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

    error FeeTooHigh();
    error OrderNotOpen();
    error NotBuyer();
    error TokenTransferFailed();

    constructor(IERC20 usdc_, address treasury_, uint16 feeBps_, bytes32 poolHotkey_) GammaPool(poolHotkey_) {
        if (feeBps_ > 1_000) revert FeeTooHigh();
        usdc = usdc_;
        treasury = treasury_;
        feeBps = feeBps_;
    }

    /// Escrows `amount` USDC (approve this contract first) for at least `minGamma` Gamma of
    /// `netuid`, to be delivered to `coldkey`'s deposit at `hotkey`.
    function placeOrder(uint16 netuid, bytes32 coldkey, bytes32 hotkey, uint128 amount, uint64 minGamma)
        external
        returns (uint256 id)
    {
        id = nextOrderId++;
        orders[id] = Order(msg.sender, netuid, true, coldkey, hotkey, amount, minGamma);
        if (!usdc.transferFrom(msg.sender, address(this), amount)) revert TokenTransferFailed();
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

        uint64 received = _pullStake(msg.sender, stakeHotkey, netuid, alpha);
        minted = _mintWithStake(stakeHotkey, netuid, received, o.minGamma);
        _sendGamma(o.coldkey, o.hotkey, netuid, minted);

        uint128 fee = uint128(uint256(o.usdc) * feeBps / BPS);
        uint128 toSeller = o.usdc - fee;
        _send(msg.sender, toSeller);
        if (fee > 0) _send(treasury, fee);

        emit Matched(id, msg.sender, stakeHotkey, received, minted, toSeller, fee);
    }

    function _send(address to, uint256 amount) private {
        if (!usdc.transfer(to, amount)) revert TokenTransferFailed();
    }
}
