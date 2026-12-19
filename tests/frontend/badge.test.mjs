/* 状态徽章口径（badge 区间）：看板行、自选行、详情页共用 badgeMeta，
   优先级 停用 > 收盘轮正式状态 > 按现价 vs 年线的临时判定 > 等待收盘。 */
import test from "node:test";
import assert from "node:assert/strict";
import { loadRegion, plain } from "./region.mjs";

const { badgeMeta } = loadRegion("badge", ["badgeMeta"]);

test("badgeMeta：停用优先于一切（哪怕收盘轮给过正式状态）", () => {
  const formal = { label: "有效破位", cls: "badge-danger", tip: "t" };
  assert.deepEqual(plain(badgeMeta(formal, 0, 10, 9)),
                   { label: "已停用", cls: "badge-above",
                     tip: "已停用：不参与监控与收盘确认" });
});

test("badgeMeta：收盘轮已给出的正式状态原样返回", () => {
  const formal = { label: "有效破位", cls: "badge-danger", tip: "t" };
  assert.equal(badgeMeta(formal, 1, 10, 9), formal);
  // 现价已经在年线上方，也不能盖掉收盘轮的结论（以每日收盘确认为准）
  assert.equal(badgeMeta(formal, 1, 99, 10), formal);
});

test("badgeMeta：收盘轮还没覆盖时按现价与年线临时判定", () => {
  const above = badgeMeta(null, 1, 12, 10);
  assert.equal(above.label, "年线上方 · 待收盘确认");
  assert.equal(above.cls, "badge-above");
  assert.match(above.tip, /以每日收盘确认为准/);
  const below = badgeMeta(null, 1, 9, 10);
  assert.equal(below.label, "年线下方 · 待确认");
  assert.equal(below.cls, "badge-muted");
  assert.equal(badgeMeta(null, 1, 10, 10).cls, "badge-above");   // 站在年线上 = 上方
});

test("badgeMeta：没有现价或年线时等待收盘", () => {
  for (const [price, ma] of [[null, 10], [10, null], [10, 0], [undefined, undefined]]) {
    const m = badgeMeta(null, 1, price, ma);
    assert.equal(m.label, "等待收盘", `${price} / ${ma}`);
    assert.equal(m.cls, "badge-above");
    assert.match(m.tip, /等待第一次收盘确认/);
  }
});

test("badgeMeta：三处入口都带 label / cls / tip（详情页 data-tip 依赖 tip）", () => {
  for (const m of [badgeMeta(null, 1, 12, 10), badgeMeta(null, 0, 12, 10),
                   badgeMeta(null, 1, null, null)]) {
    for (const k of ["label", "cls", "tip"]) {
      assert.equal(typeof m[k], "string", k);
      assert.ok(m[k].length > 0, k);
    }
  }
});
