/**
 * @jest-environment jsdom
 */

// #3964 WEB-TOPOLOGY-DETAIL-LIST-1: .topo-detail-grid used
// repeat(auto-fit, minmax(180px,1fr)) — dt/dd flowed independently across an
// unpredictable column count, losing label/value pairing and wrapping values
// mid-sentence. The grid is now a strict two-column max-content|1fr list, one
// pair per row. jsdom does no layout; the pin asserts the track definition —
// regression-by-edit is the realistic failure mode (same convention as
// topology-3962).

const fs = require('fs');
const path = require('path');

const CSS = fs.readFileSync(path.join(__dirname, '..', 'topology.css'), 'utf8');

describe('topology.css detail-grid label|value layout (#3964)', () => {
  function gridBlock() {
    const start = CSS.indexOf('.topo-detail-grid {');
    expect(start).toBeGreaterThan(-1);
    return CSS.slice(start, CSS.indexOf('}', start));
  }

  test('detail-grid is a strict two-column label|value track', () => {
    const block = gridBlock();
    expect(block).toMatch(/grid-template-columns:\s*max-content 1fr/);
    expect(block).not.toMatch(/auto-fit|minmax/);
  });
});
