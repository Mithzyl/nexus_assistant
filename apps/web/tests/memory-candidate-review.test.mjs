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

/** Old servers expose only personal memory. The extra control must send its own version and no past-message grant. */
test('new conversation analysis uses an independent, optional owner setting', async () => {
  const source = await readFile(new URL('../components/mobile/memory-management.tsx', import.meta.url), 'utf8');
  assert.ok(source.includes("后台分析新对话"));
  assert.ok(source.includes("settings?.conversation_analysis"));
  assert.ok(source.includes('action: "conversation_analysis"'));
  assert.ok(source.includes("expected_version: analysis.version"));
  assert.ok(source.includes('aria-checked={analysis.enabled}'));
  assert.ok(source.includes('aria-checked={settings.enabled}'));
  assert.ok(source.includes("analysis.available"));
  assert.doesNotMatch(source, /允许后台分析历史对话|include_history/);
});

/** Keep service availability separate from consent and avoid reporting saved memories as in use. */
test("memory pages distinguish service availability, saved preferences and pending decisions", async () => {
  const read = (path) => readFile(new URL("../" + path, import.meta.url), "utf8");
  const management = await read("components/mobile/memory-management.tsx");
  const search = await read("app/(mobile)/me/memory-search/page.tsx");
  const profile = await read("app/(mobile)/me/page.tsx");
  assert.match(management, /!analysis\.available \? <Pill[^>]*>服务尚未启用/);
  assert.match(management, /statusMeta\(entry\.status, settings\?\.enabled/);
  assert.ok(profile.includes("后台分析新对话"));
  assert.ok(search.includes("待确认"));
  assert.ok(search.includes("已保存"));
  assert.doesNotMatch(search, /JSON\.stringify\(hit\.|正在用/);
});
