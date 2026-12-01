import assert from "node:assert/strict";
import test from "node:test";
import { applyMatterSelection, toggleLoadedMatterGroup } from "../lib/mobile/matter-selection.mjs";
test("a partial batch preserves only failed selections and never repeats a completed change", async () => {
  const calls = [];
  const result = await applyMatterSelection([{matter_id:"a"},{matter_id:"b"}], async matter => {
    calls.push(matter.matter_id);
    if(matter.matter_id==="b") throw Error("事项已变化");
  });
  assert.deepEqual(calls, ["a","b"]);
  assert.deepEqual(result.failedIds, ["b"]);
  assert.equal(result.succeeded, 1);
});

test("only the same linked todo reminder is shown with the todo; due status and distinct reminders survive", async () => {
  const { groupMatterReminders } = await import("../lib/mobile/matter-draft.mjs");
  const todos = [{todo_id:"a", reminder_at:"2026-11-30T10:00:00Z"}];
  const duplicate = {todo_id:"a", trigger_at:"2026-11-30T18:00:00+08:00", status:"due"};
  const different = {todo_id:"a", trigger_at:"2026-11-30T11:00:00Z", status:"scheduled"};
  const separate = {todo_id:null, trigger_at:duplicate.trigger_at, status:"due"};
  const { separateReminders, dueTodoIds } = groupMatterReminders(todos,
    [duplicate, different, separate, { ...different, status:"cancelled" }]);
  assert.deepEqual(separateReminders, [different, separate]);
  assert.deepEqual([...dueTodoIds], ["a"]);
});

test("the stored progress kind keeps operation text in change history and identical manual notes in supplements", async () => {
  const { groupMatterProgress, todoTimingText } = await import("../lib/mobile/matter-draft.mjs");
  const rows = ["created", "progress", "revert", "supplement", "legacy_note"].map(kind => ({kind, text:"创建待办：查看旅店价格"}));
  const { operations, other } = groupMatterProgress(rows);
  assert.deepEqual(operations, rows.slice(0, 3));
  assert.deepEqual(other, rows.slice(4));
  assert.equal(todoTimingText({reminder_at:"2030-10-22T18:00:00+08:00", due_at:"2030-10-22T10:00:00Z"}, () => "18:00"), "18:00 提醒并截止");
  assert.equal(todoTimingText({reminder_at:"2030-10-22T18:00:00+08:00", due_at:"2030-10-23T10:00:00Z"}, v => v.includes("+") ? "今天" : "明天"), "今天 提醒 · 明天 截止");
});

test("select all applies to the loaded group, including new pages, preserving other groups", () => {
  const firstPage = [{matter_id:"a"}, {matter_id:"b"}];
  const nextPage = [...firstPage, {matter_id:"c"}];
  const selected = toggleLoadedMatterGroup(["elsewhere", "b"], firstPage);
  assert.deepEqual(selected, ["elsewhere", "b", "a"]);
  assert.deepEqual(toggleLoadedMatterGroup(selected, nextPage), [...selected, "c"]);
  assert.deepEqual(toggleLoadedMatterGroup(selected, firstPage), ["elsewhere"]);
  assert.deepEqual(toggleLoadedMatterGroup(["elsewhere"], []), ["elsewhere"]);
});
