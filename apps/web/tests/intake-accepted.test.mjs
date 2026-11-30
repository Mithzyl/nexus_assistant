import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {runInNewContext} from "node:vm";
import test from "node:test";
import ts from "typescript";

test("a durable acceptance releases the composer before the terminal response", async () => {
  const source = readFileSync(new URL("../lib/mobile/matters-api.ts", import.meta.url), "utf8");
  const code = ts.transpileModule(source, {compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022}}).outputText;
  const exports = {};
  let writer;
  const stream = new ReadableStream({ start(controller) { writer = controller; } });
  runInNewContext(code, {exports, require:()=>({ApiError:class extends Error {},pa:v=>v}), TextDecoder,
    fetch:async()=>new Response(stream)});
  let accepted = 0;
  const request = exports.streamIntakeMatter("开会","same-request",null,[],()=>{},false,null,[],()=>accepted++);
  writer.enqueue(new TextEncoder().encode("event: accepted\ndata: {}\n\n"));
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(accepted,1);
  writer.enqueue(new TextEncoder().encode('event: result\ndata: {"outcome":"processing"}\n\n'));
  writer.close();
  assert.equal((await request).outcome, "processing");
});

test("a final reply keeps its receipts while history still contains the running turn", async () => {
  const {mergeIntakeHistory} = await import("../lib/mobile/matter-draft.mjs");
  const final = {localRunId:"one",question:"安排两场会议",answer:"都已保存",
    pendingContext:{business_receipts:[{record_id:"one"},{record_id:"two"}]}};
  assert.deepEqual(mergeIntakeHistory([{local_run_id:"one",outcome:"processing"}],[final]),[final]);
});
