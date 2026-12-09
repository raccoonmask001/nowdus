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

/// Shared by PayIn and Match: a contract that mints Gamma into its own deposit at a
/// pool hotkey it owns on-chain, then sends exactly what each mint added to a user.
abstract contract GammaPool {
    IGamma internal constant GAMMA = IGamma(IGAMMA_ADDRESS);
    IStakingV2 internal constant STAKING = IStakingV2(ISTAKING_ADDRESS);
    uint256 internal constant WEI_PER_RAO = 1e9;

    /// The hotkey of the contract's own deposits; owned on-chain by `self`, so no other
    /// coldkey can open a deposit at it.
    bytes32 public immutable poolHotkey;
    /// This contract's mapped Substrate account (the coldkey the precompiles act as).
    bytes32 public immutable self;

    error PoolHotkeyNotOwned();
    error NoAlphaReceived();
    error NothingMinted();

    /// Claims `poolHotkey_`. `tryAssociateHotkey` succeeds without effect when another
    /// coldkey already owns the hotkey, so the owner is checked afterwards.
    constructor(bytes32 poolHotkey_) {
        poolHotkey = poolHotkey_;
        self = IAddressMapping(IADDRESS_MAPPING_ADDRESS).addressMapping(address(this));
        INeuron(INEURON_ADDRESS).tryAssociateHotkey(poolHotkey_);
        (bool exists, bytes32 owner) = STAKING.getHotkeyOwner(poolHotkey_);
        if (!exists || owner != self) revert PoolHotkeyNotOwned();
    }

    /// Gamma held in the contract's own deposit on `netuid` (0 between operations).
    function poolBalance(uint16 netuid) public view returns (uint64 balance) {
        (, , balance, , , ) = GAMMA.getGammaDeposit(netuid, poolHotkey);
    }

    /// Pulls `alpha` of `from`'s stake on `hotkey` (same subnet, no pool trade); `from` must
    /// have approved this contract on the staking precompile. Returns the alpha received,
    /// which can be up to 1 rao less than asked because of stake-share rounding.
    function _pullStake(address from, bytes32 hotkey, uint16 netuid, uint64 alpha)
        internal
        returns (uint64 received)
    {
        uint256 before = STAKING.getStake(hotkey, self, netuid);
        STAKING.transferStakeFrom(from, address(this), hotkey, netuid, netuid, alpha);
        uint256 got = STAKING.getStake(hotkey, self, netuid) - before;
        if (got == 0 || got > type(uint64).max) revert NoAlphaReceived();
        received = uint64(got);
    }

    /// Buys alpha with `rao` TAO in the pool and burns it into the contract's deposit.
    function _mintWithTao(uint16 netuid, uint64 rao, uint64 minGamma) internal returns (uint64 minted) {
        uint64 before = poolBalance(netuid);
        GAMMA.mintGamma(poolHotkey, netuid, rao, minGamma, false, 0);
        minted = poolBalance(netuid) - before;
        if (minted == 0) revert NothingMinted();
    }

    /// Burns `alpha` of the contract's stake on `stakeHotkey` into its deposit (no pool trade).
    function _mintWithStake(bytes32 stakeHotkey, uint16 netuid, uint64 alpha, uint64 minGamma)
        internal
        returns (uint64 minted)
    {
        uint64 before = poolBalance(netuid);
        GAMMA.mintGammaWithStake(stakeHotkey, poolHotkey, netuid, alpha, minGamma, false, 0);
        minted = poolBalance(netuid) - before;
        if (minted == 0) revert NothingMinted();
    }

    /// Sends `amount` from the contract's deposit to `coldkey`'s deposit at `hotkey`.
    function _sendGamma(bytes32 coldkey, bytes32 hotkey, uint16 netuid, uint64 amount) internal {
        GAMMA.transferGamma(coldkey, true, poolHotkey, true, hotkey, netuid, amount);
    }
}
