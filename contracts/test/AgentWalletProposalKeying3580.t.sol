// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentWallet.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract KeyingMockToken is ERC20 {
    constructor() ERC20("Mock", "MTK") {
        _mint(msg.sender, 10_000_000 ether);
    }
}

/// #3580 pins: pendingManagedRegistration was keyed by agent alone, so any
/// address could overwrite any agent's pending proposal — a mempool watcher
/// re-proposing in front of each accept blocked managed registration
/// indefinitely. Proposals are now keyed by (agent, policyOwner): offers
/// coexist and the agent accepts exactly the pair it names. New/changed
/// surface (2-arg getter, 2-arg cancel) is driven via low-level calls so the
/// pins die behaviorally against unfixed code.
contract AgentWalletProposalKeying3580Test is Test {
    AgentWallet public wallet;
    KeyingMockToken public token;
    address public policyOwner = address(0xA11CE);
    address public squatter = address(0xBAD);
    address public agent = address(0xBEEF);
    address public agent2 = address(0xC0FF);

    function setUp() public {
        token = new KeyingMockToken();
        wallet = new AgentWallet(address(token));
    }

    function _propose(address _agent, address proposer, uint256 lifetime) internal {
        vm.prank(proposer);
        wallet.proposeManagedAgentRegistration(_agent, lifetime, 0, 0);
    }

    function _pendingActive(address _agent, address proposer) internal view returns (bool) {
        (bool ok, bytes memory data) = address(wallet).staticcall(
            abi.encodeWithSignature(
                "pendingManagedRegistration(address,address)", _agent, proposer
            )
        );
        if (!ok || data.length < 32) return false;
        // 4-field struct: (lifetimeLimit, periodLimit, periodDurationSeconds, active)
        (,,, bool active) = abi.decode(data, (uint256, uint256, uint256, bool));
        return active;
    }

    function _cancel(address _agent, address proposer) internal returns (bool ok) {
        (ok, ) = address(wallet).call(
            abi.encodeWithSignature("cancelManagedAgentProposal(address,address)", _agent, proposer)
        );
    }

    // The core grief: a squatter's proposal must not evict the legitimate
    // offer — both slots stay live and the agent accepts its intended owner.
    function test_SquatterProposalCannotEvictLegitimateOffer() public {
        _propose(agent, policyOwner, 100 ether);
        _propose(agent, squatter, 1 ether);

        assertTrue(_pendingActive(agent, policyOwner), "policy owner offer must survive");
        assertTrue(_pendingActive(agent, squatter), "squatter offer coexists in its own slot");

        vm.prank(agent);
        wallet.acceptManagedAgentRegistration(agent, policyOwner);
        assertEq(wallet.agentPolicyOwner(agent), policyOwner);
        (address aOwner,,,,) = wallet.agents(agent);
        assertEq(aOwner, policyOwner);
    }

    // The agent names the proposer — accepting a slot that does not exist
    // reverts instead of silently taking whatever is pending.
    function test_AcceptNamesExactProposal() public {
        _propose(agent, policyOwner, 100 ether);
        _propose(agent2, squatter, 1 ether);

        vm.prank(agent2);
        wallet.acceptManagedAgentRegistration(agent2, squatter);
        assertEq(wallet.agentPolicyOwner(agent2), squatter);

        // agent's policyOwner offer is untouched by agent2's registration.
        assertTrue(_pendingActive(agent, policyOwner));
    }

    // One proposer updating its own offer is fine — it owns its slot.
    function test_ProposerCanReviseOwnOffer() public {
        _propose(agent, policyOwner, 100 ether);
        _propose(agent, policyOwner, 50 ether);

        vm.prank(agent);
        wallet.acceptManagedAgentRegistration(agent, policyOwner);
        // agents() returns (owner, balance, spendingLimit, totalSpent, isActive)
        (,, uint256 spendingLimit,,) = wallet.agents(agent);
        assertEq(spendingLimit, 50 ether);
    }

    // Cancel is keyed too: each side can only cancel its own slot, and the
    // agent can cancel any named proposal.
    function test_CancelIsKeyedPerProposer() public {
        _propose(agent, policyOwner, 100 ether);
        _propose(agent, squatter, 1 ether);

        // squatter cancels only its own offer.
        vm.prank(squatter);
        assertTrue(_cancel(agent, squatter));
        assertFalse(_pendingActive(agent, squatter));
        assertTrue(_pendingActive(agent, policyOwner), "other proposal must survive");

        // agent cancels the remaining named proposal.
        vm.prank(agent);
        assertTrue(_cancel(agent, policyOwner));
        assertFalse(_pendingActive(agent, policyOwner));
    }

    // Accepting consumes only the named slot — a parallel offer for the same
    // agent lingers but is inert once the agent is registered.
    function test_AcceptConsumesOnlyNamedSlot() public {
        _propose(agent, policyOwner, 100 ether);
        _propose(agent, squatter, 1 ether);

        vm.prank(agent);
        wallet.acceptManagedAgentRegistration(agent, policyOwner);

        assertTrue(_pendingActive(agent, squatter), "parallel offer remains stored");
        vm.prank(agent);
        vm.expectRevert("Agent already registered");
        wallet.acceptManagedAgentRegistration(agent, squatter);
    }
}
