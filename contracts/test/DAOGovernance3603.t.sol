// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DAOGovernance.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract T3603Token is ERC20 {
    constructor() ERC20("T", "T") { _mint(msg.sender, 1_000_000e18); }
}

/**
 * Pins issue #3603 (AUDIT-CT-GOV-DAOGOV-LIVE-STAKE-VOTE-WEIGHT-1):
 * castVote must weigh votes by stake held before the proposal's start
 * block while the quorum base stays fixed at creation.
 *
 * #3587 already ported the block-snapshot rule (lastStakeBlock <
 * startBlock) — these pins prove the residual is closed:
 *   - post-start stake cannot add voting weight (same-block edge incl.)
 *   - unstake -> restake after start is still rejected
 *   - a top-up after start forfeits the vote entirely: amount grows ONLY
 *     via stake(), which bumps lastStakeBlock and disqualifies the voter,
 *     so weight can never exceed the start snapshot
 *   - vote -> initiateUnstake stays locked until the proposal ends
 *   - pre-start stake votes with its live amount, which can only shrink
 *     (initiateUnstake) while the voter stays eligible
 *   - quorum stays frozen at the creation snapshot in BOTH drift
 *     directions (post-start stake growth, mid-vote unbonding)
 *
 * Quorum-denominator analysis — why creation-snapshot is correct and no
 * live-totalStaked fix is needed: the electorate is defined by the block
 * snapshot; only stake held before startBlock can ever vote. totalStaked
 * at creation is therefore the correct (and only tractable — stakers is
 * an unenumerable mapping) denominator. A live denominator would count
 * post-start stake that cannot vote and would be flash-stake
 * manipulable. Stake arriving after creation was never in this
 * proposal's electorate — identical semantics to AITBCVoting's
 * creation-snapshotted quorumRequired and standard checkpoint
 * governance. The "low-stake window" exploit fails because stake that
 * grew after creation has no claim on the proposal, while every staker
 * present at creation keeps full voting power.
 *
 * Regional residual closed in this change: council membership is now
 * snapshotted at creation (proposalCouncilMembers — the same rule
 * DAOGovernanceEnhanced applies in #3590). Previously castVote checked
 * LIVE membership, so mid-vote grants/removals could sway a regional
 * tally whose quorum was already frozen at the creation member count.
 */
contract DAOGovernance3603Test is Test {
    T3603Token token;
    DAOGovernance gov;
    string region = "eu";

    address alice = makeAddr("alice");
    address bob = makeAddr("bob");
    address carol = makeAddr("carol");
    address dave = makeAddr("dave");

    uint256 constant STAKE = 80e18;

    function setUp() public {
        token = new T3603Token();
        gov = new DAOGovernance(address(token), 1e18);
        address[4] memory actors = [alice, bob, carol, dave];
        for (uint256 i; i < 4; ++i) {
            token.transfer(actors[i], 200e18);
            vm.startPrank(actors[i]);
            token.approve(address(gov), type(uint256).max);
            gov.stake(STAKE);
            vm.stopPrank();
        }
        // totalStaked = 320e18 -> global quorum snapshot = 32e18.
    }

    /// Advance exactly one block. block.number must be read into a local
    /// first — inlining it in vm.roll() reads a stale value under via_ir.
    function _rollOne() internal {
        uint256 bn = block.number;
        vm.roll(bn + 1);
    }

    /// Roll to the block right after the proposal's startBlock.
    function _afterStart(uint256 id) internal {
        (, , , , , , , , uint256 startBlock, , , , , ) = gov.proposals(id);
        vm.roll(startBlock + 1);
    }

    /// Global proposal; rolls one block so setUp stakes predate startBlock.
    function _globalProp(uint256 period) internal returns (uint256 id) {
        _rollOne();
        vm.prank(alice);
        id = gov.createProposal("", "h", period);
    }

    /// (forVotes, againstVotes, quorum) out of the proposals getter.
    function _propFields(uint256 id)
        internal
        view
        returns (uint256 forV, uint256 againstV, uint256 quorum)
    {
        (
            ,
            ,
            ,
            ,
            uint256 fv,
            uint256 av,
            ,
            ,
            ,
            ,
            ,
            uint256 q,
            ,
        ) = gov.proposals(id);
        return (fv, av, q);
    }

    function _onlyQuorum(uint256 id) internal view returns (uint256 q) {
        (, , q) = _propFields(id);
    }

    function _freshStaker(string memory name, uint256 amount)
        internal
        returns (address who)
    {
        who = makeAddr(name);
        token.transfer(who, amount);
        vm.startPrank(who);
        token.approve(address(gov), type(uint256).max);
        gov.stake(amount);
        vm.stopPrank();
    }

    // --- stake-weight snapshot pins ---

    /// Same-block edge: stake and createProposal in one block.number —
    /// lastStakeBlock == startBlock must still reject (strict <).
    function test_StakeInSameBlockAsCreationCannotVote() public {
        _rollOne();
        uint256 snap = block.number;
        address late = _freshStaker("late", 90e18);
        vm.prank(alice);
        uint256 id = gov.createProposal("", "h", 2 days);

        (, , , , , , , , uint256 startBlock, , , , , ) = gov.proposals(id);
        assertEq(startBlock, snap);
        (, , , , uint256 lateLastStakeBlock, ) = gov.stakers(late);
        assertEq(lateLastStakeBlock, startBlock);

        vm.prank(late);
        vm.expectRevert("Stake after snapshot");
        gov.castVote(id, true);
        // bob's setUp stake is in an earlier block -> eligible.
        vm.prank(bob);
        gov.castVote(id, true);
    }

    /// Strictly-later block: stake after the proposal exists cannot vote.
    function test_StakeAfterStartCannotVote() public {
        uint256 id = _globalProp(2 days);
        _afterStart(id);
        address late = _freshStaker("late", 90e18);

        vm.prank(late);
        vm.expectRevert("Stake after snapshot");
        gov.castVote(id, true);
        vm.prank(bob);
        gov.castVote(id, true);
    }

    /// Full exit mid-vote then re-entry: the re-stake bumps lastStakeBlock
    /// past startBlock, so the same capital cannot vote on the open prop.
    function test_UnstakeRestakeAfterStartStillRejected() public {
        uint256 id = _globalProp(30 days); // MAX_VOTING_PERIOD spans unbond
        vm.prank(carol);
        gov.initiateUnstake(STAKE); // no vote yet -> no lock
        vm.warp(block.timestamp + gov.unbondingPeriod() + 1);
        vm.prank(carol);
        gov.completeUnstake();
        _afterStart(id);
        vm.prank(carol);
        gov.stake(STAKE); // lastStakeBlock now > startBlock
        vm.prank(carol);
        vm.expectRevert("Stake after snapshot");
        gov.castVote(id, true);
        vm.prank(bob);
        gov.castVote(id, true);
    }

    /// Top-up after start disqualifies the voter outright — weight can
    /// never exceed the snapshot because the only growth path (stake())
    /// forfeits eligibility for this proposal.
    function test_TopUpAfterStartForfeitsVote() public {
        uint256 id = _globalProp(2 days);
        _afterStart(id);
        vm.prank(bob);
        gov.stake(10e18); // amount 80 -> 90, lastStakeBlock > startBlock
        (uint256 bobAmount, , , , , ) = gov.stakers(bob);
        assertEq(bobAmount, 90e18);
        vm.prank(bob);
        vm.expectRevert("Stake after snapshot");
        gov.castVote(id, true);
    }

    /// castVote locks the voter's stake via votingLockUntil = endTime:
    /// initiateUnstake reverts until the proposal ends, then releases.
    function test_VoteThenUnstakeLockedUntilEnd() public {
        uint256 id = _globalProp(2 days);
        vm.prank(bob);
        gov.castVote(id, true);
        // The tally recorded bob's full pre-start weight up front.
        (uint256 forV,,) = _propFields(id);
        assertEq(forV, STAKE);
        vm.prank(bob);
        vm.expectRevert("Voting lock active");
        gov.initiateUnstake(STAKE);
        vm.warp(block.timestamp + 2 days + 1);
        vm.prank(bob);
        gov.initiateUnstake(STAKE);
    }

    /// Weight is the live amount at vote time — which can only have
    /// SHRUNK since the snapshot (a pre-vote unbond is honest weight).
    function test_WeightIsLiveAmountNeverAboveSnapshot() public {
        uint256 id = _globalProp(2 days);
        vm.prank(alice);
        gov.initiateUnstake(30e18); // 80 -> 50 before she votes
        vm.prank(alice);
        gov.castVote(id, true);
        (uint256 forV,,) = _propFields(id);
        assertEq(forV, 50e18); // not the 80e18 she held at creation
    }

    // --- quorum snapshot pins (both drift directions) ---

    /// Post-creation stake growth must not move the frozen quorum, and
    /// the grown stake cannot vote — the #3603 exploit closed end-to-end.
    function test_QuorumFrozenAtCreationDespiteStakeGrowth() public {
        uint256 id = _globalProp(2 days);
        assertEq(_onlyQuorum(id), 32e18); // 320e18 * 10%

        _afterStart(id);
        token.transfer(carol, 500e18); // top up her liquid balance first
        vm.prank(carol);
        gov.stake(500e18); // totalStaked 320 -> 820e18
        assertEq(gov.totalStaked(), 820e18);
        assertEq(_onlyQuorum(id), 32e18); // frozen

        vm.prank(carol);
        vm.expectRevert("Stake after snapshot");
        gov.castVote(id, true);

        // Remaining pre-start stake clears quorum and executes.
        vm.prank(alice);
        gov.castVote(id, true);
        vm.prank(bob);
        gov.castVote(id, true);
        vm.prank(dave);
        gov.castVote(id, true);
        vm.warp(block.timestamp + 2 days + gov.executionDelay() + 1);
        gov.executeProposal(id);
    }

    /// Mid-vote unbonding shrinks live totalStaked but must not shrink
    /// the quorum — the liveness-conservative direction stays frozen.
    function test_QuorumFrozenDespiteMidVoteUnbond() public {
        uint256 id = _globalProp(2 days);
        assertEq(_onlyQuorum(id), 32e18);

        vm.prank(carol);
        gov.initiateUnstake(STAKE);
        vm.prank(dave);
        gov.initiateUnstake(STAKE);
        assertEq(gov.totalStaked(), 160e18);
        assertEq(_onlyQuorum(id), 32e18); // still the creation snapshot

        // alice + bob = 160e18 still clears the frozen 32e18 quorum.
        vm.prank(alice);
        gov.castVote(id, true);
        vm.prank(bob);
        gov.castVote(id, true);
        vm.warp(block.timestamp + 2 days + gov.executionDelay() + 1);
        gov.executeProposal(id);
    }

    /// A live-totalStaked quorum denominator would be griefable: post-start
    /// stake cannot vote but WOULD inflate a live quorum past the remaining
    /// electorate. Frozen quorum stays reachable for pre-start stake.
    function test_FrozenQuorumImmuneToPostStartStakeGrief() public {
        uint256 id = _globalProp(2 days);
        _afterStart(id);
        token.transfer(carol, 3000e18);
        vm.prank(carol);
        gov.stake(2100e18); // totalStaked 320 -> 2420e18; she cannot vote
        // Live quorum would be 242e18 > the 240e18 pre-start electorate;
        // the frozen 32e18 quorum must still let them execute.
        vm.prank(alice);
        gov.castVote(id, true);
        vm.prank(bob);
        gov.castVote(id, true);
        vm.prank(dave);
        gov.castVote(id, true);
        vm.warp(block.timestamp + 2 days + gov.executionDelay() + 1);
        gov.executeProposal(id); // must NOT revert "Quorum not reached"
    }

    /// Conversely a live denominator would SHRINK with mid-vote unbonding,
    /// letting a token-weight below the creation quorum pass. Frozen quorum
    /// keeps the bar at the snapshot.
    function test_FrozenQuorumRejectsShrunkenLiveDenominator() public {
        uint256 id = _globalProp(2 days);
        // carol + dave exit fully; alice keeps only 20e18 of her 80e18.
        vm.prank(carol);
        gov.initiateUnstake(STAKE);
        vm.prank(dave);
        gov.initiateUnstake(STAKE);
        vm.prank(alice);
        gov.initiateUnstake(60e18);
        // totalStaked now 100e18 -> live quorum would be 10e18.
        assertEq(gov.totalStaked(), 100e18);
        // alice votes with her shrunken 20e18 weight: below frozen 32e18,
        // above a hypothetical live 10e18.
        vm.prank(alice);
        gov.castVote(id, true);
        vm.warp(block.timestamp + 2 days + gov.executionDelay() + 1);
        vm.expectRevert("Quorum not reached");
        gov.executeProposal(id);
    }

    // --- regional council: weight = 1, membership snapshotted ---

    function _council3() internal {
        vm.startPrank(address(this));
        gov.setRegionalCouncilMember(region, alice, true);
        gov.setRegionalCouncilMember(region, bob, true);
        gov.setRegionalCouncilMember(region, dave, true);
        vm.stopPrank();
    }

    /// Council weight is one vote per member regardless of token stake.
    function test_RegionalWeightIsOneNotStake() public {
        _council3();
        _rollOne();
        vm.prank(alice);
        uint256 id = gov.createProposal(region, "h", 2 days);
        // 3 members * 10% = 0 -> floored to 1.
        assertEq(_onlyQuorum(id), 1);

        vm.prank(bob);
        gov.castVote(id, true);
        (uint256 forV,,) = _propFields(id);
        assertEq(forV, 1); // bob's 80e18 stake -> ONE council vote

        // Staked non-member cannot vote on a regional proposal.
        vm.prank(carol);
        vm.expectRevert("Not a council member");
        gov.castVote(id, true);
    }

    /// #3603 die-unfixed pin: a member granted AFTER creation is not in
    /// the electorate snapshot and cannot vote (live check allowed it).
    function test_CouncilMemberAddedMidVoteCannotVote() public {
        vm.startPrank(address(this));
        gov.setRegionalCouncilMember(region, alice, true);
        gov.setRegionalCouncilMember(region, bob, true);
        vm.stopPrank();
        _rollOne();
        vm.prank(alice);
        uint256 id = gov.createProposal(region, "h", 2 days);

        vm.prank(address(this));
        gov.setRegionalCouncilMember(region, carol, true); // mid-vote grant
        vm.prank(carol);
        vm.expectRevert("Not a council member");
        gov.castVote(id, true);

        vm.prank(bob); // creation member still votes
        gov.castVote(id, true);
    }

    /// #3603 die-unfixed pin: a member REMOVED mid-vote keeps their
    /// creation-snapshot vote (live check used to strip it).
    function test_CouncilMemberRemovedMidVoteKeepsVote() public {
        _council3();
        _rollOne();
        vm.prank(alice);
        uint256 id = gov.createProposal(region, "h", 2 days);

        vm.prank(address(this));
        gov.setRegionalCouncilMember(region, bob, false); // mid-vote removal
        vm.prank(bob);
        gov.castVote(id, true); // must NOT revert — snapshot admits him
        (uint256 forV,,) = _propFields(id);
        assertEq(forV, 1);
    }
}
