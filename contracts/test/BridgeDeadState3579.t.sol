// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/CrossChainBridge.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract MockToken3579 is ERC20 {
    constructor() ERC20("Mock Token", "MTK") {
        _mint(msg.sender, 1_000_000 * 10**18);
    }
}

/// #3579 pins: dead/misleading state and event drift on CrossChainBridge.
/// Every headline pin dies on the unfixed contract; the view pin decodes a
/// 16-word return so it reverts behaviorally unfixed (8-word return).
contract BridgeDeadState3579Test is Test {
    uint256 internal constant USER_PK = 0x2001;
    address internal constant FEE_RECIPIENT = address(0x10);

    CrossChainBridge internal bridge;
    MockToken3579 internal sourceToken;
    address internal user = vm.addr(USER_PK);
    address internal recipient = address(0x30);

    function setUp() public {
        sourceToken = new MockToken3579();
        bridge = new CrossChainBridge(FEE_RECIPIENT);
        bridge.addSupportedToken(address(sourceToken), 500_000 * 10**18, 100, false); // 1% fee
        bridge.addValidator(vm.addr(0x1001), 1);
        bridge.addValidator(vm.addr(0x1002), 1);
        sourceToken.transfer(user, 400_000 * 10**18);
    }

    function _initiate(uint256 amount) internal returns (uint256 requestId) {
        vm.startPrank(user);
        sourceToken.approve(address(bridge), type(uint256).max);
        requestId = bridge.initiateBridge(address(sourceToken), address(sourceToken), amount, 1, recipient);
        vm.stopPrank();
    }

    /// A zero fee recipient used to deploy fine and then brick every
    /// fee-bearing deposit at the fee forward. Must revert at construction.
    function test_constructor_rejects_zero_fee_recipient() public {
        vm.expectRevert();
        new CrossChainBridge(address(0));
    }

    /// Cancelling a request must roll its principal back out of
    /// totalBridgedAmount — cancelled volume is not bridged volume.
    function test_cancel_decrements_total_bridged_amount() public {
        uint256 amount = 10_000 * 10**18;
        uint256 requestId = _initiate(amount);

        assertEq(bridge.totalBridgedAmount(), amount, "principal counted at initiate");

        vm.warp(block.timestamp + bridge.BRIDGE_TIMEOUT() + 1);
        vm.prank(user);
        bridge.cancelBridge(requestId, "expired");

        assertEq(bridge.totalBridgedAmount(), 0, "cancelled volume still counted");
    }

    /// The fee was collected and kept by feeRecipient, so
    /// totalFeesCollected must NOT roll back on cancel.
    function test_cancel_keeps_collected_fees() public {
        uint256 amount = 10_000 * 10**18;
        uint256 fee = (amount * 100) / 10_000;
        uint256 requestId = _initiate(amount);

        vm.warp(block.timestamp + bridge.BRIDGE_TIMEOUT() + 1);
        vm.prank(user);
        bridge.cancelBridge(requestId, "expired");

        assertEq(bridge.totalFeesCollected(), fee, "collected fee was rolled back");
    }

    /// cancelBridge must not emit BridgeFailed — a refund is a cancellation,
    /// not a failure. The event itself is dead and deleted; the pin checks
    /// the raw topic so it compiles on both sides.
    function test_cancel_does_not_emit_bridge_failed() public {
        bytes32 failedTopic = keccak256("BridgeFailed(uint256,string)");
        uint256 requestId = _initiate(10_000 * 10**18);

        vm.warp(block.timestamp + bridge.BRIDGE_TIMEOUT() + 1);
        vm.recordLogs();
        vm.prank(user);
        bridge.cancelBridge(requestId, "expired");

        Vm.Log[] memory logs = vm.getRecordedLogs();
        for (uint256 i = 0; i < logs.length; i++) {
            assertTrue(logs[i].topics[0] != failedTopic, "cancel emitted BridgeFailed");
        }
    }

    /// getBridgeRequest must return the full request view: the pre-fix
    /// 8-word return hid targetToken, fee, sender, lock/unlock hashes and
    /// the lifecycle timestamps. Decoded via raw staticcall so the pin
    /// fails behaviorally (decode revert) on the 8-word unfixed ABI.
    function test_get_bridge_request_returns_full_view() public {
        uint256 requestId = _initiate(10_000 * 10**18);
        (bool ok, bytes memory data) = address(bridge).staticcall(
            abi.encodeWithSignature("getBridgeRequest(uint256)", requestId)
        );
        require(ok, "getBridgeRequest staticcall failed");
        require(data.length >= 16 * 32, "getBridgeRequest return truncated");

        (, , , uint256 amount, , , , , address targetToken, uint256 fee, address sender,,,,,) =
            abi.decode(data, (uint256, uint256, address, uint256, address, uint8, uint256, uint256,
                              address, uint256, address, bytes32, bytes32, uint256, uint256, uint256));
        assertEq(amount, 10_000 * 10**18);
        assertEq(targetToken, address(sourceToken));
        assertEq(fee, (10_000 * 10**18 * 100) / 10_000);
        assertEq(sender, user);
    }
}
