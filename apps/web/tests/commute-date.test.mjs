import assert from "node:assert/strict";
import test from "node:test";
import { linkedCommuteDate } from "../lib/mobile/commute-date.mjs";

/** A Bark link opens the original service day, including dates in the past. */
test("commute links select a valid exact service date", () => {
  assert.equal(linkedCommuteDate(["2024-02-29"], () => "2026-11-27"), "2024-02-29");
});

/** Missing, repeated or impossible dates preserve the plan's default selection. */
test("commute links fall back for missing or invalid service dates", () => {
  for (const values of [[], ["2026-02-29"], ["2026-11-31"], ["2026-2-01"],
    ["0000-01-01"], ["https://example.test"], ["2026-11-27", "2026-11-28"]]) {
    assert.equal(linkedCommuteDate(values, () => "2026-11-27"), "2026-11-27");
  }
});

test("the same selected day controls both panels and a passed arrival hides today's check", async () => {
  const {commuteAdviceMode} = await import("../lib/mobile/commute-date.mjs");
  const day = {service_date:"2026-12-01",status:"upcoming",arrival_local_time:"08:00"};
  assert.equal(commuteAdviceMode(day, "2026-12-01", "07:59"), "today");
  assert.equal(commuteAdviceMode(day, "2026-12-01", "08:00"), "past");
  assert.equal(commuteAdviceMode(day, "2026-11-30", "23:00"), "selected");
  assert.equal(commuteAdviceMode(null, "2026-12-01", "08:00"), "loading");
});

test("enabled standalone plans retain today's check only before arrival on a service day", async () => {
  const {commuteAdviceMode} = await import("../lib/mobile/commute-date.mjs");
  const day = {service_date:"2026-12-01",status:"inactive",arrival_local_time:"08:00"};
  const plan = {enabled:true,matter_id:null,weekdays:[2]};
  assert.equal(commuteAdviceMode(day,day.service_date,"07:50",plan), "today");
  assert.equal(commuteAdviceMode(day,day.service_date,"08:00",plan), "past");
  assert.equal(commuteAdviceMode(day,day.service_date,"07:50",{...plan,weekdays:[3]}), "selected");
  assert.equal(commuteAdviceMode(day,day.service_date,"07:50",{...plan,matter_id:"paused"}), "selected");
});
