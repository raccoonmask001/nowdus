// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {GammaPool} from "./GammaPool.sol";

/// Delivers Gamma of one service subnet to a user's deposit in one transaction.
///   payIn:          paid with TAO (test A, and a filler's pay-in delivery).
///   payInWithStake: paid with the caller's alpha, burned without a pool trade (a seller's
///                   delivery in a matched trade).
/// The contract mints into its own deposit and sends exactly what the mint added. If any
/// part fails, the whole transaction reverts.
contract PayIn is GammaPool {
    /// The service subnet whose Gamma this contract delivers.
    uint16 public immutable netuid;

    event PaidIn(
        address indexed payer, bytes32 indexed coldkey, bytes32 indexed hotkey, uint64 taoRao, uint64 gamma
    );
    event PaidInWithStake(
        address indexed payer,
        bytes32 indexed coldkey,
        bytes32 indexed hotkey,
        bytes32 stakeHotkey,
        uint64 alphaBurned,
        uint64 gamma
    );

    error NotWholeRao();
    error AmountTooLarge();

    constructor(uint16 netuid_, bytes32 poolHotkey_) GammaPool(poolHotkey_) {
        netuid = netuid_;
    }

    /// Mints Gamma with all the TAO sent and sends it to `coldkey`'s deposit at `hotkey`,
    /// opening it with no daily spend cap if needed. Reverts below `minGamma`.
    function payIn(bytes32 coldkey, bytes32 hotkey, uint64 minGamma) external payable returns (uint64 minted) {
        if (msg.value % WEI_PER_RAO != 0) revert NotWholeRao();
        uint256 rao = msg.value / WEI_PER_RAO;
        if (rao > type(uint64).max) revert AmountTooLarge();

        minted = _mintWithTao(netuid, uint64(rao), minGamma);
        _sendGamma(coldkey, hotkey, netuid, minted);
        emit PaidIn(msg.sender, coldkey, hotkey, uint64(rao), minted);
    }

    /// Burns `alpha` of the caller's stake on `stakeHotkey` (approve this contract on the
    /// staking precompile first) and sends the Gamma to `coldkey`'s deposit at `hotkey`.
    /// No trade happens in the subnet's pool. Reverts below `minGamma`.
    function payInWithStake(bytes32 coldkey, bytes32 hotkey, bytes32 stakeHotkey, uint64 alpha, uint64 minGamma)
        external
        returns (uint64 minted)
    {
        uint64 received = _pullStake(msg.sender, stakeHotkey, netuid, alpha);
        minted = _mintWithStake(stakeHotkey, netuid, received, minGamma);
        _sendGamma(coldkey, hotkey, netuid, minted);
        emit PaidInWithStake(msg.sender, coldkey, hotkey, stakeHotkey, received, minted);
    }
}
