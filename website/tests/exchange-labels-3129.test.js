/**
 * @jest-environment jsdom
 */

// #3129 HUB2-EXCHANGE-1: the compute reference value, the oracle price and
// the ETH/AIT exchange rate are distinct labeled values; purchase controls
// are disabled with the server's reason when the bridge is off.

const fs = require('fs');
const path = require('path');
const { loadWebsiteScript, WEBSITE_ROOT } = require('./helpers/loadWebsiteScript');

const PRICE_TICKER_DOM = '<p class="price-ticker" id="price-ticker">loading...</p>';

const HERO_DOM = `
  <p class="value-eth" id="hero-eth-equivalent"></p>
  <p class="value-eth" id="hero-eth-rate"></p>`;

const BRIDGE_DOM = `
  <div id="bridge-health" class="bridge-health">
    <span class="bridge-health-title"></span>
    <span class="bridge-health-detail"></span>
  </div>
  <p id="bridge-status-text"></p>
  <div id="bridge-offline-note" hidden></div>
  <button id="bridge-retry-btn" hidden></button>
  <input id="eth-amount"><input id="ait-address">
  <button id="calculate-deposit-btn"></button>
  <span id="deposit-address"></span>`;

const ESTIMATE_DOM = `
  <input id="eth-amount"><input id="ait-address">
  <div id="deposit-estimate" hidden><p id="estimated-ait"></p><p id="estimate-address"></p>
    <span id="est-eth"></span><span id="fee-eth"></span><span id="net-eth"></span>
    <span id="eth-usd"></span><span id="ait-usd"></span><span id="est-rate"></span></div>
  <div id="deposit-error" hidden></div>
  <div id="deposit-instructions" hidden>
    <span id="deposit-address"></span><span id="instruction-eth-amount"></span>
    <span id="tx-data-hex"></span><span id="min-deposit"></span></div>
  <div id="deposit-tx-result" hidden></div>
  <button id="buy-with-eth-btn" hidden></button>`;

function jsonResponse(body) {
  return { ok: true, json: async () => body };
}

// Load once — a second <script> eval would redeclare the file's top-level lets.
loadWebsiteScript('exchange.js');

describe('exchange.js price labeling (#3129)', () => {
  test('ticker labels reference-derived oracle prices as not a market quote', async () => {
    document.body.innerHTML = PRICE_TICKER_DOM;
    global.fetch = jest.fn().mockResolvedValue(jsonResponse({
      price_usd: '0.2700', price_eur: '0.25', price_eth: '0.00010', source: 'derived',
    }));
    await updatePriceTicker();
    const ticker = document.getElementById('price-ticker');
    expect(ticker.innerHTML).toContain('reference-derived');
    expect(ticker.innerHTML).toContain('not a market quote');
    expect(ticker.innerHTML).toContain('€0.25');
  });

  test('ticker names a real market feed when the source is not reference-derived', async () => {
    document.body.innerHTML = PRICE_TICKER_DOM;
    global.fetch = jest.fn().mockResolvedValue(jsonResponse({
      price_usd: '1.00', price_eur: '0.90', price_eth: '0.00030', source: 'coingecko',
    }));
    await updatePriceTicker();
    const ticker = document.getElementById('price-ticker');
    expect(ticker.innerHTML).toContain('coingecko');
    expect(ticker.innerHTML).not.toContain('reference-derived');
  });

  test('hero ETH equivalent and exchange rate carry reference-derived labels', () => {
    document.body.innerHTML = HERO_DOM;
    updateHeroPrice({ current: { eth_eur: 3000, eth_usd: 3300, ait_usd: 0.27, ait_eur: 0.25 } });
    const heroEth = document.getElementById('hero-eth-equivalent');
    const heroRate = document.getElementById('hero-eth-rate');
    expect(heroEth.textContent).toContain('reference-derived');
    expect(heroEth.textContent).toContain('ETH');
    expect(heroRate.textContent).toContain('exchange rate');
    expect(heroRate.textContent).toContain('12,000'); // 3000 / 0.25
  });
});

describe('exchange.js bridge-offline gating (#3129)', () => {
  test('off state disables purchase controls and shows the server reason', async () => {
    document.body.innerHTML = BRIDGE_DOM;
    global.fetch = jest.fn().mockResolvedValue(jsonResponse({
      status: 'ready', enabled: false,
      message: 'Bridge deposits are disabled (BRIDGE_ENABLED=false).',
    }));
    await fetchBridgeStatus();
    const note = document.getElementById('bridge-offline-note');
    expect(note.hidden).toBe(false);
    expect(note.textContent).toContain('disabled');
    expect(note.textContent).toContain('BRIDGE_ENABLED=false');
    expect(document.getElementById('eth-amount').disabled).toBe(true);
    expect(document.getElementById('ait-address').disabled).toBe(true);
    expect(document.getElementById('calculate-deposit-btn').disabled).toBe(true);
    expect(document.getElementById('bridge-retry-btn').hidden).toBe(false);
    expect(document.querySelector('.bridge-health-title').textContent).toContain('off');
  });

  test('unproven reply also disables controls', async () => {
    document.body.innerHTML = BRIDGE_DOM;
    global.fetch = jest.fn().mockResolvedValue(jsonResponse({ status: 'ready' }));
    await fetchBridgeStatus();
    expect(document.getElementById('eth-amount').disabled).toBe(true);
    expect(document.getElementById('bridge-offline-note').hidden).toBe(false);
  });
});

describe('exchange.js deposit estimate exchange rate (#3129)', () => {
  test('estimate fills the labeled exchange-rate value', async () => {
    document.body.innerHTML = ESTIMATE_DOM;
    document.getElementById('eth-amount').value = '0.01';
    document.getElementById('ait-address').value = '0x' + 'a'.repeat(40);
    global.fetch = jest.fn().mockResolvedValue(jsonResponse({
      status: 'ready',
      estimate: {
        eth_amount: '0.01', fee_eth: '0.00005', net_eth: '0.00995',
        eth_usd_price: '3000', ait_usd_price: '0.27',
        estimated_ait_amount: '110', ait_recipient: '0xabc',
      },
      instructions: {
        send_eth_to: '0xdep', amount_eth: '0.01',
        transaction_data_hex: '0x', min_deposit: '0.001',
      },
    }));
    await calculateDeposit();
    expect(document.getElementById('est-rate').textContent)
      .toBe((3000 / 0.27).toLocaleString('en-US', { maximumFractionDigits: 2 }));
  });
});

describe('exchange.html static labels (#3129)', () => {
  const html = fs.readFileSync(path.join(WEBSITE_ROOT, 'exchange.html'), 'utf8');

  test('reference value, market price and exchange rate are distinct labels', () => {
    expect(html).toContain('Compute reference value');
    expect(html).toContain('not a market price');
    expect(html).toContain('Exchange rate:');
    expect(html).toContain('est-rate');
    expect(html).toContain('reference-derived');
  });

  test('testnet and inactive test data stay labeled', () => {
    expect(html).toContain('Sepolia testnet');
    expect(html).toContain('testnet order quotes, not market prices');
    expect(html).toContain('Inactive test data');
  });
});
