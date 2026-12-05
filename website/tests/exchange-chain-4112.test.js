/**
 * @jest-environment jsdom
 */

// #4112 AUDIT-WS-EXCHANGE-BUY-NEVER-CHECKS-THE-WALLET-CHAIN-1: the bridge
// settles on ONE configured network (ETH_NETWORK, surfaced as `network` on
// the deposit response). Buy must verify the wallet's eth_chainId against
// it, ask the wallet to switch (wallet_switchEthereumChain), and refuse
// with a clear message when the chain cannot be corrected — never send
// ETH on a chain the bridge does not watch.

const { loadWebsiteScript } = require('./helpers/loadWebsiteScript');

loadWebsiteScript('exchange.js');

const FORM_DOM = `
  <input id="eth-amount" value="0.05">
  <input id="ait-address" value="0xait">
  <div id="deposit-estimate" hidden>
    <p id="estimated-ait"></p><p id="estimate-address"></p>
    <span id="est-eth"></span><span id="eth-usd"></span>
    <span id="ait-usd"></span><span id="est-rate"></span></div>
  <div id="deposit-error" hidden></div>
  <div id="deposit-instructions" hidden>
    <span id="deposit-address"></span><span id="instruction-eth-amount"></span>
    <span id="tx-data-hex"></span><span id="min-deposit"></span></div>
  <div id="deposit-tx-result" hidden><span id="eth-tx-hash"></span></div>
  <button id="buy-with-eth-btn" hidden></button>
  <span id="connected-account"></span><button id="copy-account-btn"></button>
  <button id="connect-wallet-btn"></button><button id="calculate-deposit-btn"></button>
  <div id="wallet-connect-row" hidden></div>`;

const SEP_SENDER = '0x1111111111111111111111111111111111111111';
const USER = '0x2222222222222222222222222222222222222222';
const BRIDGE_ADDR = '0x3333333333333333333333333333333333333333';

function depositPayload(network) {
  return {
    status: 'ready',
    message: 'Send ETH to the bridge address with your AIT address in transaction data',
    instructions: {
      send_eth_to: BRIDGE_ADDR,
      network: network,
      amount_eth: '0.05',
      transaction_data_hex: '0xait',
      min_deposit: '0.001',
    },
    estimate: {
      eth_amount: '0.05',
      estimated_ait_amount: '100',
      eth_usd_price: '3000',
      ait_usd_price: '0.25',
      ait_recipient: '0xait',
    },
  };
}

function makeEthereum(chainId, opts = {}) {
  const calls = { switch: [], send: [] };
  let currentChain = chainId;
  return {
    calls,
    setChain: c => { currentChain = c; },
    request: async ({ method, params }) => {
      switch (method) {
        case 'eth_requestAccounts':
        case 'eth_accounts':
          return [USER];
        case 'eth_chainId':
          return currentChain;
        case 'wallet_switchEthereumChain':
          calls.switch.push(params[0].chainId);
          if (opts.rejectSwitch) throw { code: 4001, message: 'User rejected' };
          currentChain = params[0].chainId;
          return null;
        case 'eth_sendTransaction':
          calls.send.push(params[0]);
          return '0xtxhash';
        default:
          throw new Error('unexpected method ' + method);
      }
    },
    on: () => {},
  };
}

async function estimateAndConnect(network) {
  document.body.innerHTML = FORM_DOM;
  global.fetch = jest.fn().mockResolvedValue({
    ok: true,
    json: async () => depositPayload(network),
  });
  await calculateDeposit();
  await connectWallet();
}

describe('exchange.js wallet chain guard (#4112)', () => {
  test('wrong chain: wallet is asked to switch, then the send proceeds', async () => {
    const eth = makeEthereum('0x1'); // mainnet wallet, sepolia bridge
    window.ethereum = eth;
    await estimateAndConnect('sepolia');

    await sendBridgeTransaction();

    expect(eth.calls.switch).toEqual(['0xaa36a7']);
    expect(eth.calls.send).toHaveLength(1);
    expect(eth.calls.send[0].to).toBe(BRIDGE_ADDR);
    expect(document.getElementById('deposit-error').hidden).toBe(true);
  });

  test('rejected switch: no transaction is sent and the error names the network', async () => {
    const eth = makeEthereum('0x1', { rejectSwitch: true });
    window.ethereum = eth;
    await estimateAndConnect('sepolia');

    await sendBridgeTransaction();

    expect(eth.calls.switch).toEqual(['0xaa36a7']);
    expect(eth.calls.send).toHaveLength(0);
    const errEl = document.getElementById('deposit-error');
    expect(errEl.hidden).toBe(false);
    expect(errEl.textContent).toContain('sepolia');
  });

  test('wallet already on the bridge chain: no switch call, send proceeds', async () => {
    const eth = makeEthereum('0xaa36a7');
    window.ethereum = eth;
    await estimateAndConnect('sepolia');

    await sendBridgeTransaction();

    expect(eth.calls.switch).toHaveLength(0);
    expect(eth.calls.send).toHaveLength(1);
  });

  test('unmapped bridge network: unverifiable, send is not blocked', async () => {
    const eth = makeEthereum('0x1');
    window.ethereum = eth;
    await estimateAndConnect('anvil-local');

    await sendBridgeTransaction();

    expect(eth.calls.switch).toHaveLength(0);
    expect(eth.calls.send).toHaveLength(1);
  });

  test('chainChanged after estimating surfaces a network-mismatch note', async () => {
    const handlers = {};
    const eth = makeEthereum('0xaa36a7');
    eth.on = (event, cb) => { handlers[event] = cb; };
    window.ethereum = eth;
    document.body.innerHTML = FORM_DOM;
    global.fetch = jest.fn().mockResolvedValue({
      ok: true,
      json: async () => depositPayload('sepolia'),
    });
    await calculateDeposit();
    await connectWallet();

    // Wallet switches to mainnet after the estimate — page must say so.
    eth.setChain('0x1');
    document.dispatchEvent(new Event('DOMContentLoaded'));
    handlers['chainChanged']();
    await new Promise(r => setTimeout(r, 0));

    const errEl = document.getElementById('deposit-error');
    expect(errEl.hidden).toBe(false);
    expect(errEl.textContent).toContain('sepolia');
  });
});
