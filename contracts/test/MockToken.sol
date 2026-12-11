// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import {Authorizable} from "./Authorizable.sol";

/// An ERC-20 for local tests; anyone can mint. With `returnsBool` false its transfers return
/// nothing (as USDT's do); `feeBps` burns a fee on every transfer. Like USDC and USDT it can be
/// paused and can blacklist addresses (anyone may, here), and a holder can sign a transfer for its
/// payee to carry out (EIP-3009). Never deploy outside a local chain.
contract MockToken is Authorizable {
    string public symbol;
    string public name;
    uint8 public immutable decimals;
    bool private immutable returnsBool;
    uint16 private immutable feeBps;
    uint256 public totalSupply;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;
    mapping(address => bool) public isBlacklisted;
    bool public paused;

    event Transfer(address indexed from, address indexed to, uint256 value);
    event Approval(address indexed owner, address indexed spender, uint256 value);

    constructor(string memory symbol_, uint8 decimals_, bool returnsBool_, uint16 feeBps_) {
        (symbol, name, decimals, returnsBool, feeBps) = (symbol_, symbol_, decimals_, returnsBool_, feeBps_);
    }

    function mint(address to, uint256 value) external {
        totalSupply += value;
        balanceOf[to] += value;
        emit Transfer(address(0), to, value);
    }

    function setBlacklisted(address who, bool on) external {
        isBlacklisted[who] = on;
    }

    function setPaused(bool on) external {
        paused = on;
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
        require(!paused && !isBlacklisted[from] && !isBlacklisted[to], "paused or blacklisted");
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

/// A token that makes a second lock from inside the first lock's transferFrom, moving coins only
/// for the inner one: without a guard the escrow would count that one deposit for both locks.
interface IEscrowLock {
    function lock(address token, bytes32 hashlock, address payee, uint128 amount, uint64 deadline)
        external
        payable
        returns (bytes32);
}

contract ReentrantToken {
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;
    bool private inside;

    function mint(address to, uint256 amount) external {
        balanceOf[to] += amount;
    }

    function approve(address spender, uint256 amount) external returns (bool) {
        allowance[msg.sender][spender] = amount;
        return true;
    }

    function transfer(address to, uint256 amount) external returns (bool) {
        balanceOf[msg.sender] -= amount;
        balanceOf[to] += amount;
        return true;
    }

    function transferFrom(address from, address to, uint256 amount) external returns (bool) {
        if (!inside) {
            inside = true;
            IEscrowLock(to).lock(address(this), keccak256("inner"), from, uint128(amount), uint64(block.timestamp + 600));
            inside = false;
            return true; // the outer transfer moves nothing
        }
        balanceOf[from] -= amount;
        balanceOf[to] += amount;
        return true;
    }
}
