// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/CrossChainBridge.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract ActivationMockToken is ERC20 {
    constructor() ERC20("Activation Token", "ACT") {
        _mint(msg.sender, 10_000_000 * 10**18);
    }
}

/// #3577 pins: CrossChainBridge had no per-token/per-chain deactivation —
/// isActive was hard-coded true at add time and only a whole-bridge pause
/// stopped deposits to a dead target. Re-adding also pushed duplicate
/// list entries. New surface: setTokenActive/setChainActive (owner-only,
/// events) + upsert-in-place on re-add. Driven via low-level calls so the
/// pins die behaviorally against unfixed code.
contract TokenChainActivation3577Test is Test {
    CrossChainBridge public bridge;
    ActivationMockToken public token;
    ActivationMockToken public token2;
    address public owner;
    address public stranger = address(0xBEEF);

    uint256 constant CHAIN_BSC = 56;

    function setUp() public {
        owner = address(this);
        token = new ActivationMockToken();
        token2 = new ActivationMockToken();
        bridge = new CrossChainBridge(address(0x10));
        bridge.addSupportedToken(address(token), 1_000_000 * 10**18, 0, false);
        bridge.addSupportedChain(CHAIN_BSC, CrossChainBridge.ChainType.BSC, "bsc", address(0), 3);
    }

    function _setTokenActive(address token_, bool active) internal returns (bool ok) {
        (ok, ) = address(bridge).call(abi.encodeWithSignature("setTokenActive(address,bool)", token_, active));
    }

    function _setChainActive(uint256 chainId, bool active) internal returns (bool ok) {
        (ok, ) = address(bridge).call(abi.encodeWithSignature("setChainActive(uint256,bool)", chainId, active));
    }

    function _isTokenActive(address token_) internal view returns (bool) {
        (, bool isActive, , , ) = bridge.supportedTokens(token_);
        return isActive;
    }

    function _isChainActive(uint256 chainId) internal view returns (bool) {
        (, , , bool isActive, , ) = bridge.supportedChains(chainId);
        return isActive;
    }

    function test_DeactivatedTokenBlocksDeposits() public {
        assertTrue(_setTokenActive(address(token), false), "setTokenActive must exist and succeed");
        assertFalse(_isTokenActive(address(token)));
        vm.expectRevert("Token not supported");
        bridge.initiateBridge(address(token), address(token2), 1, CHAIN_BSC, address(0x30));
    }

    function test_DeactivatedChainBlocksDeposits() public {
        assertTrue(_setChainActive(CHAIN_BSC, false), "setChainActive must exist and succeed");
        assertFalse(_isChainActive(CHAIN_BSC));
        vm.expectRevert("Chain not supported");
        bridge.initiateBridge(address(token), address(token2), 1, CHAIN_BSC, address(0x30));
    }

    function test_ReactivationRestoresDeposits() public {
        assertTrue(_setTokenActive(address(token), false));
        assertTrue(_setTokenActive(address(token), true));
        assertTrue(_isTokenActive(address(token)));
        assertTrue(_setChainActive(CHAIN_BSC, false));
        assertTrue(_setChainActive(CHAIN_BSC, true));
        assertTrue(_isChainActive(CHAIN_BSC));
    }

    function test_ReaddTokenDoesNotDuplicateListEntry() public {
        bridge.addSupportedToken(address(token2), 500, 10, false);
        bridge.addSupportedToken(address(token2), 900, 25, true); // re-add: update in place
        // Only two token entries ever pushed (token + token2); index 2 must revert.
        vm.expectRevert();
        bridge.supportedTokenAddresses(2);
        // Config was updated, not duplicated.
        (, , uint256 limit, uint256 fee, bool whitelist) = bridge.supportedTokens(address(token2));
        assertEq(limit, 900);
        assertEq(fee, 25);
        assertTrue(whitelist);
    }

    function test_ReaddChainDoesNotDuplicateListEntry() public {
        bridge.addSupportedChain(137, CrossChainBridge.ChainType.POLYGON, "polygon", address(0), 2);
        bridge.addSupportedChain(137, CrossChainBridge.ChainType.POLYGON, "polygon-v2", address(0x99), 5);
        // Entries: chain 1 (constructor), 56, 137 — index 3 must revert.
        vm.expectRevert();
        bridge.supportedChainIds(3);
        (uint256 id, , string memory name, , address bridgeContract, uint256 blockTime) = bridge.supportedChains(137);
        assertEq(id, 137);
        assertEq(name, "polygon-v2");
        assertEq(bridgeContract, address(0x99));
        assertEq(blockTime, 5);
    }

    function test_SetActiveRejectsUnknownAndNonOwner() public {
        // Unknown token/chain: the call must fail (missing function also
        // fails unfixed — this is the guard half of the pin pair).
        assertFalse(_setTokenActive(address(0xDEAD), false));
        assertFalse(_setChainActive(999999, false));
        vm.prank(stranger);
        (bool ok, ) = address(bridge).call(abi.encodeWithSignature("setTokenActive(address,bool)", address(token), false));
        assertFalse(ok, "non-owner setTokenActive must revert");
        vm.prank(stranger);
        (ok, ) = address(bridge).call(abi.encodeWithSignature("setChainActive(uint256,bool)", CHAIN_BSC, false));
        assertFalse(ok, "non-owner setChainActive must revert");
    }
}
