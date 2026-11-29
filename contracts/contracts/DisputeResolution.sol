// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "@openzeppelin/contracts/security/Pausable.sol";
import "./AIPowerRental.sol";
import "./PaymentProcessor.sol";
import "./PerformanceVerifier.sol";

/**
 * @title Dispute Resolution
 * @dev Advanced dispute resolution contract with automated arbitration and evidence verification
 * @notice Handles disputes between AI service providers and consumers with fair resolution mechanisms
 */
contract DisputeResolution is Ownable, ReentrancyGuard, Pausable {

    // State variables
    AIPowerRental public aiPowerRental;
    PaymentProcessor public paymentProcessor;
    PerformanceVerifier public performanceVerifier;

    uint256 public disputeCounter;
    uint256 public arbitrationFeePercentage = 100; // 1% in basis points
    uint256 public evidenceSubmissionPeriod = 3 days;
    uint256 public arbitrationPeriod = 7 days;
    uint256 public escalationThreshold = 3; // Number of disputes before escalation
    uint256 public minArbitrators = 3;
    uint256 public maxArbitrators = 5;

    // Structs
    struct Dispute {
        uint256 disputeId;
        uint256 agreementId;
        address initiator;
        address respondent;
        DisputeStatus status;
        DisputeType disputeType;
        string reason;
        bytes32 evidenceHash;
        uint256 filingTime;
        uint256 evidenceDeadline;
        uint256 arbitrationDeadline;
        uint256 resolutionAmount;
        address winner;
        string resolutionReason;
        uint256 arbitratorCount;
        bool isEscalated;
        uint256 escalationLevel;
    }

    struct Evidence {
        uint256 evidenceId;
        uint256 disputeId;
        address submitter;
        string evidenceType;
        string evidenceData;
        bytes32 evidenceHash;
        uint256 submissionTime;
        bool isValid;
        uint256 verificationScore;
        address verifiedBy;
    }

    struct Arbitrator {
        address arbitratorAddress;
        bool isAuthorized;
        uint256 reputationScore;
        uint256 totalDisputes;
        uint256 successfulResolutions;
        uint256 lastActiveTime;
        ArbitratorStatus status;
    }

    struct ArbitrationVote {
        uint256 disputeId;
        address arbitrator;
        bool voteInFavorOfInitiator;
        uint256 confidence;
        string reasoning;
        uint256 voteTime;
        bool isValid;
    }

    struct EscalationRecord {
        uint256 disputeId;
        uint256 escalationLevel;
        address escalatedBy;
        string escalationReason;
        uint256 escalationTime;
        address[] assignedArbitrators;
    }

    // Enums
    enum DisputeStatus {
        Filed,
        EvidenceSubmitted,
        UnderReview,
        ArbitrationInProgress,
        Resolved,
        Escalated,
        Rejected,
        Expired
    }

    enum DisputeType {
        Performance,
        Payment,
        ServiceQuality,
        Availability,
        Other
    }

    enum ArbitratorStatus {
        Active,
        Inactive,
        Suspended,
        Retired
    }

    enum EvidenceType {
        PerformanceMetrics,
        Logs,
        Screenshots,
        Videos,
        Documents,
        Testimonials,
        BlockchainProof,
        ZKProof
    }

    // Mappings
    // internal: the flattened auto-getter exceeds the ABI encoder stack
    // (>=14 return values) without the optimizer; use getDispute().
    mapping(uint256 => Dispute) internal disputes;
    mapping(uint256 => Evidence[]) public disputeEvidence;
    mapping(uint256 => ArbitrationVote[]) public arbitrationVotes;
    mapping(uint256 => EscalationRecord) public escalations;
    mapping(address => Arbitrator) public arbitrators;
    mapping(address => uint256[]) public arbitratorDisputes;
    mapping(address => uint256[]) public userDisputes;
    mapping(uint256 => uint256) public agreementDisputes;
    mapping(address => bool) public authorizedArbitrators;
    mapping(uint256 => mapping(address => bool)) public hasVoted;
    // #3623: the CURRENT round's panel per dispute. arbitratorDisputes is an
    // append-only history, so after escalation the replaced round-1
    // arbitrators still "belonged" to the dispute and could vote on the
    // appeal while the new panel raced them. This list is cleared on
    // escalateDispute and rewritten by assignArbitrators, so membership
    // always means the live round.
    mapping(uint256 => address[]) public disputePanel;

    // Arrays for tracking
    address[] public authorizedArbitratorList;
    uint256[] public activeDisputes;

    // Events
    event DisputeFiled(
        uint256 indexed disputeId,
        uint256 indexed agreementId,
        address indexed initiator,
        address respondent,
        DisputeType disputeType,
        string reason
    );

    event EvidenceSubmitted(
        uint256 indexed disputeId,
        uint256 indexed evidenceId,
        address indexed submitter,
        string evidenceType,
        bytes32 evidenceHash
    );

    event EvidenceVerified(
        uint256 indexed disputeId,
        uint256 indexed evidenceId,
        bool isValid,
        uint256 verificationScore
    );

    event ArbitratorAssigned(
        uint256 indexed disputeId,
        address indexed arbitrator,
        uint256 escalationLevel
    );

    event ArbitrationVoteSubmitted(
        uint256 indexed disputeId,
        address indexed arbitrator,
        bool voteInFavorOfInitiator,
        uint256 confidence
    );

    event DisputeResolved(
        uint256 indexed disputeId,
        address indexed winner,
        uint256 resolutionAmount,
        string resolutionReason
    );

    event RentalResolutionFailed(
        uint256 indexed agreementId,
        address indexed winner,
        uint256 resolutionAmount
    );

    event DisputeExpired(uint256 indexed disputeId);

    event DisputeEscalated(
        uint256 indexed disputeId,
        uint256 escalationLevel,
        address indexed escalatedBy,
        string escalationReason
    );

    event ArbitratorAuthorized(
        address indexed arbitrator,
        uint256 reputationScore
    );

    event ArbitratorRevoked(
        address indexed arbitrator,
        string reason
    );

    event ArbitrationFeeCollected(
        uint256 indexed disputeId,
        uint256 feeAmount,
        address indexed collector
    );

    // Modifiers
    modifier onlyAuthorizedArbitrator() {
        require(authorizedArbitrators[msg.sender], "Not authorized arbitrator");
        _;
    }

    modifier disputeExists(uint256 _disputeId) {
        require(_disputeId < disputeCounter, "Dispute does not exist");
        _;
    }

    modifier validStatus(uint256 _disputeId, DisputeStatus _requiredStatus) {
        require(disputes[_disputeId].status == _requiredStatus, "Invalid dispute status");
        _;
    }

    modifier onlyParticipant(uint256 _disputeId) {
        require(
            msg.sender == disputes[_disputeId].initiator ||
            msg.sender == disputes[_disputeId].respondent,
            "Not dispute participant"
        );
        _;
    }

    modifier withinDeadline(uint256 _deadline) {
        require(block.timestamp <= _deadline, "Deadline passed");
        _;
    }

    modifier hasNotVoted(uint256 _disputeId) {
        require(!hasVoted[_disputeId][msg.sender], "Already voted");
        _;
    }

    // Constructor
    constructor(
        address _aiPowerRental,
        address _paymentProcessor,
        address _performanceVerifier
    ) {
        aiPowerRental = AIPowerRental(_aiPowerRental);
        paymentProcessor = PaymentProcessor(_paymentProcessor);
        performanceVerifier = PerformanceVerifier(_performanceVerifier);
        disputeCounter = 0;
    }

    /**
     * @dev Files a new dispute
     * @param _agreementId ID of the agreement being disputed
     * @param _respondent The other party in the dispute
     * @param _disputeType Type of dispute
     * @param _reason Reason for the dispute
     * @param _evidenceHash Hash of initial evidence
     */
    function fileDispute(
        uint256 _agreementId,
        address _respondent,
        DisputeType _disputeType,
        string memory _reason,
        bytes32 _evidenceHash
    ) external nonReentrant whenNotPaused returns (uint256) {
        require(_respondent != address(0), "Invalid respondent");
        require(_respondent != msg.sender, "Cannot dispute yourself");
        require(bytes(_reason).length > 0, "Reason required");

        // Verify agreement exists and get participants
        (
            ,
            address agreementProvider,
            address agreementConsumer,
            ,
            ,
            ,
            ,
            ,
            AIPowerRental.RentalStatus agreementStatus,
            ,
            ,

        ) = aiPowerRental.getRentalAgreement(_agreementId);
        require(agreementProvider != address(0), "Invalid agreement");
        // #3631: a panel dispute arbitrates a rental dispute — filing on an
        // agreement whose deposit is not in dispute (Created/Active/
        // Completed/Cancelled) seats a panel with nothing to decide, and
        // each extra panel dispute races the others for the same escrow.
        require(
            agreementStatus == AIPowerRental.RentalStatus.Disputed,
            "Agreement not disputed"
        );

        // Verify caller is a participant
        require(
            msg.sender == agreementProvider || msg.sender == agreementConsumer,
            "Not agreement participant"
        );

        // Verify respondent is the other participant
        address otherParticipant = msg.sender == agreementProvider ? agreementConsumer : agreementProvider;
        require(_respondent == otherParticipant, "Respondent not in agreement");

        // #3631: at most one UNRESOLVED panel dispute per agreement.
        // agreementDisputes stores the last-filed dispute; because this
        // guard keeps at most one unresolved, the last-filed is always the
        // live one. disputes[agreementDisputes[aid]].agreementId == aid is
        // the prior-existence test; the initiator check is needed because
        // agreementId and disputeId both start at 0, so the empty slot 0
        // would otherwise look like a prior dispute for agreement 0.
        uint256 priorDisputeId = agreementDisputes[_agreementId];
        if (
            disputes[priorDisputeId].agreementId == _agreementId &&
            disputes[priorDisputeId].initiator != address(0)
        ) {
            DisputeStatus priorStatus = disputes[priorDisputeId].status;
            require(
                priorStatus == DisputeStatus.Resolved ||
                priorStatus == DisputeStatus.Rejected ||
                priorStatus == DisputeStatus.Expired,
                "Open dispute already exists for agreement"
            );
        }

        uint256 disputeId = disputeCounter++;

        disputes[disputeId] = Dispute({
            disputeId: disputeId,
            agreementId: _agreementId,
            initiator: msg.sender,
            respondent: _respondent,
            status: DisputeStatus.Filed,
            disputeType: _disputeType,
            reason: _reason,
            evidenceHash: _evidenceHash,
            filingTime: block.timestamp,
            evidenceDeadline: block.timestamp + evidenceSubmissionPeriod,
            arbitrationDeadline: block.timestamp + evidenceSubmissionPeriod + arbitrationPeriod,
            resolutionAmount: 0,
            winner: address(0),
            resolutionReason: "",
            arbitratorCount: 0,
            isEscalated: false,
            escalationLevel: 1
        });

        userDisputes[msg.sender].push(disputeId);
        userDisputes[_respondent].push(disputeId);
        agreementDisputes[_agreementId] = disputeId;
        activeDisputes.push(disputeId);

        emit DisputeFiled(disputeId, _agreementId, msg.sender, _respondent, _disputeType, _reason);

        return disputeId;
    }

    /**
     * @dev Submits evidence for a dispute
     * @param _disputeId ID of the dispute
     * @param _evidenceType Type of evidence
     * @param _evidenceData Evidence data (can be IPFS hash, URL, etc.)
     */
    function submitEvidence(
        uint256 _disputeId,
        string memory _evidenceType,
        string memory _evidenceData
    ) external disputeExists(_disputeId) onlyParticipant(_disputeId) withinDeadline(disputes[_disputeId].evidenceDeadline) nonReentrant {
        Dispute storage dispute = disputes[_disputeId];

        require(dispute.status == DisputeStatus.Filed || dispute.status == DisputeStatus.EvidenceSubmitted, "Cannot submit evidence");

        uint256 evidenceId = disputeEvidence[_disputeId].length;
        bytes32 evidenceHash = keccak256(abi.encodePacked(_evidenceData, msg.sender, block.timestamp));

        disputeEvidence[_disputeId].push(Evidence({
            evidenceId: evidenceId,
            disputeId: _disputeId,
            submitter: msg.sender,
            evidenceType: _evidenceType,
            evidenceData: _evidenceData,
            evidenceHash: evidenceHash,
            submissionTime: block.timestamp,
            isValid: false,
            verificationScore: 0,
            verifiedBy: address(0)
        }));

        dispute.status = DisputeStatus.EvidenceSubmitted;

        emit EvidenceSubmitted(_disputeId, evidenceId, msg.sender, _evidenceType, evidenceHash);
    }

    /**
     * @dev Verifies evidence submitted in a dispute
     * @param _disputeId ID of the dispute
     * @param _evidenceId ID of the evidence
     * @param _isValid Whether the evidence is valid
     * @param _verificationScore Verification score (0-100)
     */
    function verifyEvidence(
        uint256 _disputeId,
        uint256 _evidenceId,
        bool _isValid,
        uint256 _verificationScore
    ) external onlyAuthorizedArbitrator disputeExists(_disputeId) nonReentrant {
        require(_evidenceId < disputeEvidence[_disputeId].length, "Invalid evidence ID");
        // #3633: only a member of the CURRENT panel may score evidence —
        // any authorized arbitrator could previously (re)score any
        // dispute's evidence, including disputes they were never assigned
        // to. Panel membership also excludes the dispute's parties, who
        // assignArbitrators bars from the panel.
        require(_isOnCurrentPanel(_disputeId, msg.sender), "Arbitrator not assigned");
        require(_verificationScore <= 100, "Score exceeds 100");

        Evidence storage evidence = disputeEvidence[_disputeId][_evidenceId];
        evidence.isValid = _isValid;
        evidence.verificationScore = _verificationScore;
        evidence.verifiedBy = msg.sender;

        emit EvidenceVerified(_disputeId, _evidenceId, _isValid, _verificationScore);
    }

    /**
     * @dev Assigns arbitrators to a dispute
     * @param _disputeId ID of the dispute
     * @param _arbitrators Array of arbitrator addresses
     */
    function assignArbitrators(
        uint256 _disputeId,
        address[] memory _arbitrators
    ) external onlyOwner disputeExists(_disputeId) nonReentrant {
        Dispute storage dispute = disputes[_disputeId];

        require(_arbitrators.length >= minArbitrators && _arbitrators.length <= maxArbitrators, "Invalid arbitrator count");

        // A re-assignment mid-arbitration keeps the old votes but lets the
        // caller swap the panel (#1108): only a fresh or escalated dispute may
        // be assigned a panel.
        require(
            dispute.arbitratorCount == 0 || dispute.status == DisputeStatus.Escalated,
            "Arbitrators already assigned"
        );
        for (uint256 i = 0; i < _arbitrators.length; i++) {
            require(authorizedArbitrators[_arbitrators[i]], "Arbitrator not authorized");
            require(_arbitrators[i] != dispute.initiator && _arbitrators[i] != dispute.respondent, "Conflict of interest");
            // Duplicates count as one arbitrator with two votes on the same
            // dispute — reject them (#1108).
            for (uint256 j = i + 1; j < _arbitrators.length; j++) {
                require(_arbitrators[i] != _arbitrators[j], "Duplicate arbitrator");
            }
        }

        dispute.arbitratorCount = _arbitrators.length;
        dispute.status = DisputeStatus.ArbitrationInProgress;
        // #3622: the deadline was fixed at filing (filingTime + evidence +
        // arbitration periods) and never moved, so a panel assigned late —
        // or re-assigned after escalation — inherited an already-past
        // deadline: no vote could land and any caller could resolve on
        // zero votes for the respondent. Each panel gets a full voting
        // window measured from ITS assignment.
        dispute.arbitrationDeadline = block.timestamp + arbitrationPeriod;
        // #3623: record THIS round's panel — the only membership source
        // submitArbitrationVote trusts.
        delete disputePanel[_disputeId];
        disputePanel[_disputeId] = _arbitrators;

        for (uint256 i = 0; i < _arbitrators.length; i++) {
            arbitratorDisputes[_arbitrators[i]].push(_disputeId);
            emit ArbitratorAssigned(_disputeId, _arbitrators[i], dispute.escalationLevel);
        }
    }

    /**
     * @dev Submits arbitration vote
     * @param _disputeId ID of the dispute
     * @param _voteInFavorOfInitiator Vote for initiator
     * @param _confidence Confidence level (0-100)
     * @param _reasoning Reasoning for the vote
     */
    function submitArbitrationVote(
        uint256 _disputeId,
        bool _voteInFavorOfInitiator,
        uint256 _confidence,
        string memory _reasoning
    ) external onlyAuthorizedArbitrator disputeExists(_disputeId) validStatus(_disputeId, DisputeStatus.ArbitrationInProgress) hasNotVoted(_disputeId) withinDeadline(disputes[_disputeId].arbitrationDeadline) nonReentrant {
        Dispute storage dispute = disputes[_disputeId];

        // Verify arbitrator sits on the CURRENT round's panel (#3623):
        // arbitratorDisputes is history and never clears, so a replaced
        // panel member would pass a history scan and decide the appeal.
        require(_isOnCurrentPanel(_disputeId, msg.sender), "Arbitrator not assigned");
        // #3630: a 0-weight vote still counted toward the panel and
        // triggered auto-resolution, so a unanimous zero-confidence
        // initiator slate lost to the respondent (0 > 0 is false) and one
        // low-confidence dissent could outweigh a majority.
        require(_confidence > 0, "Confidence must be positive");
        require(_confidence <= 100, "Confidence exceeds 100");  // #1108: unbounded confidence let one vote outweigh the whole panel

        arbitrationVotes[_disputeId].push(ArbitrationVote({
            disputeId: _disputeId,
            arbitrator: msg.sender,
            voteInFavorOfInitiator: _voteInFavorOfInitiator,
            confidence: _confidence,
            reasoning: _reasoning,
            voteTime: block.timestamp,
            isValid: true
        }));

        hasVoted[_disputeId][msg.sender] = true;

        // Update arbitrator stats
        Arbitrator storage arbitrator = arbitrators[msg.sender];
        arbitrator.totalDisputes++;
        arbitrator.lastActiveTime = block.timestamp;

        emit ArbitrationVoteSubmitted(_disputeId, msg.sender, _voteInFavorOfInitiator, _confidence);

        // Check if all arbitrators have voted
        if (arbitrationVotes[_disputeId].length == dispute.arbitratorCount) {
            _resolveDispute(_disputeId);
        }
    }

    /**
     * @dev Escalates a dispute to higher level
     * @param _disputeId ID of the dispute
     * @param _escalationReason Reason for escalation
     */
    function escalateDispute(
        uint256 _disputeId,
        string memory _escalationReason
    ) external onlyOwner disputeExists(_disputeId) nonReentrant {
        Dispute storage dispute = disputes[_disputeId];

        require(dispute.status == DisputeStatus.Resolved, "Cannot escalate unresolved dispute");
        require(dispute.escalationLevel < 3, "Max escalation level reached");

        // #3628: once the rental-side payout leg ran, the money already
        // moved — an escalated round finds di.resolved == true, skips the
        // payout, and would only flip the recorded winner while emitting
        // DisputeResolved with an amount that never pays. Forbid the
        // appeal after settlement; escalation stays available when the
        // payout leg failed or no rental-side record exists.
        AIPowerRental.DisputeInfo memory di = aiPowerRental.getDisputeInfo(dispute.agreementId);
        require(!di.exists || !di.resolved, "Cannot escalate: rental payout already settled");

        dispute.escalationLevel++;
        dispute.isEscalated = true;
        dispute.status = DisputeStatus.Escalated;

        // Reset the vote slate for the new round (#1108): the old votes and
        // hasVoted flags otherwise carry into the escalated arbitration —
        // panel members could never vote again and stale votes would count.
        for (uint256 i = 0; i < arbitrationVotes[_disputeId].length; i++) {
            hasVoted[_disputeId][arbitrationVotes[_disputeId][i].arbitrator] = false;
        }
        delete arbitrationVotes[_disputeId];
        dispute.arbitratorCount = 0;
        // #3623: the replaced panel loses voting rights with the slate —
        // assignArbitrators repopulates disputePanel for the new round.
        delete disputePanel[_disputeId];

        escalations[_disputeId] = EscalationRecord({
            disputeId: _disputeId,
            escalationLevel: dispute.escalationLevel,
            escalatedBy: msg.sender,
            escalationReason: _escalationReason,
            escalationTime: block.timestamp,
            assignedArbitrators: new address[](0)
        });

        emit DisputeEscalated(_disputeId, dispute.escalationLevel, msg.sender, _escalationReason);
    }

    /**
     * @dev Authorizes an arbitrator
     * @param _arbitrator Address of the arbitrator
     * @param _reputationScore Initial reputation score
     */
    function authorizeArbitrator(address _arbitrator, uint256 _reputationScore) external onlyOwner {
        require(_arbitrator != address(0), "Invalid arbitrator address");
        require(!authorizedArbitrators[_arbitrator], "Arbitrator already authorized");

        authorizedArbitrators[_arbitrator] = true;

        Arbitrator storage record = arbitrators[_arbitrator];
        if (record.arbitratorAddress == address(0)) {
            // First authorization — join the list exactly once. A
            // revoke/re-authorize cycle must not duplicate the entry or
            // wipe the accumulated stats (#3633).
            authorizedArbitratorList.push(_arbitrator);
        }
        record.arbitratorAddress = _arbitrator;
        record.isAuthorized = true;
        record.reputationScore = _reputationScore;
        record.lastActiveTime = block.timestamp;
        record.status = ArbitratorStatus.Active;
        // totalDisputes / successfulResolutions keep their stored values:
        // zero for a first authorization, preserved across re-auth.

        emit ArbitratorAuthorized(_arbitrator, _reputationScore);
    }

    /**
     * @dev Revokes arbitrator authorization
     * @param _arbitrator Address of the arbitrator
     * @param _reason Reason for revocation
     */
    function revokeArbitrator(address _arbitrator, string memory _reason) external onlyOwner {
        require(authorizedArbitrators[_arbitrator], "Arbitrator not authorized");

        authorizedArbitrators[_arbitrator] = false;
        arbitrators[_arbitrator].status = ArbitratorStatus.Suspended;

        emit ArbitratorRevoked(_arbitrator, _reason);
    }

    /**
     * @dev Resolves a dispute on the votes cast once the deadline has passed
     * (#1108). Requiring every assigned arbitrator to vote meant one silent
     * panel member froze the dispute forever; past the deadline any caller
     * may close it. Zero votes resolves for the respondent (no compensation).
     */
    function resolveDisputeAfterDeadline(
        uint256 _disputeId
    ) external disputeExists(_disputeId) nonReentrant {
        Dispute storage dispute = disputes[_disputeId];

        // #3629: a dispute that never got a panel can never reach a
        // decision — Filed/EvidenceSubmitted used to be stuck forever
        // because this function only accepted ArbitrationInProgress.
        // Past the full window (evidence + arbitration periods counted
        // from filing) it closes as Expired with no payout.
        if (dispute.status == DisputeStatus.Filed || dispute.status == DisputeStatus.EvidenceSubmitted) {
            require(block.timestamp > dispute.arbitrationDeadline, "Deadline has not passed");
            dispute.status = DisputeStatus.Expired;
            emit DisputeExpired(_disputeId);
            return;
        }

        require(dispute.status == DisputeStatus.ArbitrationInProgress, "Invalid dispute status");
        require(block.timestamp > dispute.arbitrationDeadline, "Deadline has not passed");
        _resolveDispute(_disputeId);
    }

    // Internal functions

    /**
     * @dev True when `_arbitrator` sits on the dispute's CURRENT panel
     * (#3623). disputePanel is the only membership source votes and
     * evidence scoring trust — arbitratorDisputes is append-only history.
     */
    function _isOnCurrentPanel(uint256 _disputeId, address _arbitrator) internal view returns (bool) {
        address[] storage panel = disputePanel[_disputeId];
        for (uint256 i = 0; i < panel.length; i++) {
            if (panel[i] == _arbitrator) {
                return true;
            }
        }
        return false;
    }

    function _resolveDispute(uint256 _disputeId) internal {
        Dispute storage dispute = disputes[_disputeId];
        ArbitrationVote[] storage votes = arbitrationVotes[_disputeId];

        uint256 votesForInitiator = 0;
        uint256 votesForRespondent = 0;
        uint256 totalConfidence = 0;
        uint256 weightedVotesForInitiator = 0;

        // Calculate weighted votes
        for (uint256 i = 0; i < votes.length; i++) {
            ArbitrationVote storage vote = votes[i];
            totalConfidence += vote.confidence;

            if (vote.voteInFavorOfInitiator) {
                votesForInitiator++;
                weightedVotesForInitiator += vote.confidence;
            } else {
                votesForRespondent++;
            }
        }

        // Determine winner based on weighted votes
        bool initiatorWins = weightedVotesForInitiator > (totalConfidence / 2);

        dispute.winner = initiatorWins ? dispute.initiator : dispute.respondent;
        dispute.status = DisputeStatus.Resolved;

        // Calculate resolution amount based on agreement
        (, address agreementProvider, , , uint256 agreementPrice, , , , , , , ) = aiPowerRental.getRentalAgreement(dispute.agreementId);

        // The escrowed price always goes to the winner (#1108 rework):
        // awarding 0 on a respondent win stranded the escrow (recorded
        // resolved, winner unpaid). Provider wins -> earned price;
        // consumer wins -> refund.
        dispute.resolutionAmount = agreementPrice;

        // Update arbitrator success rates
        for (uint256 i = 0; i < votes.length; i++) {
            ArbitrationVote storage vote = votes[i];
            Arbitrator storage arbitrator = arbitrators[vote.arbitrator];

            if ((vote.voteInFavorOfInitiator && initiatorWins) || (!vote.voteInFavorOfInitiator && !initiatorWins)) {
                arbitrator.successfulResolutions++;
            }
        }

        dispute.resolutionReason = initiatorWins ? "Evidence and reasoning support initiator" : "Evidence and reasoning support respondent";

        // The decision must move funds, not just a flag (#1108): when the
        // rental-side dispute record exists (filed through disputeRental) the
        // rental's resolveDispute pays the winner from the agreement escrow.
        // This contract must own the rental (onlyOwner there) for the call to
        // land. A dispute filed only on the panel — with no rental-side
        // record — still resolves, just without the payout leg.
        AIPowerRental.DisputeInfo memory di = aiPowerRental.getDisputeInfo(dispute.agreementId);
        if (di.exists && !di.resolved) {
            // _resolveInFavorOfProvider is the winner's side, not the
            // filing side (#1108 rework): the initiator may be the
            // provider or the consumer, so !initiatorWins paid the wrong
            // party whenever the provider filed.
            bool winnerIsProvider = dispute.winner == agreementProvider;
            try aiPowerRental.resolveDispute(dispute.agreementId, dispute.resolutionAmount, winnerIsProvider) {
            } catch {
                // resolveDispute is onlyOwner on the rental — when this
                // contract does not own the rental, or the escrow is
                // short, the call reverts and would re-freeze every
                // resolution path (#1108). The panel result stays final;
                // the failed payout leg is surfaced, not dropped.
                emit RentalResolutionFailed(dispute.agreementId, dispute.winner, dispute.resolutionAmount);
            }
        }

        emit DisputeResolved(_disputeId, dispute.winner, dispute.resolutionAmount, dispute.resolutionReason);
    }

    // View functions

    /**
     * @dev Gets dispute details (core fields).
     * @param _disputeId ID of the dispute
     *
     * §5.6: Dispute has 17 fields, exceeding the EVM stack depth in coverage
     * mode (no via_ir). Split into two view functions.
     */
    function getDispute(uint256 _disputeId)
        external
        view
        disputeExists(_disputeId)
        returns (
            uint256 disputeId,
            uint256 agreementId,
            address initiator,
            address respondent,
            DisputeStatus status,
            DisputeType disputeType,
            string memory reason,
            bytes32 evidenceHash,
            uint256 filingTime,
            uint256 resolutionAmount,
            address winner
        )
    {
        Dispute storage d = disputes[_disputeId];
        return (
            d.disputeId,
            d.agreementId,
            d.initiator,
            d.respondent,
            d.status,
            d.disputeType,
            d.reason,
            d.evidenceHash,
            d.filingTime,
            d.resolutionAmount,
            d.winner
        );
    }

    /**
     * @dev Gets dispute deadline/escalation fields.
     * @param _disputeId ID of the dispute
     */
    function getDisputeDeadlines(uint256 _disputeId)
        external
        view
        disputeExists(_disputeId)
        returns (
            uint256 evidenceDeadline,
            uint256 arbitrationDeadline,
            string memory resolutionReason,
            uint256 arbitratorCount,
            bool isEscalated,
            uint256 escalationLevel
        )
    {
        Dispute storage d = disputes[_disputeId];
        return (
            d.evidenceDeadline,
            d.arbitrationDeadline,
            d.resolutionReason,
            d.arbitratorCount,
            d.isEscalated,
            d.escalationLevel
        );
    }

    /**
     * @dev Gets evidence for a dispute
     * @param _disputeId ID of the dispute
     */
    function getDisputeEvidence(uint256 _disputeId)
        external
        view
        disputeExists(_disputeId)
        returns (Evidence[] memory)
    {
        return disputeEvidence[_disputeId];
    }

    /**
     * @dev Gets arbitration votes for a dispute
     * @param _disputeId ID of the dispute
     */
    function getArbitrationVotes(uint256 _disputeId)
        external
        view
        disputeExists(_disputeId)
        returns (ArbitrationVote[] memory)
    {
        return arbitrationVotes[_disputeId];
    }

    /**
     * @dev Gets arbitrator information
     * @param _arbitrator Address of the arbitrator
     */
    function getArbitrator(address _arbitrator)
        external
        view
        returns (Arbitrator memory)
    {
        return arbitrators[_arbitrator];
    }

    /**
     * @dev Gets all disputes for a user
     * @param _user Address of the user
     */
    function getUserDisputes(address _user)
        external
        view
        returns (uint256[] memory)
    {
        return userDisputes[_user];
    }

    /**
     * @dev Gets all disputes for an arbitrator
     * @param _arbitrator Address of the arbitrator
     */
    function getArbitratorDisputes(address _arbitrator)
        external
        view
        returns (uint256[] memory)
    {
        return arbitratorDisputes[_arbitrator];
    }

    /**
     * @dev Gets all authorized arbitrators
     */
    function getAuthorizedArbitrators()
        external
        view
        returns (address[] memory)
    {
        address[] memory activeArbitrators = new address[](authorizedArbitratorList.length);
        uint256 activeCount = 0;

        for (uint256 i = 0; i < authorizedArbitratorList.length; i++) {
            if (authorizedArbitrators[authorizedArbitratorList[i]]) {
                activeArbitrators[activeCount] = authorizedArbitratorList[i];
                activeCount++;
            }
        }

        // Create correctly sized array and copy elements
        address[] memory result = new address[](activeCount);
        for (uint256 i = 0; i < activeCount; i++) {
            result[i] = activeArbitrators[i];
        }

        return result;
    }

    /**
     * @dev Gets active disputes
     */
    function getActiveDisputes()
        external
        view
        returns (uint256[] memory)
    {
        uint256[] memory active = new uint256[](activeDisputes.length);
        uint256 activeCount = 0;

        for (uint256 i = 0; i < activeDisputes.length; i++) {
            if (disputes[activeDisputes[i]].status != DisputeStatus.Resolved &&
                disputes[activeDisputes[i]].status != DisputeStatus.Rejected &&
                disputes[activeDisputes[i]].status != DisputeStatus.Expired) {
                active[activeCount] = activeDisputes[i];
                activeCount++;
            }
        }

        // Create correctly sized array and copy elements
        uint256[] memory result = new uint256[](activeCount);
        for (uint256 i = 0; i < activeCount; i++) {
            result[i] = active[i];
        }

        return result;
    }

    /**
     * @dev Emergency pause function
     */
    function pause() external onlyOwner {
        _pause();
    }

    /**
     * @dev Unpause function
     */
    function unpause() external onlyOwner {
        _unpause();
    }
}
