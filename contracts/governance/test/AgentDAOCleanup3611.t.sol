// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/AgentDAO.sol";
import "@openzeppelin/contracts/governance/TimelockController.sol";
import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/governance/utils/IVotes.sol";
import "./AgentDAO1117.t.sol";

/// #3611 pins: AgentDAO dead/misleading state is gone or wired —
/// proposalCount/getActiveProposals see real proposal ids, the proposal
/// bond refund target (proposer) is actually recorded, and the
/// voting/quorum getters read GovernorSettings storage / past supply
/// instead of shadowing constants.
contract AgentDAOCleanup3611Test is Test {
    using stdStorage for StdStorage;

    MockVotesToken token;
    TimelockController timelock;
    AgentDAO dao;
    address voter = address(0x11);

    function setUp() public {
        token = new MockVotesToken();
        address[] memory proposers = new address[](1);
        proposers[0] = address(this);
        address[] memory executors = new address[](1);
        executors[0] = address(0);
        timelock = new TimelockController(0, proposers, executors, address(this));
        dao = new AgentDAO(address(token), timelock);
        timelock.grantRole(timelock.PROPOSER_ROLE(), address(dao));

        token.mint(voter, 4_000e18);
        token.mint(address(0x99), 96_000e18);
        // #3586: timestamp clock — age checkpoints past clock()-1.
        vm.warp(block.timestamp + 10);
    }

    function _propose() internal returns (uint256 pid) {
        address[] memory targets = new address[](1);
        targets[0] = address(this);
        uint256[] memory values = new uint256[](1);
        bytes[] memory calldatas = new bytes[](1);
        calldatas[0] = "";
        vm.startPrank(voter);
        token.approve(address(dao), 1000e18);
        pid = dao.propose(targets, values, calldatas, "test", AgentDAO.ProposalType.PARAMETER_CHANGE);
        vm.stopPrank();
    }

    /// proposalCount and getActiveProposals must see the real OZ proposal
    /// hash id — the old counter stayed 0 and the 1..N id scan found
    /// nothing.
    function test_ProposalCountAndActiveProposalsTrackRealIds() public {
        uint256 pid = _propose();
        assertEq(dao.proposalCount(), 1);
        assertEq(dao.proposalIds(0), pid);

        uint256[] memory active = dao.getActiveProposals();
        // Pending until votingDelay elapses — warp past it, then the real
        // proposal id must show up (the old 1..proposalCount scan never
        // could, ids are hashes).
        assertEq(active.length, 0);
        vm.warp(block.timestamp + 90_000); // past the 86400s votingDelay
        active = dao.getActiveProposals();
        assertEq(active.length, 1);
        assertEq(active[0], pid);
    }

    /// The bond refund in execute() pays proposal.proposer — the field
    /// was never written before, so a successful execute refunded the
    /// bond to address(0). It must now record the actual proposer.
    function test_ProposerRecordedForBondRefund() public {
        uint256 pid = _propose();
        // proposals() public getter: proposer is the first returned field
        // (arrays/mappings are omitted from struct getters).
        (address proposer,,,,,,,,,,,,,) = dao.proposals(pid);
        assertEq(proposer, voter);
    }

    /// The votingDelay/votingPeriod/proposalThreshold overrides used to
    /// return hard-coded constants and shadow GovernorSettings storage.
    /// GovernorSettings setters are onlyGovernance and the _governanceCall
    /// queue can only be filled by a real executed proposal, so pin the
    /// storage backing directly: stdstore locates the slot each getter
    /// reads — impossible for a constant-returning override — and a write
    /// there must change the getter's answer.
    function test_SettingsStorageDrivesGovernanceParams() public {
        // #3586: delay/period are SECONDS on the token's timestamp clock
        // (~1d/7d wall-clock, same as the old ~7200/50400-block values).
        assertEq(dao.votingDelay(), 86_400);
        assertEq(dao.votingPeriod(), 604_800);
        assertEq(dao.proposalThreshold(), 1000e18);

        // stdstore locates the backing slot for each getter — impossible
        // for a constant-returning override. delay/period share a packed
        // slot, so enable_packed_slots lets checked_write preserve the
        // neighbouring field while verifying the getter reads the write.
        stdstore.target(address(dao)).sig(dao.votingDelay.selector).enable_packed_slots().checked_write(uint256(2 days));
        stdstore.target(address(dao)).sig(dao.votingPeriod.selector).enable_packed_slots().checked_write(uint256(3 days));
        stdstore.target(address(dao)).sig(dao.proposalThreshold.selector).checked_write(uint256(500e18));

        assertEq(dao.votingDelay(), 2 days);
        assertEq(dao.votingPeriod(), 3 days);
        assertEq(dao.proposalThreshold(), 500e18);
    }

    /// The old quorum() ignored its timepoint and used current
    /// totalSupply; GovernorVotesQuorumFraction reads getPastTotalSupply.
    /// Mint after the timepoint so the two answers diverge. #3586:
    /// timepoints are timestamps now — t = now keeps the setUp mints
    /// (strictly before t) in the past window while excluding the mint
    /// below (same timestamp, not strictly before).
    function test_QuorumUsesPastTotalSupply() public {
        uint256 t = block.timestamp;
        uint256 expected = (token.getPastTotalSupply(t) * 4) / 100;
        assertGt(expected, 0);

        token.mint(address(0x77), 50_000e18); // current supply grows, past does not
        assertEq(token.totalSupply(), 150_000e18);
        assertEq(dao.quorum(t), expected); // still the 100k-based quorum
    }
}
