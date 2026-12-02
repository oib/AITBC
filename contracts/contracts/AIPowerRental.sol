// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "@openzeppelin/contracts/security/Pausable.sol";
import "./ZKReceiptVerifier.sol";
import "./IEnergyPricing.sol";

/**
 * @title AI Power Rental Contract
 * @dev Smart contract for AI compute power rental agreements with performance verification
 * @notice Manages rental agreements between AI compute providers and consumers
 */
contract AIPowerRental is Ownable, ReentrancyGuard, Pausable {

    // State variables
    IERC20 public paymentToken;
    ZKReceiptVerifier public zkVerifier;
    IEnergyPricing public energyPricing;

    uint256 public agreementCounter;
    uint256 public platformFeePercentage = 250; // 2.5% in basis points
    uint256 public minRentalDuration = 3600; // 1 hour minimum
    uint256 public maxRentalDuration = 86400 * 30; // 30 days maximum
    /// @dev When true, new legacy (unprotected) rentals are blocked so that
    /// callers cannot bypass the energy floor by using createRental instead of
    /// createProtectedRental. Existing unprotected rentals are unaffected.
    bool public requireProtectedRentals;

    /// @dev Bounds for the caller-supplied ``settlementUnitScale`` on
    /// createProtectedRental (#3070 HIGH-2). The scale converts the energy
    /// floor into payment-token atomic units, so it must be at least the
    /// token's atomic units per whole token — 1e18 for the 18-decimal AITBC
    /// ERC-20. A smaller scale (e.g. 1) collapses the "protected" floor to a
    /// meaningless fraction of a token and lets a buyer fund below the real
    /// energy cost. The ceiling mirrors DynamicPricing's
    /// MAX_SETTLEMENT_UNIT_SCALE so an alternate IEnergyPricing implementation
    /// cannot be handed an out-of-range scale either.
    uint256 public constant MIN_SETTLEMENT_UNIT_SCALE = 1e18;
    uint256 public constant MAX_SETTLEMENT_UNIT_SCALE = 1e36;

    /// @dev Maximum age of a protected agreement between creation and
    /// funding (#3070 stale-floor hardening). The floor is pinned at
    /// creation; without a deadline a consumer could sit on an old agreement
    /// and fund it against a market that has moved. One day comfortably
    /// exceeds the coordinator quote lifetime while keeping the pin honest.
    uint256 public constant MAX_FUNDING_DELAY = 1 days;

    /// @dev Grace period after which an unresolved dispute no longer blocks
    /// settlement (#3070 dispute-escape hardening). Owner arbitration has no
    /// other timeout; without this a quiet owner key locks agreement funds
    /// forever. After the timeout either party (or anyone) can settle the
    /// agreement through the normal SLA path via expireDispute.
    uint256 public constant DISPUTE_TIMEOUT = 30 days;

    /// @dev Recipient of the platform fee at completion. Kept separate from
    /// ``owner()`` so transferring ownership to an operational wrapper (e.g.
    /// DisputeResolution, which has no token sweep) cannot trap accrued fees,
    /// and so a renounced owner cannot brick settlement through a zero-address
    /// ERC-20 transfer (#3070).
    address public feeRecipient;

    /// @dev Basis points of `price` withheld from the provider when the
    /// rental completes without a proven withinSLA performance submission
    /// (#1113). The withheld share is refunded to the consumer.
    uint256 public slaPenaltyBps = 5000;
    /// @dev Grace period after endTime during which the provider may still
    /// submit performance. Completing inside the window with no submission
    /// reverts; after it, a missing submission settles at the penalty rate.
    uint256 public performanceSubmissionWindow = 3 days;
    /// @dev Total tokens paid out of each agreement's deposit (provider +
    /// platform fee + consumer refund + dispute award). The contract holds
    /// pooled funds, so the dispute cap is measured against this per-
    /// agreement accounting rather than the raw balance (#1113).
    mapping(uint256 => uint256) public agreementPaidOut;

    // Structs
    struct RentalAgreement {
        uint256 agreementId;
        address provider;
        address consumer;
        uint256 duration;
        uint256 price;
        uint256 startTime;
        uint256 endTime;
        uint256 platformFee;
        RentalStatus status;
        PerformanceMetrics performance;
        string gpuModel;
        uint256 computeUnits;
        bytes32 performanceProof;
        /// @dev Settlement economics frozen at creation (#3070): the owner can
        /// still change slaPenaltyBps / performanceSubmissionWindow, but an
        /// active agreement settles under the terms it was created with —
        /// retroactive economics on live agreements are not possible.
        uint256 slaPenaltyBpsSnapshot;
        uint256 submissionWindowSnapshot;
        /// @dev Deadline granted when a dispute expires with no performance
        /// on record (#3513): the Disputed status blocks submitPerformance,
        /// so an agreement frozen mid-window gets a fresh submission period
        /// measured from the dispute expiry, not the original endTime.
        uint256 reopenedSubmissionDeadline;
    }

    struct PerformanceMetrics {
        uint256 responseTime;
        uint256 accuracy;
        uint256 availability;
        uint256 computePower;
        bool withinSLA;
        uint256 lastUpdateTime;
    }

    struct DisputeInfo {
        bool exists;
        address initiator;
        string reason;
        uint256 disputeTime;
        bool resolved;
        uint256 resolutionAmount;
    }

    struct RentalEnergyTerms {
        string resourceId;
        string modelId;
        uint256 gpuCount;
        uint256 settlementUnitScale;
        uint256 tbpWatts;
        uint256 eurPerKwh;
        uint256 aitPerEur;
        uint256 rateVersion;
        uint256 rateObservedAt;
        uint256 rateSubmittedAt;
        string rateSourceKind;
        uint256 profileRevision;
        uint256 netEnergyFloor;
        uint256 buyerMaxTotal;
        bool isProtected;
        uint256 createdAt;
        uint256 fundedAt;
        /// @dev Funding-time oracle observations (#3523). The creation-time
        /// fields above stay immutable so the stored energy terms remain
        /// internally consistent with netEnergyFloor and quoteDigest; the
        /// funding-time values are recorded here for auditability only.
        uint256 fundedTbpWatts;
        uint256 fundedEurPerKwh;
        uint256 fundedAitPerEur;
        uint256 fundedRateVersion;
        uint256 fundedRateObservedAt;
        uint256 fundedRateSubmittedAt;
        string fundedRateSourceKind;
        uint256 fundedProfileRevision;
        /// @dev Digest of the signed energy quote this agreement was created
        /// from (#3070 CRIT-1 chain side). The coordinator reads it back and
        /// compares it against the quote digest it verified, binding the
        /// on-chain agreement to one specific quote/job. bytes32(0) is
        /// rejected at creation — an unbound protected agreement cannot exist.
        bytes32 quoteDigest;
        /// @dev Latest time startRental may pull payment (createdAt +
        /// MAX_FUNDING_DELAY). Bounds how long the pinned floor can be stale.
        uint256 fundingDeadline;
    }

    // Enums
    enum RentalStatus {
        Created,
        Active,
        Completed,
        Disputed,
        Cancelled,
        Expired
    }

    // Mappings
    // §5.6: rentalAgreements is internal because the auto-generated public
    // getter returns the full struct (12 fields + nested PerformanceMetrics =
    // 17+ ABI-encoded values), which exceeds the EVM stack depth in coverage
    // mode. Use getRentalAgreement() and getRentalPerformance() instead.
    mapping(uint256 => RentalAgreement) internal rentalAgreements;
    mapping(uint256 => DisputeInfo) public disputes;
    // §5.6: RentalEnergyTerms has 18 fields; the auto-generated getter would
    // exceed the EVM stack depth in coverage mode. Use getRentalEnergyTerms().
    mapping(uint256 => RentalEnergyTerms) internal rentalEnergyTerms;
    mapping(address => uint256[]) public providerAgreements;
    mapping(address => uint256[]) public consumerAgreements;
    mapping(address => bool) public authorizedProviders;
    mapping(address => bool) public authorizedConsumers;
    /// @dev Per-agreement provider consent (#3070): a consumer cannot name an
    /// arbitrary authorized provider and have them bound to terms they never
    /// saw. The named provider must call acceptAgreement before startRental
    /// can pull funds. Providers can still cancelRental while status is
    /// Created, so acceptance is not a one-way trap.
    mapping(uint256 => bool) public providerAccepted;

    // Events
    event AgreementCreated(
        uint256 indexed agreementId,
        address indexed provider,
        address indexed consumer,
        uint256 duration,
        uint256 price,
        string gpuModel,
        uint256 computeUnits
    );

    event ProtectedAgreementCreated(
        uint256 indexed agreementId,
        address indexed provider,
        address indexed consumer,
        string resourceId,
        string modelId,
        uint256 gpuCount,
        uint256 duration,
        uint256 price,
        uint256 platformFee,
        uint256 netEnergyFloor
    );

    event AgreementStarted(
        uint256 indexed agreementId,
        uint256 startTime,
        uint256 endTime
    );

    event AgreementCompleted(
        uint256 indexed agreementId,
        uint256 completionTime,
        bool withinSLA
    );

    event PaymentProcessed(
        uint256 indexed agreementId,
        address indexed provider,
        uint256 amount,
        uint256 platformFee
    );

    event PerformanceSubmittedUnverified(
        uint256 indexed agreementId, uint256 responseTime, uint256 accuracy, uint256 availability, uint256 computePower
    );
    event PerformanceSubmitted(
        uint256 indexed agreementId,
        uint256 responseTime,
        uint256 accuracy,
        uint256 availability,
        bool withinSLA
    );

    event DisputeFiled(
        uint256 indexed agreementId,
        address indexed initiator,
        string reason
    );

    event DisputeResolved(
        uint256 indexed agreementId,
        uint256 resolutionAmount,
        bool resolvedInFavorOfProvider
    );

    event ProviderAuthorized(address indexed provider);
    event ProviderRevoked(address indexed provider);
    event ConsumerAuthorized(address indexed consumer);
    event ConsumerRevoked(address indexed consumer);
    event AgreementAccepted(uint256 indexed agreementId, address indexed provider);
    event DisputeExpired(uint256 indexed agreementId, uint256 settledAt);
    event RentalCancelled(uint256 indexed agreementId, address indexed cancelledBy);
    event EnergyPricingUpdated(address indexed energyPricing);
    event FeeRecipientUpdated(address indexed feeRecipient);
    event PlatformFeeUpdated(uint256 feePercentage);
    event SLAPenaltyUpdated(uint256 penaltyBps);
    event PerformanceSubmissionWindowUpdated(uint256 windowSeconds);
    event RequireProtectedRentalsUpdated(bool required);

    // Modifiers
    modifier onlyAuthorizedProvider() {
        require(authorizedProviders[msg.sender], "Not authorized provider");
        _;
    }

    modifier onlyAuthorizedConsumer() {
        require(authorizedConsumers[msg.sender], "Not authorized consumer");
        _;
    }

    modifier onlyParticipant(uint256 _agreementId) {
        require(
            rentalAgreements[_agreementId].provider == msg.sender ||
            rentalAgreements[_agreementId].consumer == msg.sender,
            "Not agreement participant"
        );
        _;
    }

    modifier agreementExists(uint256 _agreementId) {
        require(_agreementId < agreementCounter, "Agreement does not exist");
        _;
    }

    modifier validStatus(uint256 _agreementId, RentalStatus _requiredStatus) {
        require(rentalAgreements[_agreementId].status == _requiredStatus, "Invalid agreement status");
        _;
    }

    // Constructor
    constructor(
        address _paymentToken,
        address _zkVerifier,
        address _groth16Verifier
    ) {
        // Immutable contract: a zero address from a deploy-script typo cannot be corrected
        // afterwards. A zero verifier is the worse case -- proof checks would revert
        // rather than pass, but the contract is permanently unusable either way.
        require(_paymentToken != address(0), "payment token cannot be zero address");
        require(_zkVerifier != address(0), "ZK verifier cannot be zero address");
        // _groth16Verifier is accepted for deploy-script compatibility but
        // unused — the contract never read it (#3528).
        paymentToken = IERC20(_paymentToken);
        zkVerifier = ZKReceiptVerifier(_zkVerifier);
        feeRecipient = msg.sender;
        agreementCounter = 0;
    }

    /**
     * @dev Creates a new rental agreement
     * @param _provider Address of the compute provider
     * @param _consumer Address of the compute consumer
     * @param _duration Duration in seconds
     * @param _price Total price in AITBC tokens
     * @param _gpuModel GPU model being rented
     * @param _computeUnits Amount of compute units
     */
    function createRental(
        address _provider,
        address _consumer,
        uint256 _duration,
        uint256 _price,
        string memory _gpuModel,
        uint256 _computeUnits
    ) external onlyAuthorizedConsumer nonReentrant whenNotPaused returns (uint256) {
        require(_duration >= minRentalDuration, "Duration too short");
        require(_duration <= maxRentalDuration, "Duration too long");
        require(_price > 0, "Price must be positive");
        require(authorizedProviders[_provider], "Provider not authorized");
        // Block new legacy rentals when the operator has enabled protected-only
        // mode. Existing unprotected rentals are not affected.
        require(!requireProtectedRentals, "Legacy rentals disabled; use createProtectedRental");

        uint256 agreementId = agreementCounter++;
        uint256 platformFee = (_price * platformFeePercentage) / 10000;

        rentalAgreements[agreementId] = RentalAgreement({
            agreementId: agreementId,
            provider: _provider,
            consumer: _consumer,
            duration: _duration,
            price: _price,
            startTime: 0,
            endTime: 0,
            platformFee: platformFee,
            status: RentalStatus.Created,
            performance: PerformanceMetrics({
                responseTime: 0,
                accuracy: 0,
                availability: 0,
                computePower: 0,
                withinSLA: false,
                lastUpdateTime: 0
            }),
            gpuModel: _gpuModel,
            computeUnits: _computeUnits,
            performanceProof: bytes32(0),
            slaPenaltyBpsSnapshot: slaPenaltyBps,
            submissionWindowSnapshot: performanceSubmissionWindow,
            reopenedSubmissionDeadline: 0
        });

        providerAgreements[_provider].push(agreementId);
        consumerAgreements[_consumer].push(agreementId);

        emit AgreementCreated(
            agreementId,
            _provider,
            _consumer,
            _duration,
            _price,
            _gpuModel,
            _computeUnits
        );

        return agreementId;
    }

    /**
     * @dev Creates a protected fixed-duration GPU rental with an energy-cost floor.
     * @param _provider Address of the compute provider
     * @param _consumer Address of the compute consumer
     * @param _resourceId Registered resource identifier
     * @param _modelId GPU model as registered for the resource
     * @param _gpuCount Number of GPUs of this resource
     * @param _duration Duration in seconds
     * @param _price Provider principal in AITBC tokens (must cover the floor)
     * @param _buyerMaxTotal Maximum total the buyer authorizes (principal + platform fee)
     * @param _settlementUnitScale Atomic units per settlement token (e.g. 1e18 for 18-decimal AITBC)
     * @param _quoteDigest Digest of the signed energy quote this agreement funds (#3070 CRIT-1);
     *        must be non-zero so every protected agreement is bound to exactly one quote
     */
    function createProtectedRental(
        address _provider,
        address _consumer,
        string memory _resourceId,
        string memory _modelId,
        uint256 _gpuCount,
        uint256 _duration,
        uint256 _price,
        uint256 _buyerMaxTotal,
        uint256 _settlementUnitScale,
        bytes32 _quoteDigest
    ) external onlyAuthorizedConsumer nonReentrant whenNotPaused returns (uint256) {
        require(_duration >= minRentalDuration, "Duration too short");
        require(_duration <= maxRentalDuration, "Duration too long");
        require(_price > 0, "Price must be positive");
        require(_consumer == msg.sender, "Consumer must be caller");
        require(authorizedProviders[_provider], "Provider not authorized");
        require(address(energyPricing) != address(0), "Energy pricing not configured");
        // #3070 HIGH-2: the settlement scale denominates the energy floor in
        // payment-token atomic units. A scale below the token's own
        // atomic-per-token scale (1e18 for AITBC) collapses the floor to a
        // meaningless fraction; DynamicPricing's ceiling is mirrored so no
        // IEnergyPricing implementation can be handed an out-of-range value.
        require(
            _settlementUnitScale >= MIN_SETTLEMENT_UNIT_SCALE &&
                _settlementUnitScale <= MAX_SETTLEMENT_UNIT_SCALE,
            "Settlement unit scale out of range"
        );
        // #3070 CRIT-1 chain side: the agreement must carry the digest of the
        // signed quote it funds so the coordinator can prove — by reading the
        // agreement back — that this escrow backs THIS quote and job, not a
        // dust agreement naming the same provider.
        require(_quoteDigest != bytes32(0), "Quote digest required");

        IEnergyPricing.EnergyProfile memory profile = energyPricing.getEnergyProfile(_resourceId);
        require(profile.enabled, "Energy profile disabled");
        require(_provider == profile.provider, "Provider does not match registered resource");
        require(
            keccak256(bytes(_modelId)) == keccak256(bytes(profile.modelId)),
            "Model does not match registered resource"
        );

        (uint256 netFloor, bool valid, ) = energyPricing.getEnergyFloor(
            _resourceId,
            _gpuCount,
            _duration,
            _settlementUnitScale
        );
        require(valid, "Energy floor is not valid");
        require(_price >= netFloor, "Price below energy floor");

        uint256 platformFee = (_price * platformFeePercentage) / 10000;
        uint256 totalAmount = _price + platformFee;
        require(totalAmount <= _buyerMaxTotal, "Buyer cap exceeded");

        IEnergyPricing.EnergyRate memory rate = energyPricing.getEnergyRate();
        require(rate.enabled, "Energy rate disabled");

        uint256 agreementId = agreementCounter++;

        rentalAgreements[agreementId] = RentalAgreement({
            agreementId: agreementId,
            provider: _provider,
            consumer: _consumer,
            duration: _duration,
            price: _price,
            startTime: 0,
            endTime: 0,
            platformFee: platformFee,
            status: RentalStatus.Created,
            performance: PerformanceMetrics({
                responseTime: 0,
                accuracy: 0,
                availability: 0,
                computePower: 0,
                withinSLA: false,
                lastUpdateTime: 0
            }),
            gpuModel: _modelId,
            computeUnits: 0,
            performanceProof: bytes32(0),
            slaPenaltyBpsSnapshot: slaPenaltyBps,
            submissionWindowSnapshot: performanceSubmissionWindow,
            reopenedSubmissionDeadline: 0
        });

        rentalEnergyTerms[agreementId] = RentalEnergyTerms({
            resourceId: _resourceId,
            modelId: _modelId,
            gpuCount: _gpuCount,
            settlementUnitScale: _settlementUnitScale,
            tbpWatts: profile.tbpWatts,
            eurPerKwh: profile.eurPerKwh,
            aitPerEur: rate.aitPerEur,
            rateVersion: rate.version,
            rateObservedAt: rate.observedAt,
            rateSubmittedAt: rate.submittedAt,
            rateSourceKind: rate.sourceKind,
            profileRevision: profile.revision,
            netEnergyFloor: netFloor,
            buyerMaxTotal: _buyerMaxTotal,
            isProtected: true,
            createdAt: block.timestamp,
            fundedAt: 0,
            fundedTbpWatts: 0,
            fundedEurPerKwh: 0,
            fundedAitPerEur: 0,
            fundedRateVersion: 0,
            fundedRateObservedAt: 0,
            fundedRateSubmittedAt: 0,
            fundedRateSourceKind: "",
            fundedProfileRevision: 0,
            quoteDigest: _quoteDigest,
            fundingDeadline: block.timestamp + MAX_FUNDING_DELAY
        });

        providerAgreements[_provider].push(agreementId);
        consumerAgreements[_consumer].push(agreementId);

        emit AgreementCreated(
            agreementId,
            _provider,
            _consumer,
            _duration,
            _price,
            _modelId,
            0
        );
        emit ProtectedAgreementCreated(
            agreementId,
            _provider,
            _consumer,
            _resourceId,
            _modelId,
            _gpuCount,
            _duration,
            _price,
            platformFee,
            netFloor
        );

        return agreementId;
    }

    /**
     * @dev Provider consent for a Created agreement (#3070). Without this a
     * consumer could name any authorized provider and bind them to terms they
     * never agreed to. Acceptance is required before startRental can pull
     * funds; the provider may still cancelRental while the agreement is
     * Created, so consent stays revocable until funding.
     * @param _agreementId ID of the agreement to accept
     */
    function acceptAgreement(uint256 _agreementId)
        external
        agreementExists(_agreementId)
        nonReentrant
    {
        RentalAgreement storage agreement = rentalAgreements[_agreementId];
        require(agreement.status == RentalStatus.Created, "Agreement not awaiting acceptance");
        require(msg.sender == agreement.provider, "Only agreement provider can accept");
        require(authorizedProviders[msg.sender], "Provider not authorized");
        require(!providerAccepted[_agreementId], "Provider already accepted");

        providerAccepted[_agreementId] = true;
        emit AgreementAccepted(_agreementId, msg.sender);
    }

    /**
     * @dev Starts a rental agreement and locks payment
     * @param _agreementId ID of the agreement to start
     */
    function startRental(uint256 _agreementId)
        external
        agreementExists(_agreementId)
        validStatus(_agreementId, RentalStatus.Created)
        nonReentrant
        whenNotPaused
    {
        RentalAgreement storage agreement = rentalAgreements[_agreementId];

        require(msg.sender == agreement.consumer, "Only consumer can start");
        // #3070: funding requires the named provider's explicit consent and
        // re-validates that both parties are still authorized — an agreement
        // created before a revocation must not pull funds afterwards.
        require(providerAccepted[_agreementId], "Provider has not accepted the agreement");
        require(authorizedProviders[agreement.provider], "Provider authorization revoked");
        require(authorizedConsumers[agreement.consumer], "Consumer authorization revoked");

        uint256 totalAmount = agreement.price + agreement.platformFee;

        RentalEnergyTerms storage terms = rentalEnergyTerms[_agreementId];
        if (terms.isProtected) {
            require(address(energyPricing) != address(0), "Energy pricing not configured");
            // #3070 stale-floor hardening: the pinned floor may not be funded
            // arbitrarily late — bound the creation-to-funding window.
            require(block.timestamp <= terms.fundingDeadline, "Funding deadline passed");

            // §5.1: the floor was pinned at createProtectedRental time and
            // frozen in terms.netEnergyFloor. Re-computing from the live oracle
            // here would re-price the quote: if the rate moved up, a valid
            // quote would be rejected; if it moved down, a below-floor quote
            // could be accepted. Use the pinned floor for the price check.
            // The pinned-floor and buyer-cap re-checks that used to live here
            // were tautologies: price, platformFee, netEnergyFloor and
            // buyerMaxTotal are all immutable and the same inequalities were
            // enforced at createProtectedRental (#3528).

            // Verify the profile is still enabled and the provider/model still
            // match, but do not re-price.
            IEnergyPricing.EnergyProfile memory profile = energyPricing.getEnergyProfile(terms.resourceId);
            require(profile.enabled, "Energy profile disabled");
            require(
                agreement.provider == profile.provider,
                "Provider does not match registered resource"
            );
            require(
                keccak256(bytes(agreement.gpuModel)) == keccak256(bytes(profile.modelId)),
                "Model does not match registered resource"
            );

            // Check rate validity (enabled, not stale) via getEnergyFloor's
            // `valid` return, but discard the recomputed floor and use the
            // pinned value for the price comparison.
            (, bool valid, ) = energyPricing.getEnergyFloor(
                terms.resourceId,
                terms.gpuCount,
                agreement.duration,
                terms.settlementUnitScale
            );
            require(valid, "Energy rate stale or invalid at funding");

            IEnergyPricing.EnergyRate memory rate = energyPricing.getEnergyRate();
            require(rate.enabled, "Energy rate disabled at funding");

            // Snapshot the funding-time energy terms into the separate
            // funded* fields (#3523). The creation-time snapshot, the pinned
            // floor, and the quote digest stay immutable so the stored terms
            // remain internally consistent; the price and platform fee were
            // frozen at creation and are not changed here.
            terms.fundedTbpWatts = profile.tbpWatts;
            terms.fundedEurPerKwh = profile.eurPerKwh;
            terms.fundedAitPerEur = rate.aitPerEur;
            terms.fundedRateVersion = rate.version;
            terms.fundedRateObservedAt = rate.observedAt;
            terms.fundedRateSubmittedAt = rate.submittedAt;
            terms.fundedRateSourceKind = rate.sourceKind;
            terms.fundedProfileRevision = profile.revision;
            terms.fundedAt = block.timestamp;
        }

        // §5.4: explicit balance and allowance checks before transferFrom so
        // the failure is diagnosable rather than a generic "Payment transfer
        // failed" that could mean anything.
        require(
            paymentToken.balanceOf(msg.sender) >= totalAmount,
            "Insufficient token balance"
        );
        require(
            paymentToken.allowance(msg.sender, address(this)) >= totalAmount,
            "Insufficient token allowance"
        );

        // Transfer tokens from consumer to contract
        require(
            paymentToken.transferFrom(msg.sender, address(this), totalAmount),
            "Payment transfer failed"
        );

        agreement.startTime = block.timestamp;
        agreement.endTime = block.timestamp + agreement.duration;
        agreement.status = RentalStatus.Active;

        emit AgreementStarted(_agreementId, agreement.startTime, agreement.endTime);
    }

    /**
     * @dev Completes a rental agreement and processes payment
     * @param _agreementId ID of the agreement to complete
     */
    function completeRental(uint256 _agreementId)
        external
        agreementExists(_agreementId)
        validStatus(_agreementId, RentalStatus.Active)
        onlyParticipant(_agreementId)
        nonReentrant
        whenNotPaused
    {
        _settleCompletedAgreement(_agreementId);
    }

    /**
     * @dev Settles an Active agreement past its end time: status -> Completed
     * and the SLA-priced payout. Shared by completeRental (participant call)
     * and expireDispute (owner-quiet escape). Settlement economics come from
     * the per-agreement snapshots taken at creation (#3070), not the live
     * owner-mutable parameters.
     */
    function _settleCompletedAgreement(uint256 _agreementId) internal {
        RentalAgreement storage agreement = rentalAgreements[_agreementId];

        require(block.timestamp >= agreement.endTime, "Rental period not ended");

        // #1113: a missing performance submission gets a grace window —
        // completing inside it would let the consumer cut off a provider
        // who is still inside the submission period. The window length is the
        // snapshot frozen at creation, not the live owner-mutable value.
        if (agreement.performance.lastUpdateTime == 0) {
            uint256 deadline = agreement.endTime + agreement.submissionWindowSnapshot;
            if (agreement.reopenedSubmissionDeadline > deadline) {
                deadline = agreement.reopenedSubmissionDeadline;
            }
            require(
                block.timestamp >= deadline,
                "Performance submission window open"
            );
        }

        agreement.status = RentalStatus.Completed;

        // #1113: payment follows the SLA result. withinSLA pays the full
        // price; a proven-false or never-submitted SLA pays the provider
        // price*(10000-slaPenaltyBps)/10000 and refunds the withheld share
        // to the consumer. The platform fee always goes to feeRecipient.
        // Both knobs are the creation-time snapshots (#3070).
        uint256 providerAmount;
        uint256 consumerRefund;
        if (agreement.performance.withinSLA) {
            providerAmount = agreement.price;
        } else {
            providerAmount = (agreement.price * (10000 - agreement.slaPenaltyBpsSnapshot)) / 10000;
            consumerRefund = agreement.price - providerAmount;
        }
        uint256 platformFeeAmount = agreement.platformFee;

        agreementPaidOut[_agreementId] += providerAmount + platformFeeAmount + consumerRefund;

        if (providerAmount > 0) {
            require(
                paymentToken.transfer(agreement.provider, providerAmount),
                "Provider payment failed"
            );
        }

        if (platformFeeAmount > 0) {
            require(
                paymentToken.transfer(feeRecipient, platformFeeAmount),
                "Platform fee transfer failed"
            );
        }

        if (consumerRefund > 0) {
            require(
                paymentToken.transfer(agreement.consumer, consumerRefund),
                "Consumer refund failed"
            );
        }

        emit PaymentProcessed(_agreementId, agreement.provider, providerAmount, platformFeeAmount);
        emit AgreementCompleted(_agreementId, block.timestamp, agreement.performance.withinSLA);
    }

    /**
     * @dev Owner-quiet escape for stuck disputes (#3070). DisputeResolution
     * arbitration is onlyOwner with no timeout: if the owner key goes quiet,
     * agreement funds would lock forever. After DISPUTE_TIMEOUT the dispute
     * is marked resolved-without-award and the agreement settles through the
     * normal SLA path — identical economics to an undisputed completion.
     * Permissionless: either party benefits from an unstickable settlement.
     * @param _agreementId ID of the disputed agreement
     */
    function expireDispute(uint256 _agreementId)
        external
        agreementExists(_agreementId)
        nonReentrant
        whenNotPaused
    {
        DisputeInfo storage dispute = disputes[_agreementId];
        require(dispute.exists, "No dispute exists");
        require(!dispute.resolved, "Dispute already resolved");
        require(
            block.timestamp >= dispute.disputeTime + DISPUTE_TIMEOUT,
            "Dispute timeout not reached"
        );
        require(
            rentalAgreements[_agreementId].status == RentalStatus.Disputed,
            "Agreement is not disputed"
        );

        dispute.resolved = true;
        // Return to Active so the provider can submit performance again;
        // the SLA-priced payout is exactly what an undisputed completion pays.
        RentalAgreement storage agreement = rentalAgreements[_agreementId];
        agreement.status = RentalStatus.Active;

        // #3513: Disputed status blocks submitPerformance, so an agreement
        // frozen by a consumer-filed dispute can lose its entire submission
        // window to the freeze — settling here would charge the missing-
        // performance SLA penalty that the dispute itself caused. Re-open
        // the window from the expiry timestamp; once it lapses (or the
        // provider submits), settlement proceeds through the normal path.
        if (agreement.performance.lastUpdateTime == 0) {
            agreement.reopenedSubmissionDeadline =
                block.timestamp + agreement.submissionWindowSnapshot;
        } else {
            _settleCompletedAgreement(_agreementId);
        }

        emit DisputeExpired(_agreementId, block.timestamp);
    }

    /**
     * @dev Files a dispute for a rental agreement
     * @param _agreementId ID of the agreement
     * @param _reason Reason for the dispute
     */
    function disputeRental(uint256 _agreementId, string memory _reason)
        external
        agreementExists(_agreementId)
        onlyParticipant(_agreementId)
        nonReentrant
    {
        RentalAgreement storage agreement = rentalAgreements[_agreementId];

        // #1113: disputes are only meaningful while the deposit is still
        // held. A Completed agreement has already paid out its full deposit;
        // letting it be disputed enabled a second payout drawn from other
        // agreements' pooled funds.
        require(
            agreement.status == RentalStatus.Active,
            "Cannot dispute this agreement"
        );

        require(!disputes[_agreementId].exists, "Dispute already exists");

        disputes[_agreementId] = DisputeInfo({
            exists: true,
            initiator: msg.sender,
            reason: _reason,
            disputeTime: block.timestamp,
            resolved: false,
            resolutionAmount: 0
        });

        agreement.status = RentalStatus.Disputed;

        emit DisputeFiled(_agreementId, msg.sender, _reason);
    }

    /**
     * @dev Submits performance metrics for a rental agreement
     * @param _agreementId ID of the agreement
     * @param _responseTime Response time in milliseconds
     * @param _accuracy Accuracy percentage (0-100)
     * @param _availability Availability percentage (0-100)
     * @param _computePower Compute power utilized
     * @param _zkProof Zero-knowledge proof for performance verification
     */
    function submitPerformance(
        uint256 _agreementId,
        uint256 _responseTime,
        uint256 _accuracy,
        uint256 _availability,
        uint256 _computePower,
        bytes memory _zkProof
    ) external agreementExists(_agreementId) onlyAuthorizedProvider {
        RentalAgreement storage agreement = rentalAgreements[_agreementId];

        require(agreement.status == RentalStatus.Active, "Agreement not active");
        // #3070 HIGH-4: SLA is the named provider's attestation. Without this
        // binding any authorized provider could submit — or overwrite — the
        // performance record of a competitor's active rental, and the catch
        // path wrote lastUpdateTime for garbage, waiving the missing-
        // performance waiting period at completion.
        require(msg.sender == agreement.provider, "Only agreement provider can submit performance");

        // #3070 HIGH-6: the deployed verifier reverts unconditionally
        // (#1100), so withinSLA can never be true today — but the old code
        // shape lied about the failure semantics: a verifier returning
        // `false` reverted the whole submission via require(proofValid)
        // while a revert recorded an unverified submission, and the
        // distinction was accidental. Now every non-true outcome — revert,
        // malformed returndata, or an explicit false — lands in the same
        // unverified path: metrics recorded, withinSLA=false, no SLA credit.
        // #3522: try/catch does not catch return-data decode failures — a
        // verifier returning empty or short returndata reverts the whole
        // submission despite the documented unverified path. The
        // low-level staticcall + explicit length check treats any response
        // shorter than a bool word as unverified.
        (bool callOk, bytes memory ret) = address(zkVerifier).staticcall(
            abi.encodeWithSignature(
                "verifyPerformanceProof(uint256,uint256,uint256,uint256,uint256,bytes)",
                _agreementId,
                _responseTime,
                _accuracy,
                _availability,
                _computePower,
                _zkProof
            )
        );
        // Compare the raw word instead of abi.decode: a malformed 32-byte
        // word that is neither 0 nor 1 would make abi.decode itself revert,
        // reintroducing the very hole this fixes. Only the canonical true
        // encoding counts as verified.
        bool proofValid =
            callOk && ret.length >= 32 && abi.decode(ret, (bytes32)) == bytes32(uint256(1));

        if (!proofValid) {
            agreement.performance = PerformanceMetrics({
                responseTime: _responseTime,
                accuracy: _accuracy,
                availability: _availability,
                computePower: _computePower,
                withinSLA: false,
                lastUpdateTime: block.timestamp
            });
            emit PerformanceSubmittedUnverified(_agreementId, _responseTime, _accuracy, _availability, _computePower);
            return;
        }

        agreement.performance = PerformanceMetrics({
            responseTime: _responseTime,
            accuracy: _accuracy,
            availability: _availability,
            computePower: _computePower,
            withinSLA: _calculateSLA(_responseTime, _accuracy, _availability),
            lastUpdateTime: block.timestamp
        });

        agreement.performanceProof = keccak256(_zkProof);

        emit PerformanceSubmitted(
            _agreementId,
            _responseTime,
            _accuracy,
            _availability,
            agreement.performance.withinSLA
        );
    }

    /**
     * @dev Authorizes a provider to offer compute services
     * @param _provider Address of the provider
     */
    function authorizeProvider(address _provider) external onlyOwner {
        authorizedProviders[_provider] = true;
        emit ProviderAuthorized(_provider);
    }

    /**
     * @dev Revokes provider authorization
     * @param _provider Address of the provider
     */
    function revokeProvider(address _provider) external onlyOwner {
        authorizedProviders[_provider] = false;
        emit ProviderRevoked(_provider);
    }

    /**
     * @dev Authorizes a consumer to rent compute services
     * @param _consumer Address of the consumer
     */
    function authorizeConsumer(address _consumer) external onlyOwner {
        authorizedConsumers[_consumer] = true;
        emit ConsumerAuthorized(_consumer);
    }

    /**
     * @dev Revokes consumer authorization
     * @param _consumer Address of the consumer
     */
    function revokeConsumer(address _consumer) external onlyOwner {
        authorizedConsumers[_consumer] = false;
        emit ConsumerRevoked(_consumer);
    }

    /**
     * @dev Resolves a dispute
     * @param _agreementId ID of the disputed agreement
     * @param _resolutionAmount Amount to award to the winner
     * @param _resolveInFavorOfProvider True if resolving in favor of provider
     */
    function resolveDispute(
        uint256 _agreementId,
        uint256 _resolutionAmount,
        bool _resolveInFavorOfProvider
    ) external onlyOwner agreementExists(_agreementId) nonReentrant whenNotPaused {
        require(disputes[_agreementId].exists, "No dispute exists");
        require(!disputes[_agreementId].resolved, "Dispute already resolved");

        RentalAgreement storage agreement = rentalAgreements[_agreementId];

        // #1113: the award is capped at this agreement's own unspent
        // deposit — the token balance is pooled across agreements, so an
        // uncapped amount would pay out of strangers' escrow. Whatever the
        // winner does not take is refunded to the consumer (the depositor),
        // so no remainder is stranded in the pool.
        uint256 deposit = agreement.price + agreement.platformFee;
        uint256 paidOut = agreementPaidOut[_agreementId];
        uint256 unspent = paidOut < deposit ? deposit - paidOut : 0;
        require(_resolutionAmount <= unspent, "Resolution exceeds agreement funds");

        disputes[_agreementId].resolved = true;
        disputes[_agreementId].resolutionAmount = _resolutionAmount;
        agreementPaidOut[_agreementId] = deposit;

        // #3515: Disputed is not terminal — resolveDispute paid or refunded
        // the whole deposit but left status Disputed, and the coordinator's
        // funded-readback accepts status 3, so a dispute-refunded agreement
        // could pass as still escrowed. Provider win settles like a completed
        // rental; consumer win unwinds like a cancellation (the deposit was
        // already distributed above).
        agreement.status = _resolveInFavorOfProvider
            ? RentalStatus.Completed
            : RentalStatus.Cancelled;

        address winner = _resolveInFavorOfProvider ? agreement.provider : agreement.consumer;

        if (_resolutionAmount > 0) {
            require(
                paymentToken.transfer(winner, _resolutionAmount),
                "Resolution payment failed"
            );
        }

        uint256 remainder = unspent - _resolutionAmount;
        if (_resolveInFavorOfProvider) {
            // #3632: a provider win means the agreement was earned — the
            // platform fee is owed to feeRecipient, not refunded to the
            // losing consumer. Only the fee slice of the remainder is
            // routed; any excess (award below price) still refunds the
            // depositor. On a consumer win the fee stays waived.
            uint256 feePortion = remainder < agreement.platformFee ? remainder : agreement.platformFee;
            if (feePortion > 0) {
                require(
                    paymentToken.transfer(feeRecipient, feePortion),
                    "Platform fee transfer failed"
                );
                remainder -= feePortion;
            }
        }
        if (remainder > 0) {
            require(
                paymentToken.transfer(agreement.consumer, remainder),
                "Remainder refund failed"
            );
        }

        emit DisputeResolved(_agreementId, _resolutionAmount, _resolveInFavorOfProvider);
    }

    /**
     * @dev Cancels a rental agreement (only before it starts)
     * @param _agreementId ID of the agreement to cancel
     */
    function cancelRental(uint256 _agreementId)
        external
        agreementExists(_agreementId)
        validStatus(_agreementId, RentalStatus.Created)
        onlyParticipant(_agreementId)
        nonReentrant
    {
        RentalAgreement storage agreement = rentalAgreements[_agreementId];
        agreement.status = RentalStatus.Cancelled;
        emit RentalCancelled(_agreementId, msg.sender);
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

    /**
     * @dev Sets the energy pricing contract used for protected rentals
     * @param _energyPricing Address of the IEnergyPricing implementation
     */
    function setEnergyPricing(address _energyPricing) external onlyOwner {
        require(_energyPricing != address(0), "Energy pricing cannot be zero address");
        energyPricing = IEnergyPricing(_energyPricing);
        emit EnergyPricingUpdated(_energyPricing);
    }

    /**
     * @dev Ownership renunciation is disabled (#3070). ``renounceOwnership``
     * is a supported OZ end state, but here it would silently kill every
     * onlyOwner path — provider/consumer authorization, dispute arbitration,
     * pause — while agreements are live, stranding deposits. Transfer
     * ownership deliberately instead; it is visible on-chain.
     */
    function renounceOwnership() public view override onlyOwner {
        revert("AIPowerRental: renounceOwnership disabled; transfer ownership instead");
    }

    /**
     * @dev Sets the platform-fee recipient used by completeRental. Separate
     * from owner() so ownership can move to an operational contract (e.g. a
     * dispute panel) without trapping accrued fees, and so fee payout never
     * depends on the owner key remaining non-zero.
     * @param _feeRecipient New fee recipient (non-zero)
     */
    function setFeeRecipient(address _feeRecipient) external onlyOwner {
        require(_feeRecipient != address(0), "Fee recipient cannot be zero address");
        feeRecipient = _feeRecipient;
        emit FeeRecipientUpdated(_feeRecipient);
    }

    /**
     * @dev Updates platform fee percentage
     * @param _newFee New fee percentage in basis points
     */
    function updatePlatformFee(uint256 _newFee) external onlyOwner {
        require(_newFee <= 1000, "Fee too high"); // Max 10%
        platformFeePercentage = _newFee;
        emit PlatformFeeUpdated(_newFee);
    }

    /**
     * @dev Sets the SLA penalty withheld from the provider on an unproven or
     * failed SLA at completion, in basis points of the agreement price.
     * @param _bps Penalty in basis points (0-10000)
     */
    function updateSLAPenaltyBps(uint256 _bps) external onlyOwner {
        require(_bps <= 10000, "Penalty too high");
        slaPenaltyBps = _bps;
        emit SLAPenaltyUpdated(_bps);
    }

    /**
     * @dev Sets the post-endTime window for performance submission before a
     * missing submission settles at the penalty rate.
     * @param _window Window in seconds (1 hour - 30 days)
     */
    function updatePerformanceSubmissionWindow(uint256 _window) external onlyOwner {
        require(_window >= 1 hours && _window <= 30 days, "Window out of range");
        performanceSubmissionWindow = _window;
        emit PerformanceSubmissionWindowUpdated(_window);
    }

    /**
     * @dev When set to true, new legacy (unprotected) rentals are blocked.
     * Existing unprotected rentals are not affected.
     */
    function setRequireProtectedRentals(bool _required) external onlyOwner {
        requireProtectedRentals = _required;
        emit RequireProtectedRentalsUpdated(_required);
    }

    // View functions

    /**
     * @dev Gets rental agreement details (core fields).
     * @param _agreementId ID of the agreement
     *
     * §5.6: the full RentalAgreement struct has 13 fields including a nested
     * PerformanceMetrics struct (6 fields), totalling 17+ when ABI-encoded.
     * This exceeds the EVM stack depth in coverage mode (no via_ir). Split
     * the view into core fields and performance metrics to stay under the
     * limit.
     */
    function getRentalAgreement(uint256 _agreementId)
        external
        view
        agreementExists(_agreementId)
        returns (
            uint256 agreementId,
            address provider,
            address consumer,
            uint256 duration,
            uint256 price,
            uint256 startTime,
            uint256 endTime,
            uint256 platformFee,
            RentalStatus status,
            string memory gpuModel,
            uint256 computeUnits,
            bytes32 performanceProof
        )
    {
        RentalAgreement storage a = rentalAgreements[_agreementId];
        return (
            a.agreementId,
            a.provider,
            a.consumer,
            a.duration,
            a.price,
            a.startTime,
            a.endTime,
            a.platformFee,
            a.status,
            a.gpuModel,
            a.computeUnits,
            a.performanceProof
        );
    }

    /**
     * @dev Gets the performance metrics for a rental agreement.
     * @param _agreementId ID of the agreement
     */
    function getRentalPerformance(uint256 _agreementId)
        external
        view
        agreementExists(_agreementId)
        returns (
            uint256 responseTime,
            uint256 accuracy,
            uint256 availability,
            uint256 computePower,
            bool withinSLA,
            uint256 lastUpdateTime
        )
    {
        PerformanceMetrics memory p = rentalAgreements[_agreementId].performance;
        return (
            p.responseTime,
            p.accuracy,
            p.availability,
            p.computePower,
            p.withinSLA,
            p.lastUpdateTime
        );
    }

    /**
     * @dev Gets the frozen energy terms for a rental agreement.
     * @param _agreementId ID of the agreement
     */
    function getRentalEnergyTerms(uint256 _agreementId)
        external
        view
        agreementExists(_agreementId)
        returns (RentalEnergyTerms memory)
    {
        return rentalEnergyTerms[_agreementId];
    }

    /**
     * @dev The signed-quote digest bound to a protected agreement at creation
     * (#3070 CRIT-1). Exposed as a flat view so integrators can verify the
     * binding without decoding the full RentalEnergyTerms struct.
     * @param _agreementId ID of the agreement
     */
    function agreementQuoteDigest(uint256 _agreementId)
        external
        view
        agreementExists(_agreementId)
        returns (bytes32)
    {
        return rentalEnergyTerms[_agreementId].quoteDigest;
    }

    /**
     * @dev Gets dispute information
     * @param _agreementId ID of the agreement
     */
    function getDisputeInfo(uint256 _agreementId)
        external
        view
        agreementExists(_agreementId)
        returns (DisputeInfo memory)
    {
        return disputes[_agreementId];
    }

    /**
     * @dev Gets all agreements for a provider
     * @param _provider Address of the provider
     */
    function getProviderAgreements(address _provider)
        external
        view
        returns (uint256[] memory)
    {
        return providerAgreements[_provider];
    }

    /**
     * @dev Gets all agreements for a consumer
     * @param _consumer Address of the consumer
     */
    function getConsumerAgreements(address _consumer)
        external
        view
        returns (uint256[] memory)
    {
        return consumerAgreements[_consumer];
    }

    /**
     * @dev Calculates if performance meets SLA requirements
     */
    function _calculateSLA(
        uint256 _responseTime,
        uint256 _accuracy,
        uint256 _availability
    ) internal pure returns (bool) {
        return _responseTime <= 5000 && // <= 5 seconds
               _accuracy >= 95 && // >= 95% accuracy
               _availability >= 99; // >= 99% availability
    }
}
