/**
 * @jest-environment jsdom
 */

// #4115 AUDIT-WS-EXCHANGE-WEI-AMOUNT-COMPUTED-WITH-FLOAT-MULTIPLY-1: the
// bridge transaction's wei value must come from exact decimal arithmetic —
// `BigInt(Math.floor(ethAmount * 1e18))` sends 1.1 ETH as 128 wei over the
// quote because 1.1 * 1e18 is not exactly representable.

const { loadWebsiteScript } = require('./helpers/loadWebsiteScript');

loadWebsiteScript('exchange.js');

const FORM_DOM = `
  <input id="eth-amount" value="1.1">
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

const USER = '0x2222222222222222222222222222222222222222';
const BRIDGE_ADDR = '0x3333333333333333333333333333333333333333';

function depositPayload(ethAmount) {
  return {
    status: 'ready',
    instructions: {
      send_eth_to: BRIDGE_ADDR,
      network: 'sepolia',
      amount_eth: ethAmount,
      transaction_data_hex: '0xait',
      min_deposit: '0.001',
    },
    estimate: {
      eth_amount: ethAmount,
      estimated_ait_amount: '100',
      eth_usd_price: '3000',
      ait_usd_price: '0.25',
      ait_recipient: '0xait',
    },
  };
}

function makeEthereum() {
  const calls = { send: [] };
  return {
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
    on: () => {},
  };
}

describe('ethToWeiHex exact conversion (#4115)', () => {
  test.each([
    ['0', '0'],
    ['0.05', (5n * 10n ** 16n).toString(16)],
    ['1', (10n ** 18n).toString(16)],
    ['1.1', (11n * 10n ** 17n).toString(16)],
    ['0.000000000000000001', '1'],
    ['2.5000000000000000004', (25n * 10n ** 17n).toString(16)], // sub-wei digit truncates
    [0.05, (5n * 10n ** 16n).toString(16)], // numeric JSON amounts work too
  ])('%s -> %s', (input, expected) => {
    expect(ethToWeiHex(input)).toBe(expected);
  });

  test.each([['abc'], ['1e-3'], ['-1'], [''], ['  '], [null], [undefined], [{}]])(
    'rejects non-decimal %p', input => {
      expect(ethToWeiHex(input)).toBeNull();
    }
  );
});

describe('sendBridgeTransaction wei value (#4115)', () => {
  test('1.1 ETH is sent as exactly 1.1e18 wei, not the float-rounded value', async () => {
    document.body.innerHTML = FORM_DOM;
    const eth = makeEthereum();
    window.ethereum = eth;
    global.fetch = jest.fn().mockResolvedValue({
      ok: true,
      json: async () => depositPayload('1.1'),
    });
    await calculateDeposit();
    await connectWallet();

    await sendBridgeTransaction();

    expect(eth.calls.send).toHaveLength(1);
    // 1.1 * 1e18 in float is 1100000000000000128 — the bug sent that.
    expect(eth.calls.send[0].value).toBe('0x' + (11n * 10n ** 17n).toString(16));
  });
});
