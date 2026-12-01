// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import "forge-std/Test.sol";
import "../contracts/AgentWallet.sol";
import "../contracts/CrossChainAtomicSwap.sol";
import "../contracts/AgentCommunication.sol";
import "../contracts/AgentIdentity.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract RescueMockToken is ERC20 {
    constructor() ERC20("Rescue Mock", "RMCK") {
        _mint(msg.sender, 1_000_000 * 10 ** 18);
    }
}

/// #3583 pins: AgentWallet / CrossChainAtomicSwap / AgentCommunication
/// inherited Ownable with no owner-gated function, so tokens sent
/// directly were unrecoverable; AgentIdentity's owner gate was dead and
/// registerAgent emitted no event.
contract BridgeRescue3583BehaviorTest is Test {
    RescueMockToken payToken;
    RescueMockToken otherToken;

    AgentWallet agentWallet;
    CrossChainAtomicSwap atomicSwap;
    AgentCommunication comm;
    AgentIdentity identity;

    address owner = address(this);
    address agent = address(0xA);
    address funder = address(0xF);
    address participant = address(0xB);

    event AgentNameSet(address indexed wallet, bytes32 name);
    event UntrackedTokensRescued(address indexed token, address indexed to, uint256 amount);

    function setUp() public {
        payToken = new RescueMockToken();
        otherToken = new RescueMockToken();
        agentWallet = new AgentWallet(address(payToken));
        atomicSwap = new CrossChainAtomicSwap();
        comm = new AgentCommunication();
        identity = new AgentIdentity();

        payToken.transfer(funder, 10_000e18);
        payToken.transfer(participant, 10_000e18);
        otherToken.transfer(owner, 1_000e18);
    }

    // ---------- AgentIdentity ----------

    /// registerAgent must emit AgentNameSet — unfixed emits nothing.
    function test_RegisterAgentEmitsAgentNameSet() public {
        bytes32 name = keccak256("agent-1");
        vm.expectEmit(true, false, false, true);
        emit AgentNameSet(agent, name);
        vm.prank(agent);
        identity.registerAgent(name);
        assertEq(identity.agentName(agent), name);
    }

    /// The dead onlyOwner modifier is gone from AgentIdentity.
    function test_AgentIdentityHasNoDeadOwnerGate() public {
        string memory src = vm.readFile("contracts/AgentIdentity.sol");
        assertFalse(_contains(src, "onlyOwner"));
    }

    /// AgentCommunication dropped the dead Ownable entirely.
    function test_AgentCommunicationHasNoOwnable() public {
        string memory src = vm.readFile("contracts/AgentCommunication.sol");
        assertFalse(_contains(src, "is Ownable"));
        assertFalse(_contains(src, "Ownable.sol"));
        assertFalse(_contains(src, "onlyOwner"));
    }

    function _contains(string memory haystack, string memory needle) internal pure returns (bool) {
        bytes memory h = bytes(haystack);
        bytes memory n = bytes(needle);
        if (n.length == 0 || h.length < n.length) return false;
        for (uint256 i = 0; i + n.length <= h.length; i++) {
            bool same = true;
            for (uint256 j = 0; j < n.length; j++) {
                if (h[i + j] != n[j]) {
                    same = false;
                    break;
                }
            }
            if (same) return true;
        }
        return false;
    }
}
