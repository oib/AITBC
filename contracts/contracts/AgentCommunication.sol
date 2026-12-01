// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

// #3583: Ownable dropped — no owner-gated function ever existed and the
// contract custodies no tokens, so the inherited owner surface was dead
// weight (and misleading: it implied an admin that cannot act).
contract AgentCommunication {
    struct Message {
        address sender;
        address recipient;
        string encryptedContent;
        uint256 timestamp;
    }

    // An inbox anyone could fill without bound both spams the recipient and
    // makes getMessages unbounded; cap the depth and give the owner of the
    // inbox a clear plus a paged reader. The global cap alone is not enough
    // (#3571): a single spammer could still fill all 100 slots, so each
    // sender is additionally limited to MAX_MESSAGES_PER_SENDER messages
    // inside one inbox — filling the inbox now takes multiple distinct
    // senders, and clearInbox resets the per-sender counts for free
    // because they are derived from the (deleted) message array.
    uint256 public constant MAX_INBOX = 100;
    uint256 public constant MAX_MESSAGES_PER_SENDER = 10;

    mapping(address => Message[]) public inbox;

    event MessageSent(address indexed sender, address indexed recipient);
    event InboxCleared(address indexed owner, uint256 dropped);

    function sendMessage(address _recipient, string calldata _encryptedContent) external {
        require(inbox[_recipient].length < MAX_INBOX, "Inbox full");
        Message[] storage box = inbox[_recipient];
        uint256 fromSender;
        for (uint256 i = 0; i < box.length; i++) {
            if (box[i].sender == msg.sender) {
                fromSender++;
            }
        }
        require(fromSender < MAX_MESSAGES_PER_SENDER, "Sender quota exceeded");
        box.push(Message(msg.sender, _recipient, _encryptedContent, block.timestamp));
        emit MessageSent(msg.sender, _recipient);
    }

    function getMessages() external view returns (Message[] memory) {
        return getMessages(0, inbox[msg.sender].length);
    }

    function getMessages(uint256 offset, uint256 limit) public view returns (Message[] memory) {
        Message[] storage box = inbox[msg.sender];
        if (offset >= box.length) {
            return new Message[](0);
        }
        uint256 end = offset + limit;
        if (end > box.length || limit == 0) {
            end = box.length;
        }
        Message[] memory out = new Message[](end - offset);
        for (uint256 i = offset; i < end; i++) {
            out[i - offset] = box[i];
        }
        return out;
    }

    function clearInbox() external {
        uint256 dropped = inbox[msg.sender].length;
        delete inbox[msg.sender];
        emit InboxCleared(msg.sender, dropped);
    }
}
