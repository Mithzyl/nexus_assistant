/** Render saved isolated acceptance responses with the real component; no network or model calls. */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { runInNewContext } from "node:vm";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

const fixture = JSON.parse(readFileSync(new URL("./fixtures/intake-card-responses.json", import.meta.url), "utf8"));

/** Load the actual TSX and formatter using installed TypeScript; CSS does not affect markup assertions. */
function loadTypeScriptModule(url) {
  const filename = fileURLToPath(url);
  const { outputText } = ts.transpileModule(readFileSync(url, "utf8"), {
    fileName: filename,
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022 },
  });
  const require = createRequire(url);
  const module = { exports: {} };
  const factory = runInNewContext(`(function(require, module, exports) { ${outputText}\n})`, {}, { filename });
  factory((name) => {
    if (url.pathname.endsWith("/input-attachments.tsx")) {
      if (name === "@/lib/mobile/api") return { pa: path => "/api/pa" + path };
      if (name === "@/lib/mobile/input-attachments" || name === "@/lib/mobile/storage") return {};
    }
    if (name === "./amap-map") return { AmapMapCanvas: () => null };
    if (name === "./route-timeline" || name === "./response-fields") return loadTypeScriptModule(new URL(name + ".tsx", url));
    if (name.endsWith(".module.css")) return { default: {} };
    if (name === "@/lib/mobile/format") return loadTypeScriptModule(new URL("../lib/mobile/format.ts", import.meta.url));
    return require(name);
  }, module, module.exports);
  return module.exports;
}

const { ApiOperationCard } = loadTypeScriptModule(new URL("../components/mobile/api-operation-card.tsx", import.meta.url));

/** Confirm an explicit empty list suppresses cards after JSON persistence without losing its receipt. */
test("saved text-only response renders no card and retains the execution receipt", () => {
  const context = JSON.parse(JSON.stringify(fixture.text_only.pending_context));
  const before = structuredClone(context);
  assert.equal(context.execution_result.data.status, "done");
  assert.equal(renderToStaticMarkup(createElement(ApiOperationCard, { context })), "");
  assert.deepEqual(context, before);
  assert.deepEqual(context.execution_result, fixture.text_only.pending_context.execution_result);
});

/** Preserve the saved declared card, including its Chinese todo state and both timing fields. */
test("saved nonempty cards render their declared fields without a legacy result card", () => {
  const html = renderToStaticMarkup(createElement(ApiOperationCard, { context: fixture.with_cards.pending_context }));
  assert.match(html, /aria-label="助手卡片"/);
  assert.match(html, /会前整理报销资料/);
  assert.match(html, /截止时间/);
  assert.match(html, /提醒时间/);
  assert.match(html, /未完成/);
  assert.doesNotMatch(html, /aria-label="操作结果"/);
});

/** Model an older saved response by omitting only cards; the real execution receipt must remain readable. */
test("legacy response without cards still renders its execution receipt", () => {
  const { cards, ...context } = fixture.text_only.pending_context;
  const before = structuredClone(context);
  const html = renderToStaticMarkup(createElement(ApiOperationCard, { context }));
  assert.match(html, /aria-label="操作结果"/);
  assert.match(html, /本次结果/);
  assert.match(html, /会前整理报销资料/);
  assert.deepEqual(context, before);
});

/** Check available failure actions for committed, uncommitted and partially unknown business effects. */
test("failed final answers only offer editing after confirmed non-write", () => {
  const { IntakeFailureActions } = loadTypeScriptModule(new URL("../components/mobile/intake-failure-actions.tsx", import.meta.url));
  for (const state of ["applied", "uncertain", "not_applied"]) {
    const context = {write_state: state, applied_receipts: state === "not_applied" ? [] : [{summary: "创建评审日程"}]};
    const html = renderToStaticMarkup(createElement(IntakeFailureActions, {context, onEdit() {}, onCheck() {}}));
    assert.equal(html.includes("改改再发"), state === "not_applied");
    assert.equal(html.includes("/today"), state !== "not_applied");
    assert.equal(html.includes("创建评审日程"), state !== "not_applied");
    assert.equal(html.includes("查一下结果"), state === "uncertain");
  }
});

test("known window failure shows how to edit without hiding existing writes", () => {
  const { IntakeFailureActions } = loadTypeScriptModule(new URL("../components/mobile/intake-failure-actions.tsx", import.meta.url));
  const error = {error_code: "model_context_window_exceeded", public_message: "资料太长了，请缩短内容或分开提问。"};
  const html = renderToStaticMarkup(createElement(IntakeFailureActions, {
    context: {write_state: "applied", applied_receipts: [{summary: "已创建会议"}]}, error
  }));
  assert.match(html, /分开提问/);
  assert.match(html, /已创建会议/);
});

/** Render route text and its default icon when a saved measurement lacks geometry. */
test("route without shape or picture is readable with no map action", () => {
  const card = {
    card_type: "timeline_route", kind: "info", status: "info", title: "当天怎么走",
    blocks: [{ type: "timeline", items: [{ title: "步行 8 分钟到中山路站" }] }],
  };
  const html = renderToStaticMarkup(createElement(ApiOperationCard, { context: { cards: [card] } }));
  assert.match(html, /步行 8 分钟到中山路站/);
  assert.match(html, /<svg/);
  assert.doesNotMatch(html, /查看路线地图/);
});

/** Render populated progress groups and one nested route, even without media. */
test("progress renders current sections and its single text time line", () => {
  const card = {
    card_type: "long_task_progress", kind: "info", status: "info", title: "搬家进展", blocks: [],
    payload: {
      latest_changes: ["车队可在周五到场"], next_decisions: ["选择上午或下午"],
      embedded_card: { card_type: "timeline_route", title: "搬家步骤",
        blocks: [{ type: "timeline", items: [{ title: "整理书箱" }] }] },
    },
  };
  const html = renderToStaticMarkup(createElement(ApiOperationCard, { context: { cards: [card] } }));
  assert.match(html, /新变化.*车队可在周五到场/);
  assert.match(html, /等你拍板.*选择上午或下午/);
  assert.match(html, /搬家步骤.*整理书箱/);
  assert.doesNotMatch(html, /正在关注/);
});

/** Render a location-only initial group and leave other group details hidden until selected. */
test("map lists groups and falls back to text when the selected group has no points", () => {
  const group = (group_id, label, title, distance_meters) => ({
    group_id, label, distance_meters, shape: { segments: [] }, markers: [],
    blocks: [{ type: "timeline", items: [{ title }] }],
  });
  const card = { kind: "info", status: "info", title: "周末路线", card_type: "multi_route_map", blocks: [],
    payload: { groups: [group("0","周六","中山路站", null), group("1","周日","柳江公园", 900)] } };
  const html = renderToStaticMarkup(createElement(ApiOperationCard, { context: { cards: [card] } }));
  assert.match(html, /aria-pressed="true"/);
  assert.match(html, /0.9 公里/);
  assert.match(html, /中山路站/);
  assert.doesNotMatch(html, /柳江公园/);
  assert.doesNotMatch(html, /地图仅标出已知地点/);
});

/** Keep legacy dated trips readable without migrating any saved fields. */
test("dated travel history shows date, separate categories, overnight chips and bare transitions", () => {
  const legacy = { kind: "plan", status: "suggestion", title: "周末出行", blocks: [{
    type: "timeline", items: [
      { title: "柳州到佛山", time: "12/26 周六", category: "出发", description: "抵达后逛岭南天地。宿禅城。" },
      { title: "12/28 周一 · 佛山到中山", category: "转场+游玩", connector: "约一小时车程",
        description: "参观孙中山故里；附近有宿舍。", fields: [
          { label: "住宿地点", value: "中山" }, { label: "已订票", value: true },
        ] },
    ],
  }] };
  const html = renderToStaticMarkup(createElement(ApiOperationCard, { context: { cards: [legacy] } }));
  assert.equal((html.match(/data-route-node/g) ?? []).length, 2);
  assert.match(html, /data-weekend="true">12\/26 周六/);
  assert.match(html, /data-weekend="false">12\/28 周一/);
  assert.match(html, /data-route-transition="true"[\s\S]+?约一小时车程/);
  assert.match(html, />转场<.*>游玩</);
  assert.match(html, /住 禅城.*住 中山/);
  assert.match(html, /附近有宿舍/);
  assert.match(html, /已订票<\/dt><dd>是/);
  assert.doesNotMatch(html, /宿禅城|<dt>住宿地点|12\/28 周一 ·/);
});

/** Legacy business timelines and untrusted image URLs must not pick up the itinerary treatment. */
test("only recognized itineraries opt into new layout and trusted thumbnails", () => {
  const card = { kind: "plan", status: "suggestion", title: "考勤历史", blocks: [{
    type: "timeline", items: [{ title: "工作", time: "1/7" }, { title: "会议", time: "1/8" }],
  }] };
  assert.doesNotMatch(renderToStaticMarkup(createElement(ApiOperationCard, { context: { cards: [card] } })), /data-route-node/);
  const explicit = { ...card, card_type: "timeline_route", blocks: [{ type: "timeline", items: [
    { title: "游玩", image: { src: "https://unverified.invalid/photo.jpg", alt: "外部图片" } },
    { title: "保存的图片", time: "12/28 周一 08:30", image: { src: "/image-attachments/example-id/original", alt: "行程资料" } },
  ] }] };
  const html = renderToStaticMarkup(createElement(ApiOperationCard, { context: { cards: [explicit] } }));
  assert.doesNotMatch(html, /unverified.invalid/);
  assert.match(html, /\/api\/pa\/image-attachments\/example-id\/thumbnail/);
  assert.match(html, />08:30</);
});

/** The saved travel receipt has timestamps and place descriptions but no route-card type or categories. */
test("saved travel receipt renders readable dates and exposes the recorded return year", () => {
  const context = { cards: [{
    kind: "result", status: "completed", title: "行程已写进日程（12.26–1.1）",
    blocks: [{ type: "timeline", items: [
      { title: "柳州 → 佛山西 D3753（08:56–11:55）", time: "2026-12-26T00:56:00Z", description: "柳州站" },
      { title: "佛山禅城｜石湾陶艺与祖庙", time: "2026-12-27T01:00:00Z", description: "佛山市禅城区" },
      { title: "海陵岛 → 阳江站 → 柳州（返程）", time: "2026-01-01T01:00:00Z", description: "阳江站" },
    ] }],
  }] };
  const before = structuredClone(context);
  const originalTimezone = process.env.TZ;
  process.env.TZ = "Asia/Shanghai";
  try {
    const html = renderToStaticMarkup(createElement(ApiOperationCard, { context }));
    assert.match(html, /aria-label="分段行程"/);
    assert.match(html, /2026\/12\/26 周六/);
    assert.match(html, /08:56/);
    assert.match(html, /2026\/1\/1 周四/);
    assert.match(html, /有日期早于前一站/);
    assert.match(html, /阳江站/);
    assert.doesNotMatch(html, /T01:00:00Z/);
    assert.deepEqual(context, before);
  } finally {
    if (originalTimezone === undefined) delete process.env.TZ;
    else process.env.TZ = originalTimezone;
  }
});

/** Ordinary business receipts remain in the standard layout, even with multiple timestamps. */
test("ordinary meeting receipts stay outside the travel layout", () => {
  const context = { cards: [{
    kind: "result", status: "completed", title: "两场会议已保存",
    blocks: [{ type: "timeline", items: [
      { title: "设计评审", time: "2026-12-26T08:00:00+08:00" },
      { title: "客户培训", time: "2026-12-27T09:30:00+08:00" },
    ] }],
  }] };
  const html = renderToStaticMarkup(createElement(ApiOperationCard, { context }));
  assert.doesNotMatch(html, /aria-label="分段行程"/);
});

test("confirmed writes remain ordered when the model returns only text", () => {
  const context = { cards: [], business_receipts: ["上午会议","下午会议"].map((title, i) => ({
    receipt_id: String(i), record_id: String(i), label: "日程已更新", title,
  })) };
  const html = renderToStaticMarkup(createElement(ApiOperationCard, {context}));
  assert.ok(html.indexOf("上午会议") >= 0 && html.indexOf("下午会议") > html.indexOf("上午会议"));
});

test("a failed answer with verified receipts never presents the model's proposed summary as fact", () => {
  const { IntakeFailureActions } = loadTypeScriptModule(new URL("../components/mobile/intake-failure-actions.tsx", import.meta.url));
  const html = renderToStaticMarkup(createElement(IntakeFailureActions, {context:{
    write_state:"applied", business_receipts:[{receipt_id:"saved",record_id:"r",title:"开会",label:"日程已更新"}],
    applied_receipts:[{summary:"模型预期的另一条改变"}]}}));
  assert.doesNotMatch(html, /模型预期的另一条改变/);
});

/** Saved files remain individual accessible previews outside the assistant's prose. */
test("saved attachments present a document preview button and a thumbnail linking to the original", () => {
  const { AttachmentPreviews } = loadTypeScriptModule(new URL("../components/mobile/input-attachments.tsx", import.meta.url));
  const html = renderToStaticMarkup(createElement(AttachmentPreviews, { attachments: [
    {kind:"markdown", attachment_id:"doc-1", filename:"出行安排.md"}, {kind:"image", attachment_id:"photo-1"},
  ] }));
  assert.match(html, /aria-label="已保存附件"/);
  assert.match(html, /<button[^>]+aria-expanded="false"[^>]*>.*出行安排\.md.*预览.*<\/button>/s);
  assert.match(html, /href="\/api\/pa\/image-attachments\/photo-1\/original"/);
  assert.match(html, /src="\/api\/pa\/image-attachments\/photo-1\/thumbnail"/);
});
