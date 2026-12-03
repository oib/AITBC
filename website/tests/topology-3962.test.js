/**
 * @jest-environment jsdom
 */

// #3962 WEB-TOPOLOGY-DETAIL-OVERFLOW-1: a full 42-char hex address in the
// validator detail view overflowed its .topo-detail-grid track and painted
// over the neighboring STAKE label. The grid dd now carries min-width:0 +
// overflow-wrap:anywhere. jsdom does no layout, so the pin asserts the
// protection is present in the stylesheet — regression-by-edit is the
// realistic failure mode here.

const fs = require('fs');
const path = require('path');

const CSS = fs.readFileSync(path.join(__dirname, '..', 'topology.css'), 'utf8');

describe('topology.css detail-grid overflow protection (#3962)', () => {
  function ddBlock() {
    const start = CSS.indexOf('.topo-detail-grid dd {');
    expect(start).toBeGreaterThan(-1);
    return CSS.slice(start, CSS.indexOf('}', start));
  }

  test('detail-grid dd shrinks below content width and wraps anywhere', () => {
    const block = ddBlock();
    expect(block).toMatch(/min-width:\s*0/);
    expect(block).toMatch(/overflow-wrap:\s*anywhere/);
  });
});
