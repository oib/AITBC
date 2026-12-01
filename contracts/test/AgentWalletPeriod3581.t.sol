// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentWallet.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract MockToken3581 is ERC20 {
    constructor() ERC20("Mock", "MTK") {
        _mint(msg.sender, 10_000_000 ether);
    }
}

contract AgentWalletPeriod3581Test is Test {
    AgentWallet public wallet;
    MockToken3581 public token;
    address public policyOwner = address(0xA11CE);
    address public agent = address(0xBEEF);
    address public payee = address(0xCAFE);

    function setUp() public {
        token = new MockToken3581();
        wallet = new AgentWallet(address(token));
    }

    // #3581: periodLimit > 0 with periodDurationSeconds == 0 silently becomes
    // a second lifetime cap — the period window never rolls.
    function testProposeRejectsLimitWithoutDuration() public {
        vm.prank(policyOwner);
        vm.expectRevert("Period limit and duration must both be set or both be zero");
        wallet.proposeManagedAgentRegistration(agent, 100 ether, 10 ether, 0);
    }

    function testProposeRejectsDurationWithoutLimit() public {
        vm.prank(policyOwner);
        vm.expectRevert("Period limit and duration must both be set or both be zero");
        wallet.proposeManagedAgentRegistration(agent, 100 ether, 0, 1 days);
    }

    // Guards: both-zero and both-nonzero remain valid proposals.
    function testProposeAllowsBothZero() public {
        vm.prank(policyOwner);
        wallet.proposeManagedAgentRegistration(agent, 100 ether, 0, 0);
        (,,, bool active) = wallet.pendingManagedRegistration(agent, policyOwner);
        assertTrue(active);
    }

    function testProposeAllowsBothNonzero() public {
        vm.prank(policyOwner);
        wallet.proposeManagedAgentRegistration(agent, 100 ether, 10 ether, 1 days);
        (,,, bool active) = wallet.pendingManagedRegistration(agent, policyOwner);
        assertTrue(active);
    }

    // #3581: agents().owner must name the same authority AgentRegistered
    // reports — the policy owner, not the agent key.
    function testManagedAgentOwnerIsPolicyOwner() public {
        vm.prank(policyOwner);
        wallet.proposeManagedAgentRegistration(agent, 100 ether, 10 ether, 1 days);
        vm.prank(agent);
        wallet.acceptManagedAgentRegistration(agent, policyOwner);

        (address owner,,,,) = wallet.agents(agent);
        assertEq(owner, policyOwner);
        assertEq(wallet.agentPolicyOwner(agent), policyOwner);
    }

    // The mismatch used to let a period cap masquerade as a lifetime cap:
    // with the fix the mismatched proposal cannot exist, so a managed agent
    // with a real period cap still rolls its window.
    function testManagedPeriodCapStillRolls() public {
        vm.prank(policyOwner);
        wallet.proposeManagedAgentRegistration(agent, 100 ether, 3 ether, 1 hours);
        vm.prank(agent);
        wallet.acceptManagedAgentRegistration(agent, policyOwner);

        token.approve(address(wallet), 10 ether);
        wallet.deposit(agent, 10 ether);

        vm.prank(agent);
        wallet.executeMicroTransaction(payee, 3 ether, "a");
        vm.prank(agent);
        vm.expectRevert("Period limit exceeded");
        wallet.executeMicroTransaction(payee, 1 wei, "b");

        vm.warp(block.timestamp + 1 hours + 1);
        vm.prank(agent);
        wallet.executeMicroTransaction(payee, 1 ether, "after roll");
        assertEq(wallet.periodSpent(agent), 1 ether);
    }
}
