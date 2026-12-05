// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "@openzeppelin/contracts/security/Pausable.sol";
import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import "../interfaces/IModularContracts.sol";
import "./ContractRegistry.sol";

/**
 * @title DAOGovernanceEnhanced
 * @dev Enhanced multi-jurisdictional DAO framework with modular integrations
 * @notice Integrates with TreasuryManager, CrossChainGovernance, and PerformanceAggregator
 */
contract DAOGovernanceEnhanced is IModularContract, Ownable, ReentrancyGuard, Pausable {
    using SafeERC20 for IERC20;

    // State variables
    uint256 public version = 2; // Enhanced version
    IERC20 public governanceToken;
    ContractRegistry public registry;
    ITreasuryManager public treasuryManager;
    ICrossChainGovernance public crossChainGovernance;
    IPerformanceAggregator public performanceAggregator;

    // Staking Parameters
    uint256 public minStakeAmount;
    uint256 public unbondingPeriod = 7 days;
    // #3605: owner setters are bounded — an unbounded unbondingPeriod can
    // freeze every staker's principal, and a zero quorum/delay removes the
    // #1110 execution guards.
    uint256 public constant MAX_UNBONDING_PERIOD = 30 days;
    // ponytail: static default quorum in token units; owner can update via setQuorum()
    uint256 public quorum = 1000 * 10**18;

    // Governance safety parameters
    uint256 public constant MIN_VOTING_PERIOD = 1 days;
    uint256 public constant MAX_VOTING_PERIOD = 30 days;
    // Delay between the end of voting and when a passed proposal may execute.
    uint256 public executionDelay = 1 days;
    // Regional proposals are decided by council members whose weight is one
    // vote each, so they pass on a count of council votes, not token units.
    uint256 public regionalQuorum = 2;
    // Only owner-allowlisted contracts may be proposal targets; the
    // governance token itself is never a valid target.
    mapping(address => bool) public allowedTargets;
    // #3606: proposals carry no ETH (value is rejected at creation), so
    // there is nothing to send — a passed proposal that misses this window
    // expires instead of sitting Active and re-executable forever.
    uint256 public constant PROPOSAL_EXECUTION_WINDOW = 30 days;

    // Enhanced Staker struct
    struct Staker {
        uint256 amount;
        uint256 unbondingAmount;
        uint256 unbondingCompleteTime;
        uint256 lastStakeTime;
        uint256 lastStakeBlock;
        uint256 reputationScore;
        uint256 votingPower;
        bool isActive;
    }

    // Enhanced Proposal struct
    enum ProposalState { Pending, Active, Canceled, Defeated, Succeeded, Queued, Expired, Executed, ExecutionFailed }
    enum ProposalType { TREASURY_ALLOCATION, PARAMETER_CHANGE, CROSS_CHAIN, REWARD_DISTRIBUTION }

    struct Proposal {
        uint256 id;
        address proposer;
        string region; // "" for global
        string descriptionHash;
        uint256 forVotes;
        uint256 againstVotes;
        uint256 abstainVotes;
        uint256 startTime;
        uint256 endTime;
        uint256 startBlock;
        bool executed;
        bool canceled;
        ProposalState state;
        ProposalType proposalType;
        address targetContract;
        bytes callData;
        uint256 value;
        mapping(address => bool) hasVoted;
        mapping(address => uint8) voteType; // 0=against, 1=for, 2=abstain
    }

    // Cross-chain proposal
    struct CrossChainProposal {
        uint256 sourceChainId;
        bytes32 proposalHash;
        uint256 localProposalId;
        bool isValidated;
        uint256 validationTime;
        address validator;
        bytes32 validationProof;
    }

    // Mappings
    mapping(address => Staker) public stakers;
    // internal: the flattened auto-getter exceeds the ABI encoder stack
    // (>=14 return values) without the optimizer; use getProposalInfo().
    mapping(uint256 => Proposal) internal proposals;
    mapping(string => mapping(address => bool)) public isRegionalCouncilMember;
    mapping(string => address[]) public regionalCouncilMembers;
    // #3590: council membership eligible to vote on a regional proposal,
    // snapshotted at creation — mid-vote grants/removals cannot sway it.
    mapping(uint256 => mapping(address => bool)) public proposalCouncilMembers;
    mapping(uint256 => CrossChainProposal) public crossChainProposals;
    mapping(uint256 => uint256) public proposalToCrossChain;

    // Counters
    uint256 public proposalCount;
    uint256 public totalStaked;
    uint256[] public activeProposalIds;
    // #3606: index into activeProposalIds for O(1) removal — the old
    // linear scan also meant ids were only ever removed on execution.
    mapping(uint256 => uint256) public activeProposalIndex;

    // Events
    event Staked(address indexed user, uint256 amount);
    event Unstaked(address indexed user, uint256 amount);
    event ProposalCreated(uint256 indexed id, address proposer, string region, ProposalType proposalType);
    event VoteCast(address indexed voter, uint256 indexed proposalId, uint8 voteType, uint256 weight);
    event ProposalExecuted(uint256 indexed id);
    event ProposalExecutionFailed(uint256 indexed id);
    event ProposalDefeated(uint256 indexed id);
    event ProposalExpired(uint256 indexed id);
    event CrossChainProposalSubmitted(uint256 indexed localId, uint256 sourceChainId, bytes32 proposalHash);
    event ReputationUpdated(address indexed staker, uint256 newReputation);
    event VotingPowerUpdated(address indexed staker, uint256 newVotingPower);
    event MinStakeAmountUpdated(uint256 minStakeAmount);
    event UnbondingPeriodUpdated(uint256 unbondingPeriod);
    event QuorumUpdated(uint256 quorum);
    event RegionalQuorumUpdated(uint256 regionalQuorum);
    event ExecutionDelayUpdated(uint256 executionDelay);
    event TargetAllowedUpdated(address indexed target, bool allowed);
    event CouncilMemberUpdated(string indexed region, address indexed member, bool status);
    event CrossChainGovernanceUpdated(address indexed previous, address indexed current);

    // Errors
    error InvalidAmount(uint256 amount);
    error InsufficientStake(uint256 required, uint256 available);
    error ProposalNotFound(uint256 proposalId);
    error ProposalNotActive(uint256 proposalId);
    error AlreadyVoted(uint256 proposalId, address voter);
    error InvalidVoteType(uint8 voteType);
    error NotCouncilMember(string region, address member);
    error RegistryNotSet();
    error CrossChainValidationFailed(uint256 proposalId);
    error VotingPeriodOutOfBounds(uint256 votingPeriod);
    error TargetNotAllowed(address target);
    error TimelockNotExpired(uint256 executableAt);
    error StakeAfterSnapshot(uint256 proposalId, address voter);
    error ProposalValueNotSupported(uint256 value);
    error ProposalNotExpired(uint256 proposalId);

    modifier validAmount(uint256 amount) {
        if (amount == 0) revert InvalidAmount(amount);
        _;
    }

    modifier validProposal(uint256 proposalId) {
        if (proposals[proposalId].id == 0) revert ProposalNotFound(proposalId);
        _;
    }

    modifier onlyActiveStaker() {
        if (stakers[msg.sender].amount < minStakeAmount) revert InsufficientStake(minStakeAmount, stakers[msg.sender].amount);
        _;
    }

    modifier onlyCouncilMember(string memory region) {
        if (bytes(region).length > 0 && !isRegionalCouncilMember[region][msg.sender]) {
            revert NotCouncilMember(region, msg.sender);
        }
        _;
    }

    modifier registrySet() {
        if (address(registry) == address(0)) revert RegistryNotSet();
        _;
    }

    constructor(address _governanceToken, uint256 _minStakeAmount) {
        governanceToken = IERC20(_governanceToken);
        minStakeAmount = _minStakeAmount;
    }

    /**
     * @dev Initialize the enhanced DAO governance (implements IModularContract)
     */
    function initialize(address _registry) external override onlyOwner {
        require(address(registry) == address(0), "Already initialized");
        registry = ContractRegistry(_registry);

        // Register this contract if not already registered. The registry only
        // accepts calls from its owner, so deployment pre-registers the id;
        // self-registration here would always revert NotAuthorized.
        bytes32 contractId = keccak256(abi.encodePacked("DAOGovernanceEnhanced"));
        try registry.getContract(contractId) returns (address) {
            // Already registered, skip
        } catch {
            registry.registerContract(contractId, address(this));
        }

        // Get integration addresses from registry. #3604: each lookup is
        // optional — ContractRegistry.getContract reverts ContractNotFound
        // for an unregistered id, which used to make initialize impossible
        // unless every integration was registered.
        // #3585: CrossChainGovernance has no canonical implementation, so
        // it is deliberately NOT resolved here — see
        // setCrossChainGovernance().
        treasuryManager = ITreasuryManager(_resolveIntegration("TreasuryManager"));
        performanceAggregator = IPerformanceAggregator(_resolveIntegration("PerformanceAggregator"));

        // The registry-resolved treasury integration is a legitimate
        // proposal target; everything else needs an explicit
        // setTargetAllowed (or setCrossChainGovernance) call.
        if (address(treasuryManager) != address(0)) allowedTargets[address(treasuryManager)] = true;
    }

    /**
     * @dev #3575: re-resolve registry integrations after ContractRegistry
     * updateContract repoints an id — initialize() caches these once and
     * would otherwise keep calling the stale implementation.
     */
    function refreshDependencies() external onlyOwner {
        treasuryManager = ITreasuryManager(_resolveIntegration("TreasuryManager"));
        performanceAggregator = IPerformanceAggregator(_resolveIntegration("PerformanceAggregator"));

        if (address(treasuryManager) != address(0)) allowedTargets[address(treasuryManager)] = true;
        // #3585: crossChainGovernance is bound explicitly by the owner via
        // setCrossChainGovernance and is deliberately untouched here — an
        // owner-set binding must persist across registry repoints, and a
        // registry id must never silently (re)bind it.
    }

    /**
     * @dev Upgrade the contract
     */
    function upgrade(address newImplementation) external override onlyOwner {
        // Not supported: this contract is deployed directly, not behind a proxy, so there
        // is no implementation slot to repoint. The previous body incremented `version`
        // and discarded newImplementation, so callers were told an upgrade had happened
        // when nothing had changed. Required by IModularContracts, hence present.
        newImplementation; // silence unused-parameter warning
        revert("upgrade not supported: contract is not proxy-deployed; redeploy and update ContractRegistry");
    }

    /**
     * @dev Pause the contract
     */
    function pause() external override onlyOwner {
        _pause();
    }

    /**
     * @dev Unpause the contract
     */
    function unpause() external override onlyOwner {
        _unpause();
    }

    /**
     * @dev Get current version
     */
    function getVersion() external view override returns (uint256) {
        return version;
    }

    // --- Enhanced Staking ---

    function stake(uint256 _amount) external nonReentrant validAmount(_amount) whenNotPaused {
        governanceToken.safeTransferFrom(msg.sender, address(this), _amount);

        Staker storage staker = stakers[msg.sender];
        staker.amount += _amount;
        staker.lastStakeTime = block.timestamp;
        staker.lastStakeBlock = block.number;
        staker.isActive = true;
        totalStaked += _amount;

        // Update voting power based on reputation
        _updateVotingPower(msg.sender);

        require(staker.amount >= minStakeAmount, "Below min stake");

        emit Staked(msg.sender, _amount);
    }

    function initiateUnstake(uint256 _amount) external nonReentrant {
        Staker storage staker = stakers[msg.sender];
        require(_amount > 0 && staker.amount >= _amount, "Invalid amount");
        require(staker.unbondingAmount == 0, "Unbonding already in progress");

        staker.amount -= _amount;
        staker.unbondingAmount = _amount;
        staker.unbondingCompleteTime = block.timestamp + unbondingPeriod;
        totalStaked -= _amount;

        // Update voting power
        _updateVotingPower(msg.sender);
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

    // --- Enhanced Proposals & Voting ---

    function createProposal(
        string calldata _region,
        string calldata _descriptionHash,
        uint256 _votingPeriod,
        ProposalType _proposalType,
        address _targetContract,
        bytes calldata _callData,
        uint256 _value
    ) external onlyActiveStaker onlyCouncilMember(_region) nonReentrant whenNotPaused returns (uint256) {
        if (_votingPeriod < MIN_VOTING_PERIOD || _votingPeriod > MAX_VOTING_PERIOD) {
            revert VotingPeriodOutOfBounds(_votingPeriod);
        }
        if (_targetContract != address(0) &&
            (_targetContract == address(governanceToken) || !allowedTargets[_targetContract])) {
            revert TargetNotAllowed(_targetContract);
        }
        // #3606: the DAO holds no ETH, so a value>0 proposal could never
        // execute — reject it at creation instead of bricking it Active.
        if (_value != 0) revert ProposalValueNotSupported(_value);
        proposalCount++;
        Proposal storage p = proposals[proposalCount];

        p.id = proposalCount;
        p.proposer = msg.sender;
        p.region = _region;
        p.descriptionHash = _descriptionHash;
        p.startTime = block.timestamp;
        p.endTime = block.timestamp + _votingPeriod;
        p.startBlock = block.number;
        p.state = ProposalState.Active;
        p.proposalType = _proposalType;
        p.targetContract = _targetContract;
        p.callData = _callData;
        p.value = _value;

        // #3590: snapshot the regional council at creation — only these
        // members may vote, each with weight 1.
        if (bytes(_region).length > 0) {
            address[] storage members = regionalCouncilMembers[_region];
            for (uint256 i; i < members.length; ++i) {
                proposalCouncilMembers[proposalCount][members[i]] = true;
            }
        }

        _addToActiveProposals(proposalCount);

        emit ProposalCreated(p.id, msg.sender, _region, _proposalType);
        return p.id;
    }

    function castVote(uint256 _proposalId, uint8 _voteType) external validProposal(_proposalId) nonReentrant whenNotPaused {
        Proposal storage p = proposals[_proposalId];
        require(block.timestamp >= p.startTime && block.timestamp <= p.endTime, "Voting closed");
        require(!p.hasVoted[msg.sender], "Already voted");
        require(_voteType <= 2, "Invalid vote type");

        uint256 weight;
        if (bytes(p.region).length > 0) {
            // #3590: regional proposals are council-only — a non-member
            // staker's token weight must not count toward regionalQuorum,
            // and each member votes with weight 1.
            if (!proposalCouncilMembers[_proposalId][msg.sender]) {
                revert NotCouncilMember(p.region, msg.sender);
            }
            weight = 1;
        } else {
            // Snapshot rule: only stake held in an earlier block than the
            // proposal's startBlock counts. Tokens staked in the proposal
            // block or later (e.g. bought to sway a live proposal) do not vote.
            if (stakers[msg.sender].lastStakeBlock >= p.startBlock) {
                revert StakeAfterSnapshot(_proposalId, msg.sender);
            }
            weight = _calculateVotingWeight(msg.sender, p.region);
            require(weight > 0, "No voting weight");
        }

        p.hasVoted[msg.sender] = true;
        p.voteType[msg.sender] = _voteType;

        if (_voteType == 0) { // Against
            p.againstVotes += weight;
        } else if (_voteType == 1) { // For
            p.forVotes += weight;
        } else { // Abstain
            p.abstainVotes += weight;
        }

        emit VoteCast(msg.sender, _proposalId, _voteType, weight);
    }

    function executeProposal(uint256 _proposalId) external validProposal(_proposalId) nonReentrant whenNotPaused {
        Proposal storage p = proposals[_proposalId];
        if (block.timestamp <= p.endTime + executionDelay) {
            revert TimelockNotExpired(p.endTime + executionDelay);
        }
        require(p.state == ProposalState.Active, "Invalid proposal state");

        // #3606: past the execution window a proposal expires — it must
        // not stay Active and re-executable (or listed) forever.
        if (block.timestamp > p.endTime + executionDelay + PROPOSAL_EXECUTION_WINDOW) {
            p.state = ProposalState.Expired;
            _removeFromActiveProposals(_proposalId);
            emit ProposalExpired(_proposalId);
            return;
        }

        // Check if proposal passed; regional proposals are decided by a
        // count of council votes, global ones by token-weighted quorum.
        uint256 totalVotes = p.forVotes + p.againstVotes + p.abstainVotes;
        uint256 requiredVotes = bytes(p.region).length > 0 ? regionalQuorum : quorum;
        bool passed = p.forVotes > p.againstVotes && totalVotes >= requiredVotes;

        if (!passed) {
            p.state = ProposalState.Defeated;
            emit ProposalDefeated(_proposalId);
        } else {
            // #3606: re-check the target allowlist at execution — the owner
            // may have revoked it after the proposal was created. A failing
            // call or revoked target is terminal (ExecutionFailed), not an
            // Active proposal anyone can retry forever.
            bool targetAllowed = p.targetContract == address(0) ||
                (p.targetContract != address(governanceToken) && allowedTargets[p.targetContract]);
            bool actionSucceeded = targetAllowed && _executeProposalAction(_proposalId);
            p.state = actionSucceeded ? ProposalState.Executed : ProposalState.ExecutionFailed;
            // #4219: ProposalExecuted fires only on success — it used to be
            // unconditional, so a Defeated or ExecutionFailed proposal also
            // logged "executed" (the latter alongside ProposalExecutionFailed).
            if (actionSucceeded) emit ProposalExecuted(_proposalId);
            else emit ProposalExecutionFailed(_proposalId);
        }

        // Remove from active proposals
        _removeFromActiveProposals(_proposalId);
    }

    /**
     * @dev Permissionless expiry for proposals that outlived their
     *      execution window without being executed (#3606).
     */
    function expireProposal(uint256 _proposalId) external validProposal(_proposalId) {
        Proposal storage p = proposals[_proposalId];
        require(p.state == ProposalState.Active, "Invalid proposal state");
        if (block.timestamp <= p.endTime + executionDelay + PROPOSAL_EXECUTION_WINDOW) {
            revert ProposalNotExpired(_proposalId);
        }
        p.state = ProposalState.Expired;
        _removeFromActiveProposals(_proposalId);
        emit ProposalExpired(_proposalId);
    }

    // --- Cross-Chain Integration ---

    function submitCrossChainProposal(
        uint256 _sourceChainId,
        bytes32 _proposalHash,
        string calldata _descriptionHash
    ) external onlyActiveStaker nonReentrant whenNotPaused returns (uint256) {
        // Create local proposal for cross-chain validation. #3604: the
        // executed call must be a function ICrossChainGovernance actually
        // declares — the old validateCrossChainProposal(uint256,bytes32)
        // exists nowhere, so every execution reverted "Execution failed".
        require(
            address(crossChainGovernance) != address(0),
            "Cross-chain governance not configured"
        );
        bytes memory callData = abi.encodeWithSignature("submitCrossChainProposal(uint256,bytes32)", _sourceChainId, _proposalHash);

        uint256 localProposalId = _createCrossChainProposal(
            _descriptionHash,
            7 days,
            ProposalType.CROSS_CHAIN,
            address(crossChainGovernance),
            callData,
            0
        );

        // Store cross-chain reference
        crossChainProposals[localProposalId] = CrossChainProposal({
            sourceChainId: _sourceChainId,
            proposalHash: _proposalHash,
            localProposalId: localProposalId,
            isValidated: false,
            validationTime: 0,
            validator: address(0),
            validationProof: bytes32(0)
        });

        proposalToCrossChain[localProposalId] = _sourceChainId;

        emit CrossChainProposalSubmitted(localProposalId, _sourceChainId, _proposalHash);

        return localProposalId;
    }

    /// #3604: resolves a registry integration id to an address, or
    /// address(0) when the id is not registered — integrations are
    /// optional. #3585: crossChainGovernance is not resolved through
    /// here; the owner binds it explicitly via setCrossChainGovernance.
    function _resolveIntegration(string memory _id) internal view returns (address) {
        try registry.getContract(keccak256(abi.encodePacked(_id))) returns (address a) {
            return a;
        } catch {
            return address(0);
        }
    }

    function _createCrossChainProposal(
        string calldata _descriptionHash,
        uint256 _votingPeriod,
        ProposalType _proposalType,
        address _targetContract,
        bytes memory _callData,
        uint256 _value
    ) internal onlyActiveStaker returns (uint256) {
        proposalCount++;
        Proposal storage p = proposals[proposalCount];

        p.id = proposalCount;
        p.proposer = msg.sender;
        p.region = "";
        p.descriptionHash = _descriptionHash;
        p.startTime = block.timestamp;
        p.endTime = block.timestamp + _votingPeriod;
        p.startBlock = block.number;
        p.state = ProposalState.Active;
        p.proposalType = _proposalType;
        p.targetContract = _targetContract;
        // #3606: same non-zero-value rejection as createProposal — a
        // proposal that cannot pay out must not be created at all.
        if (_value != 0) revert ProposalValueNotSupported(_value);

        p.callData = _callData;
        p.value = _value;

        _addToActiveProposals(proposalCount);

        emit ProposalCreated(p.id, msg.sender, "", _proposalType);
        return p.id;
    }

    /// #3604: this forwards a call to the cross-chain contract *as the
    /// DAO* — an unrestricted passthrough let any EOA make the DAO invoke
    /// validateCrossChainVote with an arbitrary proof. Owner-gated.
    function validateCrossChainVote(uint256 _proposalId, bytes32 _voteProof) external onlyOwner whenNotPaused {
        if (address(crossChainGovernance) != address(0)) {
            crossChainGovernance.validateCrossChainVote(_proposalId, _voteProof);
        }
    }

    // --- Internal Functions ---

    function _calculateVotingWeight(address _voter, string memory _region) internal view returns (uint256) {
        Staker memory staker = stakers[_voter];

        // Regional council members have equal voting power
        if (bytes(_region).length > 0 && isRegionalCouncilMember[_region][_voter]) {
            return 1;
        }

        // Global voting based on stake and reputation
        return staker.votingPower;
    }

    function _executeProposalAction(uint256 _proposalId) internal returns (bool) {
        Proposal storage p = proposals[_proposalId];

        if (p.targetContract == address(0) || p.callData.length == 0) {
            // Nothing to execute — the proposal still completes.
            return true;
        }

        // Execute the proposal action; report failure instead of
        // reverting so executeProposal can mark a terminal state (#3606).
        (bool success, ) = p.targetContract.call{value: p.value}(p.callData);
        return success;
    }

    function _updateVotingPower(address _staker) internal {
        Staker storage staker = stakers[_staker];

        // Base voting power is stake amount
        uint256 basePower = staker.amount;

        // Apply reputation multiplier
        uint256 reputationMultiplier = 10000; // 1x default
        if (address(performanceAggregator) != address(0)) {
            uint256 reputation = performanceAggregator.getReputationScore(_staker);
            reputationMultiplier = performanceAggregator.calculateAPYMultiplier(reputation);
            staker.reputationScore = reputation;
        }

        staker.votingPower = (basePower * reputationMultiplier) / 10000;

        emit VotingPowerUpdated(_staker, staker.votingPower);
        emit ReputationUpdated(_staker, staker.reputationScore);
    }

    function _addToActiveProposals(uint256 _proposalId) internal {
        activeProposalIndex[_proposalId] = activeProposalIds.length;
        activeProposalIds.push(_proposalId);
    }

    function _removeFromActiveProposals(uint256 _proposalId) internal {
        uint256 idx = activeProposalIndex[_proposalId];
        uint256 lastIdx = activeProposalIds.length - 1;
        if (idx > lastIdx || activeProposalIds[idx] != _proposalId) return;

        uint256 lastId = activeProposalIds[lastIdx];
        activeProposalIds[idx] = lastId;
        activeProposalIndex[lastId] = idx;
        activeProposalIds.pop();
        delete activeProposalIndex[_proposalId];
    }

    // --- View Functions ---

    function getStakerInfo(address _staker) external view returns (
        uint256 amount,
        uint256 votingPower,
        uint256 reputationScore,
        bool isActive
    ) {
        Staker memory staker = stakers[_staker];
        return (
            staker.amount,
            staker.votingPower,
            staker.reputationScore,
            staker.isActive
        );
    }

    function getProposalInfo(uint256 _proposalId) external view returns (
        address proposer,
        string memory region,
        ProposalState state,
        ProposalType proposalType,
        uint256 forVotes,
        uint256 againstVotes,
        uint256 abstainVotes,
        uint256 startTime,
        uint256 endTime
    ) {
        Proposal storage p = proposals[_proposalId];
        return (
            p.proposer,
            p.region,
            p.state,
            p.proposalType,
            p.forVotes,
            p.againstVotes,
            p.abstainVotes,
            p.startTime,
            p.endTime
        );
    }

    function getActiveProposals() external view returns (uint256[] memory) {
        return activeProposalIds;
    }

    function getRegionalCouncilMembers(string memory _region) external view returns (address[] memory) {
        return regionalCouncilMembers[_region];
    }

    // --- Admin Functions ---

    function setRegionalCouncilMember(string calldata _region, address _member, bool _status) external onlyOwner {
        isRegionalCouncilMember[_region][_member] = _status;
        if (_status) {
            regionalCouncilMembers[_region].push(_member);
        }
        emit CouncilMemberUpdated(_region, _member, _status);
    }

    function setMinStakeAmount(uint256 _minStakeAmount) external onlyOwner {
        minStakeAmount = _minStakeAmount;
        emit MinStakeAmountUpdated(_minStakeAmount);
    }

    function setUnbondingPeriod(uint256 _unbondingPeriod) external onlyOwner {
        // #3605: unbounded, this freezes every staker's principal.
        require(_unbondingPeriod <= MAX_UNBONDING_PERIOD, "Unbonding period too long");
        unbondingPeriod = _unbondingPeriod;
        emit UnbondingPeriodUpdated(_unbondingPeriod);
    }

    function setQuorum(uint256 _quorum) external onlyOwner {
        // #3605: zero quorum removes the #1110 passage guard entirely.
        require(_quorum > 0, "Quorum must be positive");
        quorum = _quorum;
        emit QuorumUpdated(_quorum);
    }

    function setRegionalQuorum(uint256 _regionalQuorum) external onlyOwner {
        require(_regionalQuorum > 0, "Regional quorum must be positive");
        regionalQuorum = _regionalQuorum;
        emit RegionalQuorumUpdated(_regionalQuorum);
    }

    function setExecutionDelay(uint256 _executionDelay) external onlyOwner {
        require(_executionDelay >= 1 days, "Delay too short");
        require(_executionDelay <= MAX_VOTING_PERIOD, "Delay too long");
        executionDelay = _executionDelay;
        emit ExecutionDelayUpdated(_executionDelay);
    }

    function setTargetAllowed(address _target, bool _allowed) external onlyOwner {
        require(_target != address(governanceToken), "Governance token is not a proposal target");
        allowedTargets[_target] = _allowed;
        emit TargetAllowedUpdated(_target, _allowed);
    }

    /**
     * @dev #3585: bind the cross-chain governance integration explicitly.
     * No canonical CrossChainGovernance implementation ships, and the
     * registry id is unimplemented, so initialize()/refreshDependencies()
     * must not auto-resolve it: any contract registered under
     * keccak256("CrossChainGovernance") would otherwise become an
     * owner-allowlisted proposal target plus the validateCrossChainVote
     * passthrough with no on-chain interface-conformance check. Binding
     * is therefore an explicit owner opt-in; the default unset state
     * leaves the feature off (every use is gated on != address(0)).
     *
     * A nonzero binding is also allowlisted because CROSS_CHAIN proposals
     * execute submitCrossChainProposal(uint256,bytes32) on this contract.
     * Passing address(0) disables the feature and revokes the allowlist
     * entry of the previously bound address; rebinding to a different
     * nonzero address leaves the previous entry untouched (revoke it via
     * setTargetAllowed if needed).
     */
    function setCrossChainGovernance(address _cc) external onlyOwner {
        require(_cc != address(governanceToken), "Governance token is not a proposal target");
        address prev = address(crossChainGovernance);
        if (_cc == address(0)) {
            // Clear the allowlist entry for the outgoing binding before
            // zeroing — afterwards the address is no longer reachable.
            if (prev != address(0)) {
                allowedTargets[prev] = false;
                emit TargetAllowedUpdated(prev, false);
            }
        } else {
            // CROSS_CHAIN proposals execute on the bound contract, so the
            // binding must be an allowed proposal target.
            allowedTargets[_cc] = true;
            emit TargetAllowedUpdated(_cc, true);
        }
        crossChainGovernance = ICrossChainGovernance(_cc);
        emit CrossChainGovernanceUpdated(prev, _cc);
    }

    function emergencyPause() external onlyOwner {
        _pause();
    }

    function emergencyUnpause() external onlyOwner {
        _unpause();
    }
}
