// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentCommunication.sol";

/// #3571 pins: the #1123 global inbox cap had no per-sender quota, so one
/// spammer could fill all MAX_INBOX slots of any recipient's inbox.
contract AgentCommQuota3571Test is Test {
    AgentCommunication comm;
    address recipient = address(0xB);
    address spammer = address(0x5);

    function setUp() public {
        comm = new AgentCommunication();
    }

    function _sendFrom(address sender, uint256 n) internal {
        for (uint256 i = 0; i < n; i++) {
            vm.prank(sender);
            comm.sendMessage(recipient, "spam");
        }
    }

    /// One sender must not be able to push more than
    /// MAX_MESSAGES_PER_SENDER messages into a single inbox. Unfixed, the
    /// 11th send succeeds (the inbox still has room), so this dies.
    function test_spammer_capped_at_per_sender_quota() public {
        _sendFrom(spammer, 10);
        vm.prank(spammer);
        vm.expectRevert("Sender quota exceeded");
        comm.sendMessage(recipient, "spam");
    }

    /// The quota is per (sender, recipient-inbox): another sender can still
    /// deliver to the same inbox after the spammer is capped.
    function test_quota_is_per_sender_not_global() public {
        _sendFrom(spammer, 10);
        _sendFrom(address(0x6), 10);
        vm.prank(recipient);
        assertEq(comm.getMessages().length, 20);
    }

    /// clearInbox wipes the message array the quota is derived from, so the
    /// sender's quota resets with it.
    function test_clear_inbox_resets_sender_quota() public {
        _sendFrom(spammer, 10);
        vm.prank(recipient);
        comm.clearInbox();
        _sendFrom(spammer, 10);
        vm.prank(recipient);
        assertEq(comm.getMessages().length, 10);
    }

    /// Guard: the global MAX_INBOX cap still binds — ten senders at quota
    /// fill it exactly, and the next message reverts "Inbox full".
    function test_global_inbox_cap_still_binds() public {
        for (uint256 s = 0; s < 10; s++) {
            _sendFrom(address(uint160(0x100 + s)), 10);
        }
        vm.prank(address(0x200));
        vm.expectRevert("Inbox full");
        comm.sendMessage(recipient, "overflow");
    }
}
