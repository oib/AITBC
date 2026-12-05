/**
 * @jest-environment jsdom
 */

// #4113 AUDIT-WS-EXCHANGE-DISCONNECT-LEAVES-STALE-ACCOUNT-AND-BUY-1: when the
// wallet emits accountsChanged with an empty list the page must drop the
// stale account everywhere (label, aria-label, copy value), hide Buy, and
// re-offer the connect row — and Buy clicked with no account must say so
// instead of silently returning.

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
  <span id="connected-account"></span><button id="copy-account-btn" data-copy=""></button>
  <button id="connect-wallet-btn"></button><button id="calculate-deposit-btn"></button>
  <div id="wallet-connect-row" hidden></div>`;

const USER = '0x2222222222222222222222222222222222222222';
const BRIDGE_ADDR = '0x3333333333333333333333333333333333333333';

function depositPayload() {
  return {
    status: 'ready',
    message: 'Send ETH to the bridge address',
    instructions: {
      send_eth_to: BRIDGE_ADDR,
      network: 'sepolia',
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

function makeEthereum() {
  const handlers = {};
  const calls = { send: [] };
  return {
    handlers,
    calls,
    request: async ({ method, params }) => {
      switch (method) {
        case 'eth_requestAccounts':
        case 'eth_accounts':
          return [USER];
        case 'eth_chainId':
          return '0xaa36a7';
        case 'wallet_switchEthereumChain':
          return null;
        case 'eth_sendTransaction':
          calls.send.push(params[0]);
          return '0xtxhash';
        default:
          throw new Error('unexpected method ' + method);
      }
    },
    on: (event, cb) => { handlers[event] = cb; },
  };
}

async function connectWithEstimate() {
  document.body.innerHTML = FORM_DOM;
  global.fetch = jest.fn().mockResolvedValue({
    ok: true,
    json: async () => depositPayload(),
  });
  await calculateDeposit();
  await connectWallet();
  // The Buy button is offered once an estimate exists and a wallet is linked.
  expect(document.getElementById('buy-with-eth-btn').hidden).toBe(false);
  expect(document.getElementById('connected-account').textContent).not.toBe('');
}

describe('exchange.js wallet disconnect (#4113)', () => {
  test('accountsChanged([]) clears the account, hides Buy, re-shows connect', async () => {
    const eth = makeEthereum();
    window.ethereum = eth;
    await connectWithEstimate();

    document.dispatchEvent(new Event('DOMContentLoaded'));
    await new Promise(r => setTimeout(r, 0));
    eth.handlers['accountsChanged']([]);

    const span = document.getElementById('connected-account');
    expect(span.textContent).toBe('');
    expect(span.getAttribute('aria-label')).toBeNull();
    expect(document.getElementById('copy-account-btn').dataset.copy).toBe('');
    expect(document.getElementById('buy-with-eth-btn').hidden).toBe(true);
    expect(document.getElementById('wallet-connect-row').hidden).toBe(false);
  });

  test('Buy clicked with no connected account explains itself, sends nothing', async () => {
    const eth = makeEthereum();
    window.ethereum = eth;
    await connectWithEstimate();

    document.dispatchEvent(new Event('DOMContentLoaded'));
    await new Promise(r => setTimeout(r, 0));
    eth.handlers['accountsChanged']([]);

    await sendBridgeTransaction();

    expect(eth.calls.send).toHaveLength(0);
    const errEl = document.getElementById('deposit-error');
    expect(errEl.hidden).toBe(false);
    expect(errEl.textContent).toMatch(/connect your wallet/i);
  });

  test('reconnect after disconnect restores account, copy value and Buy', async () => {
    const eth = makeEthereum();
    window.ethereum = eth;
    await connectWithEstimate();

    document.dispatchEvent(new Event('DOMContentLoaded'));
    await new Promise(r => setTimeout(r, 0));
    eth.handlers['accountsChanged']([]);
    eth.handlers['accountsChanged']([USER]);

    const span = document.getElementById('connected-account');
    expect(span.textContent).toContain(USER.slice(0, 6));
    expect(span.getAttribute('aria-label')).toBe(USER);
    expect(document.getElementById('copy-account-btn').dataset.copy).toBe(USER);
    expect(document.getElementById('buy-with-eth-btn').hidden).toBe(false);
  });
});
