// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";

/**
 * @title DAOGovernance
 * @dev Multi-jurisdictional DAO framework with regional councils and staking.
 */
contract DAOGovernance is Ownable, ReentrancyGuard {
    using SafeERC20 for IERC20;

    IERC20 public governanceToken;

    // Staking Parameters
    uint256 public minStakeAmount;
    uint256 public unbondingPeriod = 7 days;

    // Voting Parameters
    uint256 public minVotingPeriod = 1 days;
    /// @dev Upper bound on votingPeriod (#3598): castVote locks the voter's
    /// entire stake until the proposal ends, so an unbounded period is an
    /// unbonding freeze anyone can impose by voting. Matches
    /// DAOGovernanceEnhanced's MAX_VOTING_PERIOD.
    uint256 public constant MAX_VOTING_PERIOD = 30 days;
    // Quorum as percent of totalStaked snapshotted at proposal creation.
    // #3603: creation is the correct denominator — post-start stake cannot
    // vote (castVote rejects lastStakeBlock >= startBlock), so live
    // totalStaked would count non-voters and be flash-stake manipulable.
    // Stake that arrives or leaves after creation was never in this
    // proposal's electorate; the snapshot keeps quorum honest.
    uint256 public quorumPercentage = 10;

    // #3587: port of the #1110 DAOGovernanceEnhanced guards. The DAO must
    // not execute a payload before every staker could finish unbonding —
    // executionDelay therefore stays above unbondingPeriod.
    uint256 public executionDelay = 8 days;
    // Only owner-allowlisted contracts may be exec-proposal targets; the
    // governance token itself is never a valid target.
    mapping(address => bool) public allowedTargets;

    struct Staker {
        uint256 amount;
        uint256 unbondingAmount;
        uint256 unbondingCompleteTime;
        uint256 lastStakeTime;
        // #3587: block of the most recent stake — votes only count stake
        // held before the proposal's start block (snapshot rule).
        uint256 lastStakeBlock;
        // Stake backing a vote is locked until the voted proposal ends —
        // otherwise a voter could vote, immediately unstake, and keep the
        // tally.
        uint256 votingLockUntil;
    }

    mapping(address => Staker) public stakers;
    uint256 public totalStaked;

    // Proposal Parameters
    struct Proposal {
        uint256 id;
        address proposer;
        string region; // "" for global
        string descriptionHash;
        uint256 forVotes;
        uint256 againstVotes;
        uint256 startTime;
        uint256 endTime;
        uint256 startBlock;
        bool executed;
        bool canceled;
        uint256 quorum; // participation required, snapshotted at creation
        address target;
        bytes callData;
        mapping(address => bool) hasVoted;
    }

    uint256 public proposalCount;
    mapping(uint256 => Proposal) public proposals;

    // Regional Councils — the array holds exactly the current members;
    // regionalCouncilIndex gives O(1) swap-and-pop removal (#3615).
    mapping(string => mapping(address => bool)) public isRegionalCouncilMember;
    mapping(string => address[]) public regionalCouncilMembers;
    mapping(string => mapping(address => uint256)) public regionalCouncilIndex;
    // #3603: council membership eligible to vote on a regional proposal,
    // snapshotted at creation — the quorum base is the creation-time
    // member count, so mid-vote grants/removals must not sway the
    // electorate (same rule as DAOGovernanceEnhanced #3590).
    mapping(uint256 => mapping(address => bool)) public proposalCouncilMembers;

    // Events
    event Staked(address indexed user, uint256 amount);
    event Unstaked(address indexed user, uint256 amount);
    event ProposalCreated(uint256 indexed id, address proposer, string region, string descriptionHash);
    event VoteCast(address indexed voter, uint256 indexed proposalId, bool support, uint256 weight);
    event ProposalExecuted(uint256 indexed id);
    event ProposalCanceled(uint256 indexed id);
    event CouncilMemberUpdated(string indexed region, address indexed member, bool status);

    constructor(address _governanceToken, uint256 _minStakeAmount) {
        // #3615: a zero minimum lets an unstaked address propose while
        // totalStaked == 0 — quorum snaps to 0 and any single vote carries it.
        require(_minStakeAmount > 0, "Min stake must be > 0");
        governanceToken = IERC20(_governanceToken);
        minStakeAmount = _minStakeAmount;
    }

    // --- Staking ---

    function stake(uint256 _amount) external nonReentrant {
        require(_amount > 0, "Cannot stake 0");

        governanceToken.safeTransferFrom(msg.sender, address(this), _amount);

        stakers[msg.sender].amount += _amount;
        stakers[msg.sender].lastStakeTime = block.timestamp;
        stakers[msg.sender].lastStakeBlock = block.number;
        totalStaked += _amount;

        require(stakers[msg.sender].amount >= minStakeAmount, "Below min stake");

        emit Staked(msg.sender, _amount);
    }

    function initiateUnstake(uint256 _amount) external nonReentrant {
        Staker storage staker = stakers[msg.sender];
        require(_amount > 0 && staker.amount >= _amount, "Invalid amount");
        require(staker.unbondingAmount == 0, "Unbonding already in progress");
        require(block.timestamp >= staker.votingLockUntil, "Voting lock active");

        staker.amount -= _amount;
        staker.unbondingAmount = _amount;
        staker.unbondingCompleteTime = block.timestamp + unbondingPeriod;
        totalStaked -= _amount;
    }

    function completeUnstake() external nonReentrant {
        Staker storage staker = stakers[msg.sender];
        require(staker.unbondingAmount > 0, "Nothing to unstake");
        require(block.timestamp >= staker.unbondingCompleteTime, "Unbonding not complete");

        uint256 amount = staker.unbondingAmount;
        staker.unbondingAmount = 0;

        governanceToken.safeTransfer(msg.sender, amount);

        emit Unstaked(msg.sender, amount);
    }

    // --- Proposals & Voting ---

    function createProposal(string calldata _region, string calldata _descriptionHash, uint256 _votingPeriod) external returns (uint256) {
        return _createProposal(_region, _descriptionHash, _votingPeriod, address(0), "");
    }

    /// Proposal carrying a real execution payload: on success,
    /// executeProposal performs target.call(callData).
    function createProposalExec(string calldata _region, string calldata _descriptionHash, uint256 _votingPeriod, address _target, bytes calldata _callData) external returns (uint256) {
        require(_target != address(0), "No target");
        // #3587: the #1110 target guard — the governance token can never be
        // a proposal target, and only owner-allowlisted contracts may carry
        // an execution payload.
        require(_target != address(governanceToken), "Governance token is not a proposal target");
        require(allowedTargets[_target], "Target not allowed");
        return _createProposal(_region, _descriptionHash, _votingPeriod, _target, _callData);
    }

    function _createProposal(string calldata _region, string calldata _descriptionHash, uint256 _votingPeriod, address _target, bytes memory _callData) internal returns (uint256) {
        require(stakers[msg.sender].amount >= minStakeAmount, "Must be staked to propose");
        require(_votingPeriod >= minVotingPeriod, "Voting period too short");
        require(_votingPeriod <= MAX_VOTING_PERIOD, "Voting period too long");

        // If regional, must be a council member
        if (bytes(_region).length > 0) {
            require(isRegionalCouncilMember[_region][msg.sender], "Not a council member");
        }

        proposalCount++;
        Proposal storage p = proposals[proposalCount];
        p.id = proposalCount;
        p.proposer = msg.sender;
        p.region = _region;
        p.descriptionHash = _descriptionHash;
        p.startTime = block.timestamp;
        p.endTime = block.timestamp + _votingPeriod;
        p.startBlock = block.number;
        // Regional proposals vote by council member count (weight 1 each),
        // so their quorum is a member count too: a percentage of the council
        // size snapshotted at creation — never token wei, which no council
        // vote could ever reach.
        if (bytes(_region).length > 0) {
            // regionalCouncilMembers holds exactly the flagged members —
            // setRegionalCouncilMember keeps array and flag in lockstep.
            p.quorum = (regionalCouncilMembers[_region].length * quorumPercentage) / 100;
            if (p.quorum == 0) p.quorum = 1;
            // #3603: snapshot the council electorate — only members at
            // creation may vote on this proposal, each with weight 1.
            address[] storage members = regionalCouncilMembers[_region];
            for (uint256 i; i < members.length; ++i) {
                proposalCouncilMembers[proposalCount][members[i]] = true;
            }
        } else {
            p.quorum = (totalStaked * quorumPercentage) / 100;
        }
        p.target = _target;
        p.callData = _callData;

        emit ProposalCreated(p.id, msg.sender, _region, _descriptionHash);
        return p.id;
    }

    function castVote(uint256 _proposalId, bool _support) external {
        Proposal storage p = proposals[_proposalId];
        require(block.timestamp >= p.startTime && block.timestamp <= p.endTime, "Voting closed");
        require(!p.hasVoted[msg.sender], "Already voted");

        // #3587 snapshot rule (same as DAOGovernanceEnhanced #1110): only
        // stake held in an earlier block than the proposal's startBlock
        // counts — tokens staked in the proposal block or later cannot
        // sway a live proposal.
        if (bytes(p.region).length == 0) {
            require(stakers[msg.sender].lastStakeBlock < p.startBlock, "Stake after snapshot");
        }

        uint256 weight = stakers[msg.sender].amount;
        require(weight > 0, "No voting weight");

        // If regional, must be a council member — the creation-time
        // snapshot, not live membership (#3603).
        if (bytes(p.region).length > 0) {
            require(proposalCouncilMembers[_proposalId][msg.sender], "Not a council member");
            weight = 1; // 1 member = 1 vote in council
        }

        p.hasVoted[msg.sender] = true;
        if (p.endTime > stakers[msg.sender].votingLockUntil) {
            stakers[msg.sender].votingLockUntil = p.endTime;
        }

        if (_support) {
            p.forVotes += weight;
        } else {
            p.againstVotes += weight;
        }

        emit VoteCast(msg.sender, _proposalId, _support, weight);
    }

    function executeProposal(uint256 _proposalId) external nonReentrant {
        Proposal storage p = proposals[_proposalId];
        require(block.timestamp > p.endTime, "Voting not ended");
        require(!p.executed && !p.canceled, "Already executed or canceled");
        require(p.forVotes + p.againstVotes >= p.quorum, "Quorum not reached");
        require(p.forVotes > p.againstVotes, "Proposal defeated");
        // #3587: execution waits out executionDelay (> unbondingPeriod) so
        // every staker can exit before a passed payload moves funds.
        require(block.timestamp > p.endTime + executionDelay, "Execution delay not passed");

        p.executed = true;
        // Real execution path: exec proposals carry a target + calldata and
        // the call must succeed. Plain proposals record the mandate only.
        if (p.target != address(0)) {
            (bool ok, ) = p.target.call(p.callData);
            require(ok, "Proposal execution failed");
        }

        emit ProposalExecuted(_proposalId);
    }

    /// @notice Cancel a proposal while voting is still open (#3615). The
    ///         proposer may retract their own; the owner may cancel any.
    ///         executeProposal already refuses canceled proposals.
    function cancelProposal(uint256 _proposalId) external {
        Proposal storage p = proposals[_proposalId];
        require(block.timestamp <= p.endTime, "Voting ended");
        require(!p.executed && !p.canceled, "Already executed or canceled");
        require(msg.sender == p.proposer || msg.sender == owner(), "Not proposer or owner");
        p.canceled = true;
        emit ProposalCanceled(_proposalId);
    }

    // --- Admin Functions ---

    function setTargetAllowed(address _target, bool _allowed) external onlyOwner {
        require(_target != address(governanceToken), "Governance token is not a proposal target");
        allowedTargets[_target] = _allowed;
    }

    function setRegionalCouncilMember(string calldata _region, address _member, bool _status) external onlyOwner {
        bool wasMember = isRegionalCouncilMember[_region][_member];
        if (_status == wasMember) return;
        isRegionalCouncilMember[_region][_member] = _status;
        address[] storage members = regionalCouncilMembers[_region];
        if (_status) {
            regionalCouncilIndex[_region][_member] = members.length;
            members.push(_member);
        } else {
            // Swap-and-pop via the index: the array lists current members
            // only — no duplicates, no ex-members (#3615).
            uint256 idx = regionalCouncilIndex[_region][_member];
            address last = members[members.length - 1];
            members[idx] = last;
            regionalCouncilIndex[_region][last] = idx;
            members.pop();
            delete regionalCouncilIndex[_region][_member];
        }
        emit CouncilMemberUpdated(_region, _member, _status);
    }
}
