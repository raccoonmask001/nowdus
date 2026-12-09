// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

/// An ERC-20 for local tests; anyone can mint. With `returnsBool` false its transfers return
/// nothing (as USDT's do); `feeBps` burns a fee on every transfer. Never deploy outside a local chain.
contract MockToken {
    string public symbol;
    uint8 public immutable decimals;
    bool private immutable returnsBool;
    uint16 private immutable feeBps;
    uint256 public totalSupply;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    event Transfer(address indexed from, address indexed to, uint256 value);
    event Approval(address indexed owner, address indexed spender, uint256 value);

    constructor(string memory symbol_, uint8 decimals_, bool returnsBool_, uint16 feeBps_) {
        (symbol, decimals, returnsBool, feeBps) = (symbol_, decimals_, returnsBool_, feeBps_);
    }

    function mint(address to, uint256 value) external {
        totalSupply += value;
        balanceOf[to] += value;
        emit Transfer(address(0), to, value);
    }

    function approve(address spender, uint256 value) external returns (bool) {
        allowance[msg.sender][spender] = value;
        emit Approval(msg.sender, spender, value);
        return true;
    }

    function transfer(address to, uint256 value) external returns (bool) {
        return _transfer(msg.sender, to, value);
    }

    function transferFrom(address from, address to, uint256 value) external returns (bool) {
        uint256 allowed = allowance[from][msg.sender];
        if (allowed != type(uint256).max) {
            require(allowed >= value, "allowance");
            allowance[from][msg.sender] = allowed - value;
        }
        return _transfer(from, to, value);
    }

    function _transfer(address from, address to, uint256 value) private returns (bool) {
        require(balanceOf[from] >= value, "balance");
        uint256 fee = value * feeBps / 10_000;
        balanceOf[from] -= value;
        balanceOf[to] += value - fee;
        totalSupply -= fee;
        emit Transfer(from, to, value - fee);
        if (!returnsBool) {
            assembly {
                return(0, 0)
            }
        }
        return true;
    }
}
