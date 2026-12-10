import assert from 'node:assert/strict';
import { test } from 'node:test';
import { readFile } from 'node:fs/promises';

/** The management page and the exact-version chat receipt must offer the same owner decisions. */
test('both candidate views expose the shared review controls', async () => {
  const load = (name) => readFile(new URL('../components/mobile/' + name + '.tsx', import.meta.url), 'utf8');
  const [management, receipts] = await Promise.all([load('memory-management'), load('memory-write-receipts')]);
  assert.ok(management.includes('<MemoryCandidateReview'));
  assert.ok(receipts.includes('<MemoryCandidateReview'));
  const controls = await load('memory-candidate-review');
  for (const label of ['记住', '拒绝']) assert.ok(controls.includes(label));
});
