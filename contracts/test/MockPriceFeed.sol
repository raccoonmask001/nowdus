// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

/// A Chainlink-style price feed for local tests: the read functions of AggregatorV3Interface. Its
/// deployer sets the answer, and can date it back to test a stale feed.
contract MockPriceFeed {
    // forge-lint: disable-next-line(screaming-snake-case-immutable)
    uint8 public immutable decimals;
    // forge-lint: disable-next-line(screaming-snake-case-immutable)
    address public immutable owner;
    int256 internal answer;
    uint256 internal updatedAt;
    uint80 internal round;

    constructor(uint8 decimals_, int256 answer_) {
        decimals = decimals_;
        owner = msg.sender;
        _set(answer_, block.timestamp);
    }

    function setAnswer(int256 answer_) external {
        require(msg.sender == owner, "owner only");
        _set(answer_, block.timestamp);
    }

    function setUpdatedAt(uint256 updatedAt_) external {
        require(msg.sender == owner, "owner only");
        updatedAt = updatedAt_;
    }

    function _set(int256 answer_, uint256 at) internal {
        answer = answer_;
        updatedAt = at;
        round += 1;
    }

    function latestRoundData()
        external
        view
        returns (uint80 roundId, int256 answer_, uint256 startedAt, uint256 updatedAt_, uint80 answeredInRound)
    {
        return (round, answer, updatedAt, updatedAt, round);
    }
}
