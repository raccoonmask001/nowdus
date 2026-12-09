// SPDX-License-Identifier: MIT
pragma solidity ^0.8.0;

// Subsets of the Subtensor precompile interfaces, with signatures copied from
// precompiles/src/solidity/{neuron,stakingV2,addressMapping}.sol at release 498.

address constant INEURON_ADDRESS = 0x0000000000000000000000000000000000000804;
address constant ISTAKING_ADDRESS = 0x0000000000000000000000000000000000000805;
address constant IADDRESS_MAPPING_ADDRESS = 0x000000000000000000000000000000000000080C;

interface INeuron {
    /// Makes the caller's mapped account the owner of `hotkey` if it has no owner yet.
    /// Succeeds without changing anything if another coldkey already owns it.
    function tryAssociateHotkey(bytes32 hotkey) external;
}

interface IStakingV2 {
    function transferStake(
        bytes32 destination_coldkey,
        bytes32 hotkey,
        uint256 origin_netuid,
        uint256 destination_netuid,
        uint256 amount
    ) external payable;

    function transferStakeFrom(
        address sourceAddress,
        address destinationAddress,
        bytes32 hotkey,
        uint256 originNetuid,
        uint256 destinationNetuid,
        uint256 amount
    ) external;

    function approve(address spenderAddress, uint256 netuid, uint256 absoluteAmount) external;

    function allowance(address sourceAddress, address spenderAddress, uint256 netuid)
        external
        view
        returns (uint256);

    function getStake(bytes32 hotkey, bytes32 coldkey, uint256 netuid) external view returns (uint256);

    function getHotkeyOwner(bytes32 hotkey) external view returns (bool exists, bytes32 owner);
}

interface IAddressMapping {
    function addressMapping(address target_address) external view returns (bytes32);
}

// From precompiles/src/solidity/balanceTransfer.sol at release 498.
address constant IBALANCE_TRANSFER_ADDRESS = 0x0000000000000000000000000000000000000800;

interface IBalanceTransfer {
    /// Sends msg.value (TAO) from the caller to the Substrate account `data`.
    function transfer(bytes32 data) external payable;
}
