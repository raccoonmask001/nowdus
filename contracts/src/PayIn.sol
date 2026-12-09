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

/// Test A (pay in): a payer sends TAO and, in one transaction, the contract mints
/// Gamma for one service subnet into its own deposit and sends exactly the minted
/// amount to a user's deposit. If any part fails, the whole transaction reverts.
contract PayIn {
    IGamma private constant GAMMA = IGamma(IGAMMA_ADDRESS);
    uint256 private constant WEI_PER_RAO = 1e9;

    /// The service subnet whose Gamma this contract mints.
    uint16 public immutable netuid;
    /// The hotkey of the contract's own deposit; owned on-chain by `self`.
    bytes32 public immutable poolHotkey;
    /// This contract's mapped Substrate account (the coldkey the precompiles act as).
    bytes32 public immutable self;

    event PaidIn(
        address indexed payer,
        bytes32 indexed coldkey,
        bytes32 indexed hotkey,
        uint64 taoRao,
        uint64 gamma
    );

    error PoolHotkeyNotOwned();
    error NotWholeRao();
    error AmountTooLarge();
    error NothingMinted();

    /// Claims `poolHotkey_` for this contract, so no other coldkey can open a deposit at it.
    /// Reverts if another coldkey already owns it.
    constructor(uint16 netuid_, bytes32 poolHotkey_) {
        netuid = netuid_;
        poolHotkey = poolHotkey_;
        self = IAddressMapping(IADDRESS_MAPPING_ADDRESS).addressMapping(address(this));

        INeuron(INEURON_ADDRESS).tryAssociateHotkey(poolHotkey_);
        (bool exists, bytes32 owner) = IStakingV2(ISTAKING_ADDRESS).getHotkeyOwner(poolHotkey_);
        if (!exists || owner != self) revert PoolHotkeyNotOwned();
    }

    /// Mints Gamma with all the TAO sent and sends exactly what was minted to
    /// `coldkey`'s deposit at `hotkey`, opening it with no daily spend cap if needed.
    /// Reverts below `minGamma` (gamma units, 10^9 per US dollar).
    function payIn(bytes32 coldkey, bytes32 hotkey, uint64 minGamma)
        external
        payable
        returns (uint64 minted)
    {
        if (msg.value % WEI_PER_RAO != 0) revert NotWholeRao();
        uint256 rao = msg.value / WEI_PER_RAO;
        if (rao > type(uint64).max) revert AmountTooLarge();

        uint64 before = poolBalance();
        GAMMA.mintGamma(poolHotkey, netuid, uint64(rao), minGamma, false, 0);
        minted = poolBalance() - before;
        if (minted == 0) revert NothingMinted();

        GAMMA.transferGamma(coldkey, true, poolHotkey, true, hotkey, netuid, minted);
        emit PaidIn(msg.sender, coldkey, hotkey, uint64(rao), minted);
    }

    /// Gamma held in the contract's own deposit (0 between pay-ins).
    function poolBalance() public view returns (uint64 balance) {
        (, , balance, , , ) = GAMMA.getGammaDeposit(netuid, poolHotkey);
    }
}
