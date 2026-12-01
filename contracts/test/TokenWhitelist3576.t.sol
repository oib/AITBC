// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/CrossChainBridge.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract WhitelistMockToken is ERC20 {
    constructor() ERC20("Whitelist Token", "WLT") {
        _mint(msg.sender, 1_000_000 * 10**18);
    }
}

/// #3576 pins: addSupportedToken stored requiresWhitelist but nothing ever
/// read it — any address could bridge a token the owner configured as
/// whitelist-only. New surface: tokenWhitelist mapping + onlyOwner
/// setTokenWhitelisted + the initiateBridge check (empty whitelist fails
/// closed). Driven via low-level calls so the pins die behaviorally
/// against unfixed code.
contract TokenWhitelist3576Test is Test {
    CrossChainBridge public bridge;
    WhitelistMockToken public wlToken;
    WhitelistMockToken public wlToken2;
    WhitelistMockToken public openToken;
    address public feeRecipient = address(0x10);
    address public user = address(0x20);
    address public stranger = address(0xBEEF);
    address public recipient = address(0x30);
    uint256 constant TARGET_CHAIN = 1;

    function setUp() public {
        wlToken = new WhitelistMockToken();
        wlToken2 = new WhitelistMockToken();
        openToken = new WhitelistMockToken();
        bridge = new CrossChainBridge(feeRecipient);
        bridge.addSupportedToken(address(wlToken), 500_000 * 10**18, 0, true);
        bridge.addSupportedToken(address(wlToken2), 500_000 * 10**18, 0, true);
        bridge.addSupportedToken(address(openToken), 500_000 * 10**18, 0, false);

        wlToken.transfer(user, 1_000 * 10**18);
        wlToken2.transfer(user, 1_000 * 10**18);
        openToken.transfer(user, 1_000 * 10**18);
        openToken.transfer(stranger, 1_000 * 10**18);
    }

    function _addValidators() internal {
        bridge.addValidator(address(0xA1), 1);
        bridge.addValidator(address(0xA2), 1);
        bridge.addValidator(address(0xA3), 1);
    }

    function _setWhitelisted(address token, address account, bool allowed) internal returns (bool ok) {
        (ok, ) = address(bridge).call(
            abi.encodeWithSignature("setTokenWhitelisted(address,address,bool)", token, account, allowed)
        );
    }

    function _isWhitelisted(address token, address account) internal view returns (bool) {
        (bool ok, bytes memory data) = address(bridge).staticcall(
            abi.encodeWithSignature("tokenWhitelist(address,address)", token, account)
        );
        return ok && data.length >= 32 && abi.decode(data, (bool));
    }

    function _approve(address token, address from) internal {
        vm.prank(from);
        WhitelistMockToken(token).approve(address(bridge), type(uint256).max);
    }

    function _initiate(address token, address from) internal {
        _approve(token, from);
        vm.prank(from);
        bridge.initiateBridge(token, address(openToken), 100 * 10**18, TARGET_CHAIN, recipient);
    }

    function _initiateReverting(address token, address from) internal {
        _approve(token, from);
        vm.expectRevert("Sender not whitelisted for token");
        vm.prank(from);
        bridge.initiateBridge(token, address(openToken), 100 * 10**18, TARGET_CHAIN, recipient);
    }

    function test_UnlistedSenderCannotBridgeWhitelistToken() public {
        _addValidators();
        _initiateReverting(address(wlToken), user);
    }

    function test_WhitelistedSenderCanBridge() public {
        _addValidators();
        assertTrue(_setWhitelisted(address(wlToken), user, true), "setTokenWhitelisted must exist and succeed");
        assertTrue(_isWhitelisted(address(wlToken), user));
        _initiate(address(wlToken), user);
        assertEq(bridge.requestCounter(), 1);
    }

    function test_WhitelistIsPerToken() public {
        _addValidators();
        assertTrue(_setWhitelisted(address(wlToken), user, true));
        // Whitelisted on wlToken says nothing about wlToken2.
        _initiateReverting(address(wlToken2), user);
        // And the open token ignores the whitelist entirely.
        _initiate(address(openToken), stranger);
    }

    function test_DelistingSenderBlocksAgain() public {
        _addValidators();
        assertTrue(_setWhitelisted(address(wlToken), user, true));
        _initiate(address(wlToken), user);
        assertTrue(_setWhitelisted(address(wlToken), user, false));
        _initiateReverting(address(wlToken), user);
    }

    function test_SetTokenWhitelistedIsOwnerOnly() public {
        vm.prank(stranger);
        (bool ok, ) = address(bridge).call(
            abi.encodeWithSignature("setTokenWhitelisted(address,address,bool)", address(wlToken), stranger, true)
        );
        assertFalse(ok, "non-owner must not manage the whitelist");
        assertFalse(_isWhitelisted(address(wlToken), stranger));
    }

    function test_SetTokenWhitelistedRejectsUnsupportedToken() public {
        (bool ok, ) = address(bridge).call(
            abi.encodeWithSignature("setTokenWhitelisted(address,address,bool)", address(0xDEAD), user, true)
        );
        assertFalse(ok, "whitelist entries for unsupported tokens must revert");
    }

    function test_WhitelistUpdateEmitsEvent() public {
        vm.recordLogs();
        assertTrue(_setWhitelisted(address(wlToken), user, true));
        Vm.Log[] memory logs = vm.getRecordedLogs();
        bytes32 topic = keccak256("TokenWhitelistUpdated(address,address,bool)");
        bool found;
        for (uint256 i = 0; i < logs.length; i++) {
            if (logs[i].topics[0] == topic) {
                found = true;
                assertEq(logs[i].topics[1], bytes32(uint256(uint160(address(wlToken)))));
                assertEq(logs[i].topics[2], bytes32(uint256(uint160(user))));
            }
        }
        assertTrue(found, "TokenWhitelistUpdated must be emitted");
    }
}
