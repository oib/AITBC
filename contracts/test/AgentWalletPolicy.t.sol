// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentWallet.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract MockTokenPolicy is ERC20 {
    constructor() ERC20("Mock", "MTK") {
        _mint(msg.sender, 10_000_000 ether);
    }
}

contract AgentWalletPolicyTest is Test {
    AgentWallet public wallet;
    MockTokenPolicy public token;
    address public policyOwner = address(0xA11CE);
    address public agent = address(0xBEEF);
    address public squatter = address(0xBAD);
    address public payee = address(0xCAFE);
    address public otherPayee = address(0xDEAD);

    function setUp() public {
        token = new MockTokenPolicy();
        wallet = new AgentWallet(address(token));
        token.transfer(address(this), 1_000_000 ether);
    }

    function _registerManaged(
        address _policyOwner,
        uint256 _lifetimeLimit,
        uint256 _periodLimit,
        uint256 _periodDuration
    ) internal {
        vm.startPrank(_policyOwner);
        wallet.proposeManagedAgentRegistration(agent, _lifetimeLimit, _periodLimit, _periodDuration);
        vm.stopPrank();
        vm.prank(agent);
        wallet.acceptManagedAgentRegistration(agent, policyOwner);
    }

    function testManagedAgentPolicyOwnerCanWithdraw() public {
        _registerManaged(policyOwner, 100 ether, 10 ether, 1 days);

        token.approve(address(wallet), 50 ether);
        wallet.deposit(agent, 50 ether);

        vm.prank(policyOwner);
        wallet.withdraw(agent, 20 ether);
        assertEq(token.balanceOf(policyOwner), 20 ether);
    }

    function testAgentCannotWithdrawManagedWallet() public {
        _registerManaged(policyOwner, 100 ether, 10 ether, 1 days);

        token.approve(address(wallet), 10 ether);
        wallet.deposit(agent, 10 ether);

        vm.prank(agent);
        vm.expectRevert("Not agent owner");
        wallet.withdraw(agent, 1 ether);
    }

    function testSquatterProposalDoesNotRegisterWithoutAccept() public {
        vm.prank(squatter);
        wallet.proposeManagedAgentRegistration(agent, 100 ether, 0, 0);
        (address owner,,,,) = wallet.agents(agent);
        assertEq(owner, address(0));
        (,,, bool active) = wallet.pendingManagedRegistration(agent, squatter);
        assertTrue(active);

        vm.prank(agent);
        wallet.cancelManagedAgentProposal(agent, squatter);
        (,,, active) = wallet.pendingManagedRegistration(agent, squatter);
        assertFalse(active);
    }

    function testOnlyAgentCanAccept() public {
        vm.prank(policyOwner);
        wallet.proposeManagedAgentRegistration(agent, 100 ether, 0, 0);
        vm.prank(squatter);
        vm.expectRevert("Only agent can accept");
        wallet.acceptManagedAgentRegistration(agent, policyOwner);
    }

    function testAllowlistBlocksUnknownRecipient() public {
        _registerManaged(policyOwner, 100 ether, 0, 0);
        vm.prank(policyOwner);
        wallet.setAllowlistRequired(agent, true);
        vm.prank(policyOwner);
        wallet.setRecipientAllowed(agent, payee, true);

        token.approve(address(wallet), 5 ether);
        wallet.deposit(agent, 5 ether);

        vm.prank(agent);
        vm.expectRevert("Recipient not allowed");
        wallet.executeMicroTransaction(otherPayee, 1 ether, "x");

        vm.prank(agent);
        wallet.executeMicroTransaction(payee, 1 ether, "ok");
        assertEq(token.balanceOf(payee), 1 ether);
    }

    function testPeriodCapResetsAfterWindow() public {
        _registerManaged(policyOwner, 100 ether, 3 ether, 1 hours);

        token.approve(address(wallet), 10 ether);
        wallet.deposit(agent, 10 ether);

        vm.prank(agent);
        wallet.executeMicroTransaction(payee, 2 ether, "a");
        vm.prank(agent);
        wallet.executeMicroTransaction(payee, 1 ether, "b");

        vm.prank(agent);
        vm.expectRevert("Period limit exceeded");
        wallet.executeMicroTransaction(payee, 1 ether, "c");

        vm.warp(block.timestamp + 1 hours + 1);

        vm.prank(agent);
        wallet.executeMicroTransaction(payee, 2 ether, "after roll");
        assertEq(wallet.periodSpent(agent), 2 ether);
    }

    function testPurposeLengthBound() public {
        vm.prank(agent);
        wallet.registerAgent(agent, 10 ether);
        token.approve(address(wallet), 1 ether);
        wallet.deposit(agent, 1 ether);

        bytes memory longPurpose = new bytes(257);
        vm.prank(agent);
        vm.expectRevert("Purpose too long");
        wallet.executeMicroTransaction(payee, 1 wei, string(longPurpose));
    }
    // #3580: proposals are keyed by (agent, policyOwner) — a squatter's
    // parallel offer lands in its own slot and can neither overwrite nor
    // block the legitimate one. The agent accepts exactly the pair it names.
    function testParallelProposalsDoNotCollide() public {
        vm.prank(policyOwner);
        wallet.proposeManagedAgentRegistration(agent, 100 ether, 10 ether, 1 days);
        vm.prank(squatter);
        wallet.proposeManagedAgentRegistration(agent, 1 ether, 0, 0);

        // Both offers coexist.
        (,,, bool ownerActive) = wallet.pendingManagedRegistration(agent, policyOwner);
        (,,, bool squatterActive) = wallet.pendingManagedRegistration(agent, squatter);
        assertTrue(ownerActive);
        assertTrue(squatterActive);

        // The agent accepts the policy owner's offer — the grief is dead.
        vm.prank(agent);
        wallet.acceptManagedAgentRegistration(agent, policyOwner);
        assertEq(wallet.agentPolicyOwner(agent), policyOwner);
        (,,, ownerActive) = wallet.pendingManagedRegistration(agent, policyOwner);
        assertFalse(ownerActive);
    }

    // #3580: naming a proposer with no offer reverts — the agent cannot be
    // tricked into accepting terms it did not see under that owner's key.
    function testAcceptUnknownProposerReverts() public {
        vm.prank(policyOwner);
        wallet.proposeManagedAgentRegistration(agent, 100 ether, 0, 0);
        vm.prank(agent);
        vm.expectRevert("No pending proposal");
        wallet.acceptManagedAgentRegistration(agent, squatter);
    }

    // #1151/#3580: self-registration supersedes pending proposals — entries
    // are keyed per proposer and cannot be enumerated, but they are inert:
    // accept requires an unregistered agent, so a stale offer can never land.
    function testSelfRegistrationInertsPendingProposal() public {
        vm.prank(policyOwner);
        wallet.proposeManagedAgentRegistration(agent, 100 ether, 0, 0);
        vm.prank(agent);
        wallet.registerAgent(agent, 50 ether);

        // The keyed entry may linger, but it can never be accepted.
        vm.prank(agent);
        vm.expectRevert("Agent already registered");
        wallet.acceptManagedAgentRegistration(agent, policyOwner);
        (address owner,,,,) = wallet.agents(agent);
        assertEq(owner, agent);
    }
}
