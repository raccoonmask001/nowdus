// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {Authorizable} from "./Authorizable.sol";

/// An ERC-20 for public testnets, standing in for USDC, USDT and DAI where no faucet gives them.
/// Anyone can mint, up to 10,000 coins a call: it is its own faucet. Unlike MockToken it has no
/// pause, no blacklist and no fee, so no one else can stop the tests. Like USDC, a holder can sign a
/// transfer for its payee to carry out (EIP-3009). Test money only.
contract TestToken is Authorizable {
    string public symbol;
    string public name;
    uint8 public immutable decimals;
    uint256 public totalSupply;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    event Transfer(address indexed from, address indexed to, uint256 value);
    event Approval(address indexed owner, address indexed spender, uint256 value);

    constructor(string memory symbol_, uint8 decimals_) {
        (symbol, name, decimals) = (symbol_, string.concat("Test ", symbol_), decimals_);
    }

    function mint(address to, uint256 value) external {
        require(value <= 10_000 * 10 ** decimals, "at most 10,000 a call");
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

    function _tokenName() internal view override returns (string memory) {
        return name;
    }

    function _authorizedTransfer(address from, address to, uint256 value) internal override {
        _transfer(from, to, value);
    }

    function _transfer(address from, address to, uint256 value) private returns (bool) {
        require(balanceOf[from] >= value, "balance");
        balanceOf[from] -= value;
        balanceOf[to] += value;
        emit Transfer(from, to, value);
        return true;
    }
}
