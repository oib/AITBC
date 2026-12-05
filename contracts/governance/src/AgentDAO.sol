// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/governance/Governor.sol";
import "@openzeppelin/contracts/governance/extensions/GovernorSettings.sol";
import "@openzeppelin/contracts/governance/extensions/GovernorCountingSimple.sol";
import "@openzeppelin/contracts/governance/extensions/GovernorVotes.sol";
import "@openzeppelin/contracts/governance/extensions/GovernorVotesQuorumFraction.sol";
import "@openzeppelin/contracts/governance/extensions/GovernorTimelockControl.sol";
import "@openzeppelin/contracts/governance/TimelockController.sol";
import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/access/Ownable.sol";

/**
 * @title AgentDAO
 * @dev Decentralized Autonomous Organization for AITBC governance
 * @notice Implements token-weighted voting with snapshot security and agent integration
 */
contract AgentDAO is
    Governor,
    GovernorSettings,
    GovernorCountingSimple,
    GovernorVotes,
    GovernorVotesQuorumFraction,
    GovernorTimelockControl,
    Ownable
{
    // Voting parameters — SECONDS, matching the governance token's
    // timestamp clock (#3586). The Governor reads delay/period in the
    // token's clock() units; AITBCGovernanceToken now implements IVotes
    // with CLOCK_MODE=timestamp, so these are wall-clock seconds.
    // 86400 / 604800 seconds ≈ 1 / 7 days — the same wall-clock the
    // #3596 block-height values (7200 / 50400 blocks at ~12s) targeted.
    uint256 private constant VOTING_DELAY = 86_400;
    uint256 private constant VOTING_PERIOD = 604_800;
    uint256 private constant PROPOSAL_THRESHOLD = 1000e18; // 1000 tokens
    uint256 private constant QUORUM_PERCENTAGE = 4; // 4%
    uint256 private constant MAX_VOTING_POWER_PERCENTAGE = 5; // 5% max per address

    // Proposal types
    enum ProposalType {
        PARAMETER_CHANGE,
        PROTOCOL_UPGRADE,
        TREASURY_ALLOCATION,
        EMERGENCY_ACTION,
        AGENT_TRADING,
        DAO_GRANTS
    }

    // Agent swarm roles
    enum AgentRole {
        NONE,
        PROVIDER,
        CONSUMER,
        BUILDER,
        COORDINATOR
    }

    // #3595: an unresolved challenge blocks bond settlement only until the
    // owner rules or this window lapses — claimBond then treats it as a
    // rejected challenge so bonds cannot be stranded by owner inaction.
    // #3586: timestamp units like challengeEnd — 30 days in seconds
    // (the old 216_000 blocks ≈ 30 days at ~12s).
    uint256 private constant CHALLENGE_RESOLUTION_TIMEOUT = 2_592_000;

    // #3596: the challenge window runs from the voting snapshot through
    // the first ~2 days of voting — previously a 2-day wall-clock window
    // that always expired before voting opened. #3586: timestamp units
    // (172800 seconds = 2 days; was 14_400 blocks ≈ 2 days at ~12s).
    uint256 private constant CHALLENGE_PERIOD = 172_800;

    // Snapshot structure for anti-flash-loan protection. Only the fields
    // actually written by createVotingSnapshot are kept — the per-voter
    // balance/power/TWAS maps were never populated (#3611).
    struct VotingSnapshot {
        uint256 timestamp;
        uint256 blockNumber;
        uint256 totalSupply;
        uint256 totalVotingPower;
    }

    // Agent wallet structure
    struct AgentWallet {
        address owner;
        AgentRole role;
        uint256 reputation;
        uint256 votingPower;
        bool isActive;
        uint256 lastVote;
        mapping(uint256 => bool) votedProposals;
    }

    // Proposal structure with enhanced features. Vote tallies and
    // timestamps live in the OZ Governor proposals mapping — the fields
    // here that duplicated them were never written (#3611). `proposer` is
    // kept: the bond refund in execute() needs it and propose() now
    // actually records it (the old code read an always-zero field).
    struct Proposal {
        address proposer;
        ProposalType proposalType;
        string description;
        bool executed;
        uint256 snapshotId;
        uint256 proposalBond;
        bool challenged;
        address challenger;
        // #3586: TIMESTAMP deadline (snapshot.timestamp + delay +
        // challenge window) — the Governor clock is the token's
        // timestamp clock, so every comparison against this field uses
        // block.timestamp.
        uint256 challengeEnd;
        // #3595: bonds were taken but never settled — defeated/expired/
        // cancelled proposals and every challenge kept the bond forever.
        // challengerBond records the second bond; challengeResolved/
        // challengeUpheld record the owner ruling; bondSettled makes every
        // payout path (claimBond, execute, resolveChallenge) once-only.
        uint256 challengerBond;
        bool bondSettled;
        bool challengeResolved;
        bool challengeUpheld;
        // Stored execution parameters (needed to execute by proposalId)
        address[] targets;
        uint256[] values;
        bytes[] calldatas;
        bytes32 descriptionHash;
    }

    // State variables
    IERC20 public governanceToken;
    mapping(uint256 => Proposal) public proposals;
    // #3611: proposalIds are OZ proposal hashes, not sequential — keep an
    // explicit list so proposalCount/getActiveProposals see real proposals.
    uint256[] public proposalIds;
    uint256 public proposalCount;
    mapping(uint256 => VotingSnapshot) public votingSnapshots;
    mapping(address => AgentWallet) public agentWallets;
    uint256 public snapshotCounter;

    // Multi-sig for critical proposals
    mapping(address => bool) public multiSigSigners;
    uint256 public multiSigRequired = 3;
    mapping(uint256 => mapping(address => bool)) public multiSigApprovals;
    // #3601: approvals are also kept as an ordered list so
    // getMultiSigApprovals can count only CURRENT signers — a removed
    // signer's stale approval no longer counts toward the threshold.
    mapping(uint256 => address[]) private multiSigApprovalList;

    // #3601: reputation feeds applyReputationBonus as a multiplier, so an
    // unbounded value let any signer overflow-revert an agent's vote.
    uint256 public constant MAX_AGENT_REPUTATION = 1000;

    // Events
    event ProposalCreated(
        uint256 indexed proposalId,
        address indexed proposer,
        ProposalType proposalType,
        string description,
        uint256 snapshotId
    );

    event SnapshotCreated(uint256 indexed snapshotId, uint256 timestamp);
    event AgentWalletRegistered(address indexed agent, AgentRole role);
    event ProposalChallenged(uint256 indexed proposalId, address challenger);
    event ChallengeResolved(uint256 indexed proposalId, address challenger, bool upheld);
    event BondClaimed(uint256 indexed proposalId, address indexed proposer, uint256 amount);
    event MultiSigApproval(uint256 indexed proposalId, address signer);
    event MultiSigSignerAdded(address indexed signer);
    event MultiSigSignerRemoved(address indexed signer);
    event AgentReputationUpdated(address indexed agent, uint256 reputation);

    // Errors — custom errors keep the deployed bytecode under the EIP-170
    // 24KB limit where long revert strings would not fit. Revert reasons
    // asserted by tests stay require() strings; the rest revert here.
    error NotAuthorized();
    error InsufficientVotingPower();
    error BondTransferFailed();
    error VotingNotActive();
    error AlreadyChallenged();
    error ChallengeBondFailed();
    error NotChallenged();
    error NoBondToClaim();
    error NotMultiSigSigner();
    error ProposalNotSuccessful();
    error InvalidSigner();
    error AlreadyASigner();
    error NotASigner();

    constructor(
        address _governanceToken,
        TimelockController _timelock
    )
        Governor("AgentDAO")
        GovernorSettings(uint48(VOTING_DELAY), uint32(VOTING_PERIOD), PROPOSAL_THRESHOLD)
        GovernorVotes(IVotes(_governanceToken))
        GovernorVotesQuorumFraction(QUORUM_PERCENTAGE)
        GovernorTimelockControl(_timelock)
        Ownable(msg.sender)
    {
        governanceToken = IERC20(_governanceToken);
        // Initialize multi-sig signers (deployer + initial signers)
        multiSigSigners[msg.sender] = true;
        // #3601: signer/reputation administration was a single-key gate —
        // the owner EOA could add and remove signers at will. Ownership
        // moves to the timelock so those changes only happen through a
        // passed proposal.
        transferOwnership(address(_timelock));
    }

    /**
     * @dev Create voting snapshot with anti-flash-loan protection
     * @return snapshotId ID of the created snapshot
     */
    function createVotingSnapshot() public returns (uint256 snapshotId) {
        snapshotId = ++snapshotCounter;
        VotingSnapshot storage snapshot = votingSnapshots[snapshotId];

        snapshot.timestamp = block.timestamp;
        // strictly-past record only (#3586): with the token's timestamp
        // clock + strictly-before lookup, same-timestamp checkpoints are
        // already excluded — nothing reads this field for votes anymore.
        snapshot.blockNumber = block.number - 1;
        snapshot.totalSupply = governanceToken.totalSupply();

        // Calculate 24-hour TWAS for all token holders
        // This is simplified - in production, you'd track historical balances
        snapshot.totalVotingPower = snapshot.totalSupply;

        emit SnapshotCreated(snapshotId, block.timestamp);
        return snapshotId;
    }

    /**
     * @dev Register agent wallet with specific role
     * @param agent Address of the agent
     * @param role Agent role in the swarm
     */
    function registerAgentWallet(address agent, AgentRole role) external {
        if (msg.sender != agent && !multiSigSigners[msg.sender]) revert NotAuthorized();

        AgentWallet storage wallet = agentWallets[agent];
        wallet.owner = agent;
        wallet.role = role;
        wallet.reputation = 0;
        wallet.isActive = true;

        emit AgentWalletRegistered(agent, role);
    }

    /**
     * @dev #3592: the inherited 4-arg propose bypassed every custom guard —
     *      no bond, no voting snapshot, no ProposalType record, and the
     *      resulting proposal could not be challenged or executed through
     *      the typed paths. It must not coexist with the typed propose;
     *      revert so callers use the 5-arg entrypoint.
     */
    function propose(
        address[] memory,
        uint256[] memory,
        bytes[] memory,
        string memory
    ) public pure override returns (uint256) {
        revert("AgentDAO: use propose with ProposalType");
    }

    /**
     * @dev Create a new proposal with snapshot security
     * @param targets Target addresses for the proposal
     * @param values ETH values to send
     * @param calldatas Function call data
     * @param description Proposal description
     * @param proposalType Type of proposal
     * @return proposalId ID of the created proposal
     */
    function propose(
        address[] memory targets,
        uint256[] memory values,
        bytes[] memory calldatas,
        string memory description,
        ProposalType proposalType
    ) public returns (uint256 proposalId) {
        // Check proposal threshold and create snapshot
        // #1117: gate on current delegated power — getVotingPower(snapshotCounter)
        // reads the NEXT (not yet created) snapshot and always returned 0.
        uint256 votingPower = IVotes(address(governanceToken)).getVotes(msg.sender);
        if (votingPower < PROPOSAL_THRESHOLD) revert InsufficientVotingPower();

        // Require proposal bond
        if (!governanceToken.transferFrom(msg.sender, address(this), PROPOSAL_THRESHOLD)) revert BondTransferFailed();

        // Create new snapshot for this proposal
        uint256 snapshotId = createVotingSnapshot();

        proposalId = super.propose(targets, values, calldatas, description);
        proposalIds.push(proposalId);
        proposalCount = proposalIds.length;

        // Store enhanced proposal data
        Proposal storage proposal = proposals[proposalId];
        proposal.proposer = msg.sender;
        proposal.snapshotId = snapshotId;
        proposal.proposalType = proposalType;
        proposal.proposalBond = PROPOSAL_THRESHOLD;
        // challengeEnd is a TIMESTAMP deadline (#3586): the snapshot's
        // timestamp + voting delay + the challenge window — derived from
        // the proposal's VotingSnapshot so it tracks the Governor's
        // timestamp clock exactly (snapshot.timestamp == the clock()
        // reading propose() just used, same transaction).
        proposal.challengeEnd = votingSnapshots[snapshotId].timestamp + VOTING_DELAY + CHALLENGE_PERIOD;
        proposal.targets = targets;
        proposal.values = values;
        proposal.calldatas = calldatas;
        proposal.descriptionHash = keccak256(bytes(description));

        // Check if multi-sig approval is needed for critical proposals.
        // #1464: only a genuine multiSigSigner may occupy an approval seat.
        // The old `require(multiSigApprovals[...] = true)` was an assignment
        // inside require — it always evaluated true and recorded ANY proposer
        // as an approver without the multiSigSigners check that
        // approveMultiSig enforces, giving every critical proposal a free
        // seat. A signer-proposer still counts as one legitimate approval.
        if (
            (proposalType == ProposalType.EMERGENCY_ACTION ||
                proposalType == ProposalType.PROTOCOL_UPGRADE) &&
            multiSigSigners[msg.sender]
        ) {
            multiSigApprovals[proposalId][msg.sender] = true;
            multiSigApprovalList[proposalId].push(msg.sender);
            emit MultiSigApproval(proposalId, msg.sender);
        }

        emit ProposalCreated(proposalId, msg.sender, proposalType, description, snapshotId);

        return proposalId;
    }

    /**
     * @dev Cast a vote — routes through the same guards as castVoteWithReason (#1117)
     * @param proposalId ID of the proposal
     * @param support Vote support (0=against, 1=for, 2=abstain)
     */
    function castVote(uint256 proposalId, uint8 support) public override returns (uint256) {
        // #1117: the inherited entrypoint used to bypass the custom
        // safeguards — it now routes through the same guarded path.
        return _guardedVote(proposalId, support, "");
    }

    /**
     * @dev Cast a vote with snapshot security and agent reputation
     * @param proposalId ID of the proposal
     * @param support Vote support (0=against, 1=for, 2=abstain)
     * @param reason Voting reason
     */
    function castVoteWithReason(
        uint256 proposalId,
        uint8 support,
        string calldata reason
    ) public override returns (uint256) {
        return _guardedVote(proposalId, support, reason);
    }

    function _guardedVote(
        uint256 proposalId,
        uint8 support,
        string memory reason
    ) internal returns (uint256) {
        // #3592: _castVote runs _voteGuards for EVERY vote entrypoint
        // (castVoteWithReasonAndParams, castVoteBySig, ...BySig included),
        // so the guards are not repeated here.
        uint256 votes = _castVote(proposalId, msg.sender, support, reason);

        // Update agent wallet
        if (agentWallets[msg.sender].isActive) {
            agentWallets[msg.sender].lastVote = block.timestamp;
            agentWallets[msg.sender].votedProposals[proposalId] = true;
        }

        return votes;
    }

    function _voteGuards(uint256 proposalId, address voter) internal view {
        if (state(proposalId) != ProposalState.Active) revert VotingNotActive();

        Proposal storage proposal = proposals[proposalId];
        _requireChallengeWindowOpen(proposal);

        // #3593: eligibility is checked at the SAME timepoint OZ counts —
        // proposalSnapshot(pid) is voteStart (propose + delay), not the
        // propose-block VotingSnapshot the old code read. The old check
        // refused voters who acquired before voteStart and ignored the
        // 5% cap for anyone who acquired after the propose snapshot.
        uint256 votingPower = IVotes(address(governanceToken)).getPastVotes(
            voter,
            proposalSnapshot(proposalId)
        );
        require(votingPower > 0, "No voting power");
        // The 5% cap no longer reverts here — _getVotes caps the counted
        // weight at MAX_VOTING_POWER_PERCENTAGE instead.
    }

    /**
     * @dev #3592: funnel guard. Every vote entrypoint — castVote,
     *      castVoteWithReason, castVoteWithReasonAndParams, castVoteBySig,
     *      castVoteWithReasonAndParamsBySig — resolves to this internal
     *      _castVote, so running _voteGuards here closes the bypass where
     *      the params/signature variants skipped the challenge freeze,
     *      Active-state check and power floor.
     */
    function _castVote(
        uint256 proposalId,
        address account,
        uint8 support,
        string memory reason,
        bytes memory params
    ) internal override(Governor) returns (uint256) {
        _voteGuards(proposalId, account);
        return super._castVote(proposalId, account, support, reason, params);
    }

    /**
     * @dev Challenge a proposal
     * @param proposalId ID of the proposal to challenge
     */
    function challengeProposal(uint256 proposalId) external {
        Proposal storage proposal = proposals[proposalId];
        // #3586: challengeEnd is a timestamp deadline derived from the
        // voting snapshot, so the window overlaps the voting period.
        require(block.timestamp < proposal.challengeEnd, "Challenge period ended");
        if (proposal.challenged) revert AlreadyChallenged();

        proposal.challenged = true;
        proposal.challenger = msg.sender;
        proposal.challengerBond = PROPOSAL_THRESHOLD;

        // Transfer challenge bond
        if (!governanceToken.transferFrom(msg.sender, address(this), PROPOSAL_THRESHOLD)) revert ChallengeBondFailed();

        emit ProposalChallenged(proposalId, msg.sender);
    }

    /**
     * @dev #3595: owner ruling on a challenge. Upheld: the challenger gets
     *      their bond back plus the proposer's bond as the award, and both
     *      settle here. Rejected: the challenger's bond is slashed to the
     *      proposer; the proposal bond stays claimable via claimBond.
     */
    function resolveChallenge(uint256 proposalId, bool upheld) external onlyOwner {
        Proposal storage proposal = proposals[proposalId];
        _requireKnownProposal(proposal);
        if (!proposal.challenged) revert NotChallenged();
        require(!proposal.challengeResolved, "Already resolved");
        // #3595 rework: past the resolution timeout the challenge is
        // treated as rejected — a late upheld ruling must not resurrect
        // it and double-allocate the proposer bond.
        require(
            block.timestamp <= proposal.challengeEnd + CHALLENGE_RESOLUTION_TIMEOUT,
            "Challenge resolution expired"
        );

        proposal.challengeResolved = true;
        proposal.challengeUpheld = upheld;

        if (upheld) {
            uint256 payout = proposal.challengerBond + proposal.proposalBond;
            proposal.challengerBond = 0;
            proposal.proposalBond = 0;
            proposal.bondSettled = true;
            if (payout > 0) {
                governanceToken.transfer(proposal.challenger, payout);
            }
        } else {
            _slashChallengeBond(proposal);
        }

        emit ChallengeResolved(proposalId, proposal.challenger, upheld);
    }

    /**
     * @dev #3595: permissionless bond settlement. Once the proposal reaches
     *      a terminal or passed state anyone may trigger the refund — the
     *      payout always goes to the recorded proposer. A still-unresolved
     *      challenge blocks settlement until the owner rules or the
     *      resolution timeout lapses (treated as rejected).
     */
    function claimBond(uint256 proposalId) external {
        Proposal storage proposal = proposals[proposalId];
        _requireKnownProposal(proposal);
        require(!proposal.bondSettled, "Bond already settled");
        if (proposal.proposalBond == 0) revert NoBondToClaim();

        ProposalState st = state(proposalId);
        require(
            st == ProposalState.Defeated ||
                st == ProposalState.Canceled ||
                st == ProposalState.Expired ||
                st == ProposalState.Succeeded ||
                st == ProposalState.Queued ||
                st == ProposalState.Executed,
            "Proposal still live"
        );

        // Unresolved challenge: settlement is blocked until the owner
        // rules or the resolution timeout lapses (treated as rejected).
        _expireUnresolvedChallenge(proposal);

        uint256 payout = proposal.proposalBond;
        proposal.proposalBond = 0;
        proposal.bondSettled = true;
        governanceToken.transfer(proposal.proposer, payout);
        emit BondClaimed(proposalId, proposal.proposer, payout);
    }

    /// Slash the challenger bond to the proposer (rejected challenge).
    function _slashChallengeBond(Proposal storage proposal) internal {
        uint256 slash = proposal.challengerBond;
        proposal.challengerBond = 0;
        if (slash > 0) {
            governanceToken.transfer(proposal.proposer, slash);
        }
    }

    /**
     * @dev #3595 rework / #4217: an unresolved challenge blocks *bond
     *      settlement* (claimBond) until the owner rules or the resolution
     *      timeout lapses — then it is treated as rejected. Queue/execute
     *      are no longer held here: their freeze ends at challengeEnd via
     *      _requireChallengeWindowOpen, and execute defers the proposer-bond
     *      refund while a challenge is unresolved so the bonds still settle
     *      exactly once through this path.
     */
    function _expireUnresolvedChallenge(Proposal storage proposal) internal {
        if (proposal.challenged && !proposal.challengeResolved) {
            require(
                block.timestamp > proposal.challengeEnd + CHALLENGE_RESOLUTION_TIMEOUT,
                "Challenge unresolved"
            );
            // Timeout with no owner ruling: treat as a rejected challenge.
            proposal.challengeResolved = true;
            _slashChallengeBond(proposal);
        }
    }

    /// Shared guard: the proposal must exist via the typed-propose path.
    function _requireKnownProposal(Proposal storage proposal) internal view {
        require(proposal.proposer != address(0), "Unknown proposal");
    }

    /// Shared guard: an unresolved challenge freezes voting, queueing and
    /// execution until the challenge window lapses. Keeps the asserted
    /// "Proposal challenged" reason in one place.
    function _requireChallengeWindowOpen(Proposal storage proposal) internal view {
        require(!proposal.challenged || block.timestamp > proposal.challengeEnd, "Proposal challenged");
    }

    /// Shared guard: EMERGENCY_ACTION / PROTOCOL_UPGRADE proposals need
    /// multiSigRequired approvals from current signers before they may be
    /// queued or executed.
    function _requireMultiSigIfCritical(
        uint256 proposalId,
        Proposal storage proposal
    ) internal view {
        if (
            proposal.proposalType == ProposalType.EMERGENCY_ACTION ||
            proposal.proposalType == ProposalType.PROTOCOL_UPGRADE
        ) {
            require(getMultiSigApprovals(proposalId) >= multiSigRequired, "Insufficient multi-sig approvals");
        }
    }

    /**
     * @dev Multi-sig approval for critical proposals
     * @param proposalId ID of the proposal
     */
    function approveMultiSig(uint256 proposalId) external {
        if (!multiSigSigners[msg.sender]) revert NotMultiSigSigner();
        require(!multiSigApprovals[proposalId][msg.sender], "Already approved");

        multiSigApprovals[proposalId][msg.sender] = true;
        multiSigApprovalList[proposalId].push(msg.sender);
        emit MultiSigApproval(proposalId, msg.sender);
    }

    /**
     * @dev #3593: cap the counted vote weight at MAX_VOTING_POWER_PERCENTAGE
     *      of the past total supply at the proposal snapshot. The old guard
     *      reverted on >5% at the propose-block snapshot while OZ tallied
     *      the raw (uncapped) weight at voteStart — both the refusal of
     *      legitimate voters and the cap bypass are fixed here.
     */
    function _getVotes(
        address account,
        uint256 timepoint,
        bytes memory params
    ) internal view override(Governor, GovernorVotes) returns (uint256) {
        uint256 power = super._getVotes(account, timepoint, params);
        uint256 maxPower = (token().getPastTotalSupply(timepoint) * MAX_VOTING_POWER_PERCENTAGE) / 100;
        return power > maxPower ? maxPower : power;
    }

    /**
     * @dev Get voting power from snapshot with restrictions
     * @param voter Address of the voter
     * @param snapshotId ID of the voting snapshot
     * @return votingPower The voting power at snapshot time
     */
    function getVotingPower(address voter, uint256 snapshotId) public view returns (uint256) {
        if (snapshotId == 0) return 0;

        VotingSnapshot storage snapshot = votingSnapshots[snapshotId];
        // #1117: real checkpointed power — the per-voter map was never
        // written, so votes always reverted. The token is IVotes.
        // #3586: the Governor clock is the token's TIMESTAMP clock, so
        // the lookup timepoint is snapshot.timestamp (was blockNumber
        // under the never-deployed block-clock assumption).
        return IVotes(address(governanceToken)).getPastVotes(voter, snapshot.timestamp);
    }

    /**
     * @dev OZ execute entrypoint — resolves the stored proposal and runs the
     *      same guarded path as execute(proposalId) (#1117).
     */
    function execute(
        address[] memory targets,
        uint256[] memory values,
        bytes[] memory calldatas,
        bytes32 descriptionHash
    ) public payable override(Governor) returns (uint256) {
        // #1117: the inherited entrypoint used to bypass the multi-sig and
        // challenge safeguards — resolve the stored proposal and run the
        // same guarded path as execute(proposalId).
        uint256 proposalId = hashProposal(targets, values, calldatas, descriptionHash);
        require(proposals[proposalId].descriptionHash == descriptionHash, "Unknown proposal");
        execute(proposalId);
        return proposalId;
    }

    /**
     * @dev Execute a successful proposal with multi-sig check
     * @param proposalId ID of the proposal
     */
    function execute(
        uint256 proposalId
    ) public payable {
        Proposal storage proposal = proposals[proposalId];

        ProposalState st = state(proposalId);
        // #3591: accept Succeeded OR Queued — with GovernorTimelockControl
        // a passed proposal must be queued before the timelock delay
        // elapses, so requiring Succeeded made every execute dead.
        if (st != ProposalState.Succeeded && st != ProposalState.Queued) revert ProposalNotSuccessful();
        // #1117: a proposal still inside its challenge window must not
        // execute through either entrypoint.
        _requireChallengeWindowOpen(proposal);
        // #4217: an unresolved challenge no longer blocks queue/execute
        // past the challenge window — the freeze ends at challengeEnd,
        // matching _requireChallengeWindowOpen's documented intent (the
        // old _expireUnresolvedChallenge held execution for
        // challengeEnd + 30 days, ~day 33). The 30-day resolution hold
        // now applies only to bond settlement (claimBond); the
        // proposer-bond refund below is deferred while the challenge is
        // unresolved so an upheld ruling can still award
        // challengerBond + proposalBond exactly once.

        // Check multi-sig for critical proposals
        _requireMultiSigIfCritical(proposalId, proposal);

        proposal.executed = true;
        super.execute(
            proposal.targets,
            proposal.values,
            proposal.calldatas,
            proposal.descriptionHash
        );

        // Return proposal bond if successful — once-only via bondSettled
        // so a later claimBond cannot pay it twice (#3595). The amount is
        // zeroed as well: resolveChallenge(upheld) pays
        // challengerBond + proposalBond, and a stale non-zero field would
        // double-allocate the already-refunded proposer bond. #4217: the
        // refund is deferred while a challenge is unresolved — the bonds
        // stay parked for resolveChallenge/claimBond so an upheld ruling
        // can still award both, and a rejected/timeout ruling settles
        // exactly once through the bond path.
        if (
            proposal.proposalBond > 0 &&
            !proposal.bondSettled &&
            !(proposal.challenged && !proposal.challengeResolved)
        ) {
            proposal.bondSettled = true;
            uint256 refund = proposal.proposalBond;
            proposal.proposalBond = 0;
            governanceToken.transfer(proposal.proposer, refund);
        }
    }

    /**
     * @dev Get multi-sig approval count
     * @param proposalId ID of the proposal
     * @return approvalCount Number of multi-sig approvals
     */
    function getMultiSigApprovals(uint256 proposalId) public view returns (uint256) {
        // #3601: count only approvals from CURRENT signers — removing a
        // signer must not leave their past approvals counting toward the
        // threshold.
        address[] storage approvals = multiSigApprovalList[proposalId];
        uint256 count;
        for (uint256 i = 0; i < approvals.length; i++) {
            if (multiSigSigners[approvals[i]]) {
                count++;
            }
        }
        return count;
    }

    /**
     * @dev Get the type of a proposal
     * @param proposalId ID of the proposal
     * @return proposalType The proposal type
     */
    function getProposalType(uint256 proposalId)
        external
        view
        returns (ProposalType)
    {
        return proposals[proposalId].proposalType;
    }

    /**
     * @dev Get active proposals
     * @return Array of active proposal IDs
     */
    function getActiveProposals() external view returns (uint256[] memory) {
        uint256[] memory activeProposals = new uint256[](proposalIds.length);
        uint256 count = 0;

        for (uint256 i = 0; i < proposalIds.length; i++) {
            if (state(proposalIds[i]) == ProposalState.Active) {
                activeProposals[count] = proposalIds[i];
                count++;
            }
        }

        // Resize array
        assembly {
            mstore(activeProposals, count)
        }

        return activeProposals;
    }

    // #3611: the constant-returning overrides are gone — votingDelay,
    // votingPeriod and quorum are inherited straight from GovernorSettings /
    // GovernorVotesQuorumFraction (Governor declares them bodyless-virtual,
    // so the extension bodies are unambiguous). proposalThreshold, state,
    // proposalNeedsQueuing and the timelock internals still need explicit
    // overrides: Governor ships default bodies for them, so the extension
    // overrides alone leave two candidate definitions.
    function proposalThreshold()
        public
        view
        override(Governor, GovernorSettings)
        returns (uint256)
    {
        return GovernorSettings.proposalThreshold();
    }

    function state(uint256 proposalId)
        public
        view
        override(Governor, GovernorTimelockControl)
        returns (ProposalState)
    {
        return super.state(proposalId);
    }

    function proposalNeedsQueuing(uint256 proposalId)
        public
        view
        override(Governor, GovernorTimelockControl)
        returns (bool)
    {
        return super.proposalNeedsQueuing(proposalId);
    }

    function _queueOperations(
        uint256 proposalId,
        address[] memory targets,
        uint256[] memory values,
        bytes[] memory calldatas,
        bytes32 descriptionHash
    ) internal override(Governor, GovernorTimelockControl) returns (uint48) {
        // #3591: queue() is permissionless in OZ — without these checks a
        // passed proposal (EMERGENCY_ACTION included) could skip the
        // multi-sig gate, the challenge freeze and the typed-propose bond
        // by going straight to the timelock.
        Proposal storage proposal = proposals[proposalId];
        _requireKnownProposal(proposal);
        _requireChallengeWindowOpen(proposal);
        // #4217: no unresolved-challenge hold here — queueing past the
        // challenge window is allowed; the bond-affecting hold lives in
        // claimBond/resolveChallenge only.
        _requireMultiSigIfCritical(proposalId, proposal);
        return
            super._queueOperations(
                proposalId,
                targets,
                values,
                calldatas,
                descriptionHash
            );
    }

    function _executeOperations(
        uint256 proposalId,
        address[] memory targets,
        uint256[] memory values,
        bytes[] memory calldatas,
        bytes32 descriptionHash
    ) internal override(Governor, GovernorTimelockControl) {
        super._executeOperations(
            proposalId,
            targets,
            values,
            calldatas,
            descriptionHash
        );
    }

    function _cancel(
        address[] memory targets,
        uint256[] memory values,
        bytes[] memory calldatas,
        bytes32 descriptionHash
    ) internal override(Governor, GovernorTimelockControl) returns (uint256) {
        return super._cancel(targets, values, calldatas, descriptionHash);
    }

    function _executor()
        internal
        view
        override(Governor, GovernorTimelockControl)
        returns (address)
    {
        return super._executor();
    }

    /**
     * @dev Add multi-sig signer (only owner)
     * @param signer Address of the new signer
     */
    function addMultiSigSigner(address signer) external onlyOwner {
        if (signer == address(0)) revert InvalidSigner();
        if (multiSigSigners[signer]) revert AlreadyASigner();
        multiSigSigners[signer] = true;
        emit MultiSigSignerAdded(signer);
    }

    /**
     * @dev Remove multi-sig signer (only owner)
     * @param signer Address to remove
     */
    function removeMultiSigSigner(address signer) external onlyOwner {
        if (!multiSigSigners[signer]) revert NotASigner();
        multiSigSigners[signer] = false;
        emit MultiSigSignerRemoved(signer);
    }

    /**
     * @dev Update agent reputation
     * @param agent Address of the agent
     * @param reputation New reputation score
     */
    function updateAgentReputation(address agent, uint256 reputation) external {
        if (!multiSigSigners[msg.sender]) revert NotAuthorized();
        // #3601: reputation multiplies voting power — an unbounded value
        // overflow-reverts the agent's vote in applyReputationBonus.
        require(reputation <= MAX_AGENT_REPUTATION, "Reputation too high");
        agentWallets[agent].reputation = reputation;
        emit AgentReputationUpdated(agent, reputation);
    }
}
