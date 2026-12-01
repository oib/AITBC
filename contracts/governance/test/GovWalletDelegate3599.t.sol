// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/AgentDAO.sol";
import "../src/GovernanceAgentWallet.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import "@openzeppelin/contracts/token/ERC20/extensions/ERC20Votes.sol";
import "@openzeppelin/contracts/utils/cryptography/EIP712.sol";
import "@openzeppelin/contracts/governance/TimelockController.sol";

/// Real delegation-based votes token — unlike the MockVotesToken in
/// AgentDAO1117.t.sol (whose delegate() is a no-op and whose power is just
/// the balance), an undelegated balance here has ZERO voting power, which
/// is exactly the live-token behaviour #3599 describes.
/// #3586: clock()/CLOCK_MODE() overridden to the timestamp mode — the
/// production AITBCGovernanceToken is timestamp-clock, so AgentDAO's
/// delay/period constants are seconds and tests must vm.warp().
contract RealVotesToken is ERC20Votes {
    constructor() ERC20("Real Votes", "VRS") EIP712("Real Votes", "1") {}

    function clock() public view override returns (uint48) {
        return uint48(block.timestamp);
    }

    // solhint-disable-next-line func-name-mixedcase
    function CLOCK_MODE() public view override returns (string memory) {
        return "mode=timestamp&from=default";
    }

    function mint(address to, uint256 amount) external {
        _mint(to, amount);
    }
}

/**
 * Pins issue #3599: GovernanceAgentWallet held governance tokens but had
 * no way to delegate them, so under any ERC20Votes token its AgentDAO vote
 * weight was 0 — castVote reverted "No voting power" while
 * getVotingPower() reported the full balance.
 */
contract GovWalletDelegate3599Test is Test {
    event DelegationUpdated(address indexed delegatee);

    RealVotesToken token;
    TimelockController timelock;
    AgentDAO dao;
    GovernanceAgentWallet wallet;

    address owner = makeAddr("owner");
    address proposer = makeAddr("proposer");
    address filler = makeAddr("filler");

    function setUp() public {
        token = new RealVotesToken();
        address[] memory proposers = new address[](1);
        proposers[0] = address(this);
        address[] memory executors = new address[](1);
        executors[0] = address(0);
        timelock = new TimelockController(0, proposers, executors, address(this));
        dao = new AgentDAO(address(token), timelock);
        timelock.grantRole(timelock.PROPOSER_ROLE(), address(dao));

        vm.prank(owner);
        wallet = new GovernanceAgentWallet(
            owner, GovernanceAgentWallet.AgentRole.PROVIDER, address(dao), address(token)
        );

        // wallet 1000e18 (< 5% of 36000e18 supply cap even after the
        // reputation bonus), proposer above the 1000e18 threshold, filler
        // carries quorum supply.
        token.mint(address(wallet), 1000e18);
        token.mint(proposer, 5000e18);
        token.mint(filler, 30000e18);
        vm.startPrank(proposer);
        token.delegate(proposer);
        token.approve(address(dao), 10000e18);
        vm.stopPrank();
        // Checkpoints must be strictly before any proposal snapshot —
        // #3586: timestamp clock, warp so clock()-1 reads them.
        vm.warp(block.timestamp + 10);
    }

    uint256 private _propSeq;

    function _propose() internal returns (uint256 pid) {
        address[] memory targets = new address[](1);
        targets[0] = address(this);
        uint256[] memory values = new uint256[](1);
        bytes[] memory calldatas = new bytes[](1);
        calldatas[0] = "";
        // Distinct description per call — identical params hash to the
        // same proposalId and the second propose reverts as a duplicate.
        vm.prank(proposer);
        pid = dao.propose(
            targets, values, calldatas,
            string(abi.encodePacked("test", ++_propSeq)),
            AgentDAO.ProposalType.PARAMETER_CHANGE
        );
    }

    function _activateAndEquip() internal {
        // Register the wallet and give it enough DAO reputation to pass
        // the wallet's own vote gate (default min 100).
        vm.prank(owner);
        wallet.registerWithDAO();
        dao.updateAgentReputation(address(wallet), 200);
    }

    function test_UndelegatedBalanceHasZeroPowerAndVoteReverts() public {
        // The audit repro: full balance, zero delegated power.
        assertEq(token.balanceOf(address(wallet)), 1000e18);
        assertEq(token.getVotes(address(wallet)), 0);
        assertEq(wallet.getVotingPower(), 0);

        _activateAndEquip();
        uint256 pid = _propose();
        vm.warp(block.timestamp + 90_000); // past the 86400s votingDelay

        vm.prank(owner);
        vm.expectRevert("No voting power");
        wallet.castVote(pid, true, "undelegated");
    }

    function test_DelegateVotesEnablesWalletVote() public {
        _activateAndEquip();

        // Non-owner cannot move the wallet's delegation.
        vm.prank(proposer);
        vm.expectRevert();
        wallet.delegateVotes(proposer);

        // Owner delegates the wallet's tokens to itself. The delegation
        // checkpoint must land strictly before the proposal snapshot, so
        // delegate first, warp, then propose.
        vm.expectEmit(true, false, false, true);
        emit DelegationUpdated(address(wallet));
        vm.prank(owner);
        wallet.delegateVotes(address(wallet));
        assertEq(token.getVotes(address(wallet)), 1000e18);
        assertEq(wallet.getVotingPower(), 1000e18);

        vm.warp(block.timestamp + 10);
        uint256 pid = _propose();
        vm.warp(block.timestamp + 90_000); // past the 86400s votingDelay

        vm.prank(owner);
        wallet.castVote(pid, true, "delegated");

        (, uint256 forVotes, ) = dao.proposalVotes(pid);
        assertGt(forVotes, 0);
    }
}
