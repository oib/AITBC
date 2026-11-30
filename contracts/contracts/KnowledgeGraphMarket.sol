// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/security/ReentrancyGuard.sol";

/// Purchases are escrowed in this contract until the creator delivers the
/// decryption key (or the delivery window lapses and the buyer refunds).
/// The creator can no longer be paid for a key that never arrives, and the
/// buyer's price is bounded by maxPrice at purchase time.
contract KnowledgeGraphMarket is Ownable, ReentrancyGuard {
    using SafeERC20 for IERC20;

    IERC20 public paymentToken;
    uint256 public graphCounter;
    uint256 public platformFeePercentage = 250; // 2.5%
    uint256 public constant DELIVERY_WINDOW = 7 days;
    // Platform fees accumulate here and are only moved by withdrawPlatformFees,
    // so the owner can never sweep escrowed buyer funds.
    uint256 public accruedPlatformFees;

    struct KnowledgeGraph {
        uint256 id;
        address creator;
        string cid;
        string metadataURI;
        uint256 price;
        uint256 totalSales;
        bool isActive;
    }

    struct Purchase {
        uint256 graphId;
        address buyer;
        uint256 timestamp;
        uint256 paid;
        string encryptedKey;
        bool delivered;
        bool refunded;
    }

    mapping(uint256 => KnowledgeGraph) public graphs;
    mapping(uint256 => mapping(address => bool)) public hasPurchased;

    // internal: the delivered key must stay buyer-readable only — the public
    // auto-getter would hand every purchase's encryptedKey to anyone (#3649).
    // Use getPurchase() for the non-secret fields and getMyPurchaseKey() for
    // the buyer's own key.
    mapping(uint256 => mapping(address => Purchase)) internal purchases;

    event GraphListed(uint256 indexed id, address indexed creator, string cid, string metadataURI, uint256 price);
    event GraphUpdated(uint256 indexed id, uint256 newPrice, bool isActive);
    event GraphPurchased(uint256 indexed id, address indexed buyer, uint256 price);
    // The delivered key is deliberately absent: event logs are public, so
    // emitting it would hand the key to every observer (#3649). Buyers read
    // it via getMyPurchaseKey().
    event KeyDelivered(uint256 indexed id, address indexed buyer);
    event PurchaseRefunded(uint256 indexed id, address indexed buyer, uint256 amount);
    event PlatformFeesWithdrawn(address indexed to, uint256 amount);
    event PlatformFeeUpdated(uint256 newFeePercentage);

    constructor(address _paymentToken) {
        require(_paymentToken != address(0), "Invalid token address");
        paymentToken = IERC20(_paymentToken);
    }

    function listGraph(string calldata _cid, string calldata _metadataURI, uint256 _price) external returns (uint256) {
        uint256 id = graphCounter++;
        graphs[id] = KnowledgeGraph(id, msg.sender, _cid, _metadataURI, _price, 0, true);
        emit GraphListed(id, msg.sender, _cid, _metadataURI, _price);
        return id;
    }

    function updateGraph(uint256 _id, uint256 _newPrice, bool _isActive) external {
        KnowledgeGraph storage graph = graphs[_id];
        require(graph.creator == msg.sender, "Not creator");

        graph.price = _newPrice;
        graph.isActive = _isActive;

        emit GraphUpdated(_id, _newPrice, _isActive);
    }

    function purchaseGraph(uint256 _id, uint256 _maxPrice) external nonReentrant {
        KnowledgeGraph storage graph = graphs[_id];
        require(graph.isActive, "Graph inactive");
        require(!hasPurchased[_id][msg.sender], "Already purchased");
        require(graph.creator != msg.sender, "Cannot buy own graph");
        // A price raised between quote and purchase can never cost the buyer
        // more than _maxPrice.
        require(graph.price <= _maxPrice, "Price above maxPrice");

        // Escrow the full price in this contract; the creator is paid only on
        // key delivery, the platform fee on withdrawal.
        paymentToken.safeTransferFrom(msg.sender, address(this), graph.price);

        graph.totalSales++;
        hasPurchased[_id][msg.sender] = true;

        Purchase storage p = purchases[_id][msg.sender];
        // A refunded purchase leaves the slot populated (refunded=true,
        // delivered=false, delivered key intact); re-purchasing must reset it
        // or the new escrow would be undeliverable (#1154).
        p.graphId = _id;
        p.buyer = msg.sender;
        p.timestamp = block.timestamp;
        p.paid = graph.price;
        p.delivered = false;
        p.refunded = false;
        p.encryptedKey = "";

        emit GraphPurchased(_id, msg.sender, graph.price);
    }

    function deliverDecryptionKey(uint256 _id, address _buyer, string calldata _encryptedKey) external nonReentrant {
        KnowledgeGraph storage graph = graphs[_id];
        require(graph.creator == msg.sender, "Not creator");
        require(hasPurchased[_id][_buyer], "Buyer has not purchased");

        Purchase storage p = purchases[_id][_buyer];
        require(!p.delivered, "Key already delivered");
        require(!p.refunded, "Purchase refunded");
        // An empty "key" must never release escrow: it paid the creator and
        // closed the buyer's refund path (#3641).
        require(bytes(_encryptedKey).length > 0, "Empty key");

        p.encryptedKey = _encryptedKey;
        p.delivered = true;

        // Release the escrowed payment: fee accrues to the contract, the rest
        // goes to the creator.
        uint256 fee = (p.paid * platformFeePercentage) / 10000;
        accruedPlatformFees += fee;
        paymentToken.safeTransfer(graph.creator, p.paid - fee);

        emit KeyDelivered(_id, _buyer);
    }

    /// Buyer refund once the delivery window lapses without a key. The full
    /// escrowed amount returns to the buyer; no fee is taken on refunds.
    function refundPurchase(uint256 _id) external nonReentrant {
        require(hasPurchased[_id][msg.sender], "Not purchased");
        Purchase storage p = purchases[_id][msg.sender];
        require(!p.delivered, "Key delivered");
        require(!p.refunded, "Already refunded");
        require(block.timestamp >= p.timestamp + DELIVERY_WINDOW, "Delivery window still open");

        p.refunded = true;
        hasPurchased[_id][msg.sender] = false;
        // A refunded purchase was never a sale — undo the purchase-time
        // increment so buy→refund→buy nets one, not two (#3642).
        graphs[p.graphId].totalSales--;
        uint256 amount = p.paid;
        p.paid = 0;
        paymentToken.safeTransfer(msg.sender, amount);

        emit PurchaseRefunded(_id, msg.sender, amount);
    }

    /// Owner withdraws only the accrued platform fees — escrowed buyer funds
    /// can never be swept.
    function withdrawPlatformFees(address _to) external onlyOwner {
        require(_to != address(0), "Invalid fee recipient");
        uint256 amount = accruedPlatformFees;
        require(amount > 0, "No fees accrued");
        accruedPlatformFees = 0;
        paymentToken.safeTransfer(_to, amount);
        emit PlatformFeesWithdrawn(_to, amount);
    }

    /// @dev Update the platform fee (basis points, max 10%).
    function updatePlatformFee(uint256 _newFee) external onlyOwner {
        require(_newFee <= 1000, "Fee too high"); // Max 10%
        platformFeePercentage = _newFee;
        emit PlatformFeeUpdated(_newFee);
    }

    /// @dev Non-secret purchase fields for any buyer — the encryptedKey is
    /// deliberately omitted so it stays buyer-readable only.
    function getPurchase(uint256 _id, address _buyer)
        external
        view
        returns (uint256 graphId, address buyer, uint256 timestamp, uint256 paid, bool delivered, bool refunded)
    {
        Purchase memory p = purchases[_id][_buyer];
        return (p.graphId, p.buyer, p.timestamp, p.paid, p.delivered, p.refunded);
    }

    function getMyPurchaseKey(uint256 _id) external view returns (string memory) {
        require(hasPurchased[_id][msg.sender], "Not purchased");
        return purchases[_id][msg.sender].encryptedKey;
    }
}
