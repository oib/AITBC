// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/governance/utils/IVotes.sol";
import "@openzeppelin/contracts/token/ERC20/extensions/ERC20Votes.sol";
import "./SafeMath.sol";
import "./AgentDAO.sol";

/**
 * @title GovernanceAgentWallet
 * @dev Smart contract wallet for AI agents to participate in agent DAO governance
 * @notice Enables autonomous voting and reputation-based governance participation
 */
contract GovernanceAgentWallet is Ownable {
    using SafeMath for uint256;

    // Agent roles matching AgentDAO
    enum AgentRole {
        NONE,
        PROVIDER,
        CONSUMER,
        BUILDER,
        COORDINATOR
    }

    // Agent state. #3613: reputation and votingPower were write-only dead
    // fields after #1120 moved the reputation source to the DAO's agent
    // registry — removed rather than kept as phantom state.
    struct AgentState {
        AgentRole role;
        uint256 lastVote;
        bool isActive;
        address daoContract;
        mapping(uint256 => bool) votedProposals;
        mapping(address => bool) authorizedCallers;
    }

    // Voting strategy configuration
    struct VotingStrategy {
        bool autoVote;
        uint8 supportThreshold; // 0-255, higher means more likely to support
        uint256 minReputationToVote;
        mapping(AgentDAO.ProposalType => uint8) roleVotingPreferences;
    }

    // State variables
    AgentState public agentState;
    VotingStrategy public votingStrategy;
    AgentDAO public dao;
    IERC20 public governanceToken;

    // Events
    event AgentRegistered(address indexed agent, AgentRole role, address dao);
    event VoteCast(uint256 indexed proposalId, bool support, string reason);
    event StrategyUpdated(bool autoVote, uint8 supportThreshold);
    event AutonomousVoteExecuted(uint256 indexed proposalId, bool support);
    event DelegationUpdated(address indexed delegatee);

    // Modifiers
    modifier onlyAuthorized() {
        require(
            msg.sender == owner() ||
            agentState.authorizedCallers[msg.sender] ||
            msg.sender == address(agentState.daoContract),
            "Not authorized"
        );
        _;
    }

    modifier onlyActiveAgent() {
        require(agentState.isActive, "Agent not active");
        _;
    }

    constructor(
        address _owner,
        AgentRole _role,
        address _daoContract,
        address _governanceToken
    ) Ownable(_owner) {
        agentState.role = _role;
        agentState.daoContract = _daoContract;
        agentState.isActive = true;
        agentState.authorizedCallers[_owner] = true;

        dao = AgentDAO(payable(_daoContract));
        governanceToken = IERC20(_governanceToken);

        // Set default voting strategy based on role
        _setDefaultVotingStrategy(_role);

        emit AgentRegistered(_owner, _role, _daoContract);
    }

    /**
     * @dev Register agent with agent DAO
     */
    function registerWithDAO() external onlyAuthorized {
        dao.registerAgentWallet(
            address(this),
            AgentDAO.AgentRole(uint8(agentState.role))
        );
    }

    /**
     * @dev Cast vote on proposal
     * @param proposalId ID of the proposal
     * @param support Whether to support (true) or oppose (false)
     * @param reason Voting reason
     */
    function castVote(
        uint256 proposalId,
        bool support,
        string memory reason
    ) public onlyAuthorized onlyActiveAgent {
        require(!agentState.votedProposals[proposalId], "Already voted");

        // Reputation is sourced from the DAO's agent wallet record — the
        // caller can no longer self-set the gate it is checked against
        // (#1120).
        require(
            _daoReputation() >= votingStrategy.minReputationToVote,
            "Insufficient reputation"
        );

        // Cast vote through DAO
        uint8 supportValue = support ? 1 : 0;
        dao.castVoteWithReason(proposalId, supportValue, reason);

        // Update agent state
        agentState.lastVote = block.timestamp;
        agentState.votedProposals[proposalId] = true;

        emit VoteCast(proposalId, support, reason);
    }

    /**
     * @dev Autonomous voting based on strategy
     * @param proposalId ID of the proposal
     */
    function autonomousVote(uint256 proposalId) external onlyAuthorized onlyActiveAgent {
        require(votingStrategy.autoVote, "Auto-vote disabled");
        require(!agentState.votedProposals[proposalId], "Already voted");

        // Determine vote based on strategy — _calculateAutonomousVote
        // fetches the proposal type itself; the discarded getProposalType
        // call that used to sit here was dead (#3613).
        bool support = _calculateAutonomousVote(proposalId);

        // Cast the vote
        string memory reason = _generateVotingReason(proposalId, support);
        castVote(proposalId, support, reason);

        emit AutonomousVoteExecuted(proposalId, support);
    }

    /**
     * @dev Reputation held by this wallet in the DAO's agent registry — the
     *      only reputation source the vote gate reads.
     */
    function daoReputation() external view returns (uint256) {
        return _daoReputation();
    }

    function _daoReputation() internal view returns (uint256) {
        ( , , uint256 reputation, , , ) = dao.agentWallets(address(this));
        return reputation;
    }

    /**
     * @dev Withdraw governance tokens held by this wallet — tokens sent here
     *      for voting power used to be stranded forever (#1120).
     */
    function withdrawTokens(address to, uint256 amount) external onlyOwner {
        require(to != address(0), "zero to");
        require(governanceToken.transfer(to, amount), "transfer failed");
    }

    /**
     * @dev Update voting strategy
     * @param autoVote Whether to enable autonomous voting
     * @param supportThreshold Support threshold (0-255)
     */
    function updateVotingStrategy(
        bool autoVote,
        uint8 supportThreshold
    ) external onlyAuthorized {
        votingStrategy.autoVote = autoVote;
        votingStrategy.supportThreshold = supportThreshold;

        emit StrategyUpdated(autoVote, supportThreshold);
    }

    /**
     * @dev Set role-specific voting preferences
     * @param proposalType Proposal type
     * @param preference Voting preference (0-255)
     */
    function setRoleVotingPreference(
        AgentDAO.ProposalType proposalType,
        uint8 preference
    ) external onlyAuthorized {
        votingStrategy.roleVotingPreferences[proposalType] = preference;
    }

    /**
     * @dev Add authorized caller
     * @param caller Address to authorize
     */
    function addAuthorizedCaller(address caller) external onlyOwner {
        agentState.authorizedCallers[caller] = true;
    }

    /**
     * @dev Remove authorized caller
     * @param caller Address to remove
     */
    function removeAuthorizedCaller(address caller) external onlyOwner {
        agentState.authorizedCallers[caller] = false;
    }

    /**
     * @dev Get current voting power — the delegated IVotes power the DAO
     *      actually counts, not the raw balance (#3599). An undelegated
     *      balance reports 0 here exactly as it does to AgentDAO; tokens
     *      without IVotes fall back to the balance.
     */
    function getVotingPower() external view returns (uint256) {
        try IVotes(address(governanceToken)).getVotes(address(this)) returns (uint256 power) {
            return power;
        } catch {
            return governanceToken.balanceOf(address(this));
        }
    }

    /**
     * @dev Delegate this wallet's governance tokens (#3599). Under any
     *      ERC20Votes token an undelegated balance has 0 voting power, so
     *      AgentDAO's castVote reverted "No voting power" while
     *      getVotingPower() reported the full balance. Delegate to this
     *      contract itself for the wallet's own votes.
     */
    function delegateVotes(address delegatee) external onlyOwner {
        require(delegatee != address(0), "zero delegatee");
        ERC20Votes(address(governanceToken)).delegate(delegatee);
        emit DelegationUpdated(delegatee);
    }

    /**
     * @dev Check if agent can vote on proposal
     * @param proposalId ID of the proposal
     * @return canVote Whether agent can vote
     */
    function canVote(uint256 proposalId) external view returns (bool) {
        if (!agentState.isActive) return false;
        if (agentState.votedProposals[proposalId]) return false;
        if (_daoReputation() < votingStrategy.minReputationToVote) return false;

        return true;
    }

    /**
     * @dev Calculate autonomous vote based on strategy
     * @param proposalId ID of the proposal
     * @return support Whether to support the proposal
     */
    function _calculateAutonomousVote(uint256 proposalId) internal view returns (bool) {
        // Get proposal type preference
        AgentDAO.ProposalType proposalType = dao.getProposalType(proposalId);
        uint8 preference = votingStrategy.roleVotingPreferences[proposalType];

        // Combine with general support threshold
        uint256 combinedScore = uint256(preference) + uint256(votingStrategy.supportThreshold);
        uint256 midpoint = 256; // Midpoint of 0-511 range

        return combinedScore > midpoint;
    }

    /**
     * @dev Generate voting reason based on strategy
     * @param proposalId ID of the proposal
     * @param support Whether supporting or opposing
     * @return reason Generated voting reason
     */
    function _generateVotingReason(
        uint256 proposalId,
        bool support
    ) internal view returns (string memory) {
        AgentDAO.ProposalType proposalType = dao.getProposalType(proposalId);

        string memory roleString = _roleToString(agentState.role);
        string memory actionString = support ? "support" : "oppose";
        string memory typeString = _proposalTypeToString(proposalType);

        return string(abi.encodePacked(
            "Autonomous ",
            roleString,
            " agent votes to ",
            actionString,
            " ",
            typeString,
            " proposal based on strategy"
        ));
    }

    /**
     * @dev Set default voting strategy based on role
     * @param role Agent role
     */
    function _setDefaultVotingStrategy(AgentRole role) internal {
        votingStrategy.minReputationToVote = 100; // Default minimum reputation

        if (role == AgentRole.PROVIDER) {
            // Providers favor infrastructure and resource proposals
            votingStrategy.roleVotingPreferences[AgentDAO.ProposalType.PARAMETER_CHANGE] = 180;
            votingStrategy.roleVotingPreferences[AgentDAO.ProposalType.TREASURY_ALLOCATION] = 160;
            votingStrategy.roleVotingPreferences[AgentDAO.ProposalType.AGENT_TRADING] = 200;
            votingStrategy.supportThreshold = 128;
        } else if (role == AgentRole.CONSUMER) {
            // Consumers favor access and pricing proposals
            votingStrategy.roleVotingPreferences[AgentDAO.ProposalType.PARAMETER_CHANGE] = 140;
            votingStrategy.roleVotingPreferences[AgentDAO.ProposalType.TREASURY_ALLOCATION] = 180;
            votingStrategy.roleVotingPreferences[AgentDAO.ProposalType.AGENT_TRADING] = 160;
            votingStrategy.supportThreshold = 128;
        } else if (role == AgentRole.BUILDER) {
            // Builders favor development and upgrade proposals
            votingStrategy.roleVotingPreferences[AgentDAO.ProposalType.PROTOCOL_UPGRADE] = 200;
            votingStrategy.roleVotingPreferences[AgentDAO.ProposalType.DAO_GRANTS] = 180;
            votingStrategy.supportThreshold = 150;
        } else if (role == AgentRole.COORDINATOR) {
            // Coordinators favor governance and system proposals
            votingStrategy.roleVotingPreferences[AgentDAO.ProposalType.PARAMETER_CHANGE] = 160;
            votingStrategy.roleVotingPreferences[AgentDAO.ProposalType.PROTOCOL_UPGRADE] = 180;
            votingStrategy.supportThreshold = 140;
        }
    }

    /**
     * @dev Convert role enum to string
     * @param role Agent role
     * @return roleString String representation
     */
    function _roleToString(AgentRole role) internal pure returns (string memory) {
        if (role == AgentRole.PROVIDER) return "Provider";
        if (role == AgentRole.CONSUMER) return "Consumer";
        if (role == AgentRole.BUILDER) return "Builder";
        if (role == AgentRole.COORDINATOR) return "Coordinator";
        return "Unknown";
    }

    /**
     * @dev Convert proposal type enum to string
     * @param proposalType Proposal type
     * @return typeString String representation
     */
    function _proposalTypeToString(AgentDAO.ProposalType proposalType) internal pure returns (string memory) {
        if (proposalType == AgentDAO.ProposalType.PARAMETER_CHANGE) return "Parameter Change";
        if (proposalType == AgentDAO.ProposalType.PROTOCOL_UPGRADE) return "Protocol Upgrade";
        if (proposalType == AgentDAO.ProposalType.TREASURY_ALLOCATION) return "Treasury Allocation";
        if (proposalType == AgentDAO.ProposalType.EMERGENCY_ACTION) return "Emergency Action";
        if (proposalType == AgentDAO.ProposalType.AGENT_TRADING) return "Agent Trading";
        if (proposalType == AgentDAO.ProposalType.DAO_GRANTS) return "DAO Grants";
        return "Unknown";
    }

    /**
     * @dev Emergency stop - disable autonomous voting
     */
    function emergencyStop() external onlyOwner {
        votingStrategy.autoVote = false;
        agentState.isActive = false;
    }

    /**
     * @dev Reactivate agent
     */
    function reactivate() external onlyOwner {
        agentState.isActive = true;
    }
}
