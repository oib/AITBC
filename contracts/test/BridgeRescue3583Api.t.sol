// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import "forge-std/Test.sol";
import "../contracts/AgentWallet.sol";
import "../contracts/CrossChainAtomicSwap.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract RescueMockToken is ERC20 {
    constructor() ERC20("Rescue Mock", "RMCK") {
        _mint(msg.sender, 1_000_000 * 10 ** 18);
    }
}

/// #3583 API pins: rescueUntrackedTokens is new surface — these compile
/// against the fixed ABI and fail to compile against the pre-#3583 one.
contract BridgeRescue3583ApiTest is Test {
    RescueMockToken payToken;
    RescueMockToken otherToken;

    AgentWallet agentWallet;
    CrossChainAtomicSwap atomicSwap;

    address owner = address(this);
    address agent = address(0xA);
    address funder = address(0xF);
    address participant = address(0xB);

    function setUp() public {
        payToken = new RescueMockToken();
        otherToken = new RescueMockToken();
        agentWallet = new AgentWallet(address(payToken));
        atomicSwap = new CrossChainAtomicSwap();

        payToken.transfer(funder, 10_000e18);
        payToken.transfer(participant, 10_000e18);
        otherToken.transfer(owner, 1_000e18);
    }

    // ---------- AgentWallet rescue ----------

    /// The owner can sweep only the UNTRACKED surplus: direct transfers
    /// and foreign tokens move; tracked agent balances never do.
    function test_AgentWalletRescueSweepsOnlySurplus() public {
        // Register + fund an agent through the real deposit path.
        vm.prank(agent);
        agentWallet.registerAgent(agent, 1_000e18);
        vm.startPrank(funder);
        payToken.approve(address(agentWallet), 100e18);
        agentWallet.deposit(agent, 100e18);
        vm.stopPrank();
        assertEq(agentWallet.totalAgentBalances(), 100e18);

        // Stranded sends: extra paymentToken + a foreign token.
        payToken.transfer(address(agentWallet), 50e18);
        otherToken.transfer(address(agentWallet), 10e18);

        // Non-owner cannot rescue.
        vm.prank(funder);
        vm.expectRevert();
        agentWallet.rescueUntrackedTokens(address(payToken), funder);

        // paymentToken sweep moves exactly the 50e18 surplus.
        uint256 walletBefore = payToken.balanceOf(address(agentWallet));
        agentWallet.rescueUntrackedTokens(address(payToken), owner);
        assertEq(payToken.balanceOf(address(agentWallet)), walletBefore - 50e18);
        ( , uint256 agentBalance, , , ) = agentWallet.agents(agent);
        assertEq(agentBalance, 100e18); // tracked intact
        assertEq(agentWallet.totalAgentBalances(), 100e18);

        // Foreign token: whole balance is untracked.
        agentWallet.rescueUntrackedTokens(address(otherToken), owner);
        assertEq(otherToken.balanceOf(address(agentWallet)), 0);

        // Nothing left to rescue.
        vm.expectRevert("Nothing to rescue");
        agentWallet.rescueUntrackedTokens(address(payToken), owner);
    }

    // ---------- CrossChainAtomicSwap rescue ----------

    /// Escrowed OPEN-swap funds are untouchable; only the surplus over
    /// tracked totals can be rescued — for ERC20 and native alike.
    function test_AtomicSwapRescueProtectsEscrowedFunds() public {
        bytes32 secret = bytes32(uint256(0xC0FFEE));
        bytes32 hashlock = sha256(abi.encodePacked(secret));
        uint256 timelock = block.timestamp + 1 hours;

        // One ERC20 swap escrowing 100 tokens, one native swap escrowing 7 ETH.
        vm.deal(funder, 20 ether);
        vm.startPrank(funder);
        payToken.approve(address(atomicSwap), 100e18);
        bytes32 erc20Id = atomicSwap.initiateSwap(participant, address(payToken), 100e18, hashlock, timelock);
        atomicSwap.initiateSwap{value: 7 ether}(participant, address(0), 7 ether, hashlock, timelock);
        vm.stopPrank();
        assertEq(atomicSwap.openTokenTotals(address(payToken)), 100e18);
        assertEq(atomicSwap.openNativeTotal(), 7 ether);

        // Stranded sends on top of the escrow.
        payToken.transfer(address(atomicSwap), 30e18);
        vm.deal(address(atomicSwap), 10 ether);

        // ERC20 rescue: only the 30e18 surplus.
        uint256 swapBefore = payToken.balanceOf(address(atomicSwap));
        atomicSwap.rescueUntrackedTokens(address(payToken), owner);
        assertEq(payToken.balanceOf(address(atomicSwap)), swapBefore - 30e18);
        assertEq(atomicSwap.openTokenTotals(address(payToken)), 100e18);

        // Native rescue: only the 3 ether surplus over the 7 escrowed.
        // (Sent to an EOA — the test contract has no receive().)
        uint256 ethBefore = address(atomicSwap).balance;
        atomicSwap.rescueUntrackedTokens(address(0), funder);
        assertEq(address(atomicSwap).balance, ethBefore - 3 ether);
        assertEq(atomicSwap.openNativeTotal(), 7 ether);

        // The escrowed swap still pays out in full.
        vm.prank(participant);
        atomicSwap.completeSwap(erc20Id, secret);
        assertEq(payToken.balanceOf(participant), 10_000e18 + 100e18);
    }

    /// After a swap settles, its escrow leaves the tracked total and a
    /// later direct send of the same asset becomes rescuable.
    function test_AtomicSwapRescueAfterSettle() public {
        bytes32 secret = bytes32(uint256(1));
        bytes32 hashlock = sha256(abi.encodePacked(secret));
        uint256 timelock = block.timestamp + 1 hours;

        vm.startPrank(funder);
        payToken.approve(address(atomicSwap), 40e18);
        bytes32 id = atomicSwap.initiateSwap(participant, address(payToken), 40e18, hashlock, timelock);
        vm.stopPrank();

        vm.prank(participant);
        atomicSwap.completeSwap(id, secret);
        assertEq(atomicSwap.openTokenTotals(address(payToken)), 0);

        // Contract now holds zero of this token; a fresh direct send is
        // fully untracked.
        payToken.transfer(address(atomicSwap), 5e18);
        atomicSwap.rescueUntrackedTokens(address(payToken), owner);
        assertEq(payToken.balanceOf(address(atomicSwap)), 0);
    }

}
