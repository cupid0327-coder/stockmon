/* 「再点一次确认」与持仓表单小工具（formtools 区间）。
   withStopTakeIfChanged 是「改成本价时止损/止盈跟随重算」能生效的前提：
   表单以前总是全量提交原值，后端分不出「没动」和「手工改过」。 */
import test from "node:test";
import assert from "node:assert/strict";
import { loadRegion, plain } from "./region.mjs";

const timers = [];
const ctx = {
  iconSvg: n => `<svg data-icon="${n}"></svg>`,
  toasts: [],
  toast: (msg, isErr) => ctx.toasts.push([msg, !!isErr]),
  setTimeout: cb => { timers.push(cb); },
};
const F = loadRegion("formtools", [
  "armConfirm", "armIcon", "formNum", "numOrNull", "withStopTakeIfChanged", "warn",
  "inButton",
], ctx);

const fakeForm = (stop, take) => ({
  querySelector: sel => ({ value: sel.includes("stop_loss") ? stop : take }),
});
function fakeBtn() {
  const cls = new Set();
  return {
    innerHTML: `<span class="ic">${ctx.iconSvg("trash-2")}</span>`,
    isConnected: true,
    classList: { contains: c => cls.has(c), add: c => cls.add(c), remove: c => cls.delete(c) },
  };
}
function reset() { timers.length = 0; ctx.toasts.length = 0; }

test("withStopTakeIfChanged：没改动就不带（后端据此在改成本价时跟随重算）", () => {
  const orig = { stop_loss: 9.2, take_profit: 11.5 };
  const body = F.withStopTakeIfChanged({ cost: 12 }, fakeForm("9.2", "11.5"), orig);
  assert.deepEqual(plain(body), { cost: 12 });
});

test("withStopTakeIfChanged：改了才带，清空传 null，数值相同只是写法不同算没改", () => {
  const orig = { stop_loss: 9.2, take_profit: 11.5 };
  assert.deepEqual(plain(F.withStopTakeIfChanged({}, fakeForm("9.5", "11.5"), orig)),
                   { stop_loss: 9.5 });
  assert.deepEqual(plain(F.withStopTakeIfChanged({}, fakeForm("9.2", "12"), orig)),
                   { take_profit: 12 });
  assert.deepEqual(plain(F.withStopTakeIfChanged({}, fakeForm("9.20", "11.50"), orig)), {});
  assert.deepEqual(plain(F.withStopTakeIfChanged({}, fakeForm("", "11.5"), orig)),
                   { stop_loss: null });
  assert.deepEqual(plain(F.withStopTakeIfChanged({}, fakeForm("", ""), orig)),
                   { stop_loss: null, take_profit: null });
});

test("withStopTakeIfChanged：原来没设、现在填了 → 带；都没填则不带", () => {
  assert.deepEqual(plain(F.withStopTakeIfChanged({}, fakeForm("9.2", ""), {})),
                   { stop_loss: 9.2 });
  assert.deepEqual(plain(F.withStopTakeIfChanged({}, fakeForm("", ""), {})), {});
});

test("formNum / numOrNull：空串、空白、null 都归一成 null", () => {
  const fd = k => ({ get: key => ({ cost: " 12.5 ", shares: "", stop: null }[key] ?? null) });
  assert.equal(F.formNum(fd(), "cost"), 12.5);
  assert.equal(F.formNum(fd(), "shares"), null);
  assert.equal(F.formNum(fd(), "stop"), null);
  assert.equal(F.numOrNull(undefined), null);
  assert.equal(F.numOrNull("  "), null);
  assert.equal(F.numOrNull("9.2"), 9.2);
  assert.equal(F.numOrNull(0), 0);
});

test("armConfirm：第一次点只进入待确认态，第二次才执行", () => {
  reset();
  const btn = fakeBtn();
  let calls = 0, armed = 0, idled = 0;
  const go = () => F.armConfirm(btn, () => { armed++; }, () => { idled++; }, () => { calls++; });
  go();
  assert.deepEqual([calls, armed, idled, btn.classList.contains("arm")], [0, 1, 0, true]);
  go();
  assert.equal(calls, 1);
});

test("armConfirm：2.6 秒后自动恢复；按钮已从页面移除则不动它", () => {
  reset();
  const btn = fakeBtn();
  let idled = 0;
  const go = () => F.armConfirm(btn, () => {}, () => { idled++; }, () => {});
  go();
  assert.equal(timers.length, 1);
  btn.isConnected = false;
  timers.shift()();
  assert.deepEqual([idled, btn.classList.contains("arm")], [0, true]);

  btn.isConnected = true;
  btn.classList.remove("arm");
  go();
  timers.shift()();
  assert.deepEqual([idled, btn.classList.contains("arm")], [1, false]);
  // 恢复之后再点：重新进入待确认，而不是直接执行
  let calls = 0;
  F.armConfirm(btn, () => {}, () => {}, () => { calls++; });
  assert.equal(calls, 0);
});

test("armIcon：垃圾桶 → ✓，2.6 秒后恢复；第一次点击给出连带删除提示", () => {
  reset();
  const btn = fakeBtn();
  let ran = 0;
  F.armIcon(btn, "会同时移除该持仓记录", () => { ran++; });
  assert.equal(ran, 0);
  assert.match(btn.innerHTML, /data-icon="check"/);
  assert.deepEqual(ctx.toasts, [["会同时移除该持仓记录", true]]);

  timers.shift()();
  assert.match(btn.innerHTML, /data-icon="trash-2"/);
  assert.equal(btn.classList.contains("arm"), false);

  // 超时恢复后再点：重新进入待确认（不带提示语的自选删除），再点一次才执行
  F.armIcon(btn, "", () => { ran++; });
  assert.equal(ran, 0);
  assert.match(btn.innerHTML, /data-icon="check"/);
  F.armIcon(btn, "", () => { ran++; });
  assert.equal(ran, 1);
  assert.equal(ctx.toasts.length, 1);
});

test("warn：接口报错统一走 toast", () => {
  reset();
  F.warn(new Error("保存失败"));
  assert.deepEqual(ctx.toasts, [["保存失败", true]]);
});

test("inButton：按钮处理器换掉自己的内容后，行级处理器仍能认出这是按钮里的点击", () => {
  // armIcon 第一次点击：旧图标节点已脱离文档，e.target.closest("button") 会得到 null
  const button = { tagName: "BUTTON" };
  const oldIcon = { tagName: "SPAN", closest: () => null };
  assert.equal(F.inButton({ target: oldIcon, composedPath: () => [oldIcon, button, {}] }), true);
  // 点的是行里的文字 / 自选名称
  const text = { tagName: "SPAN", closest: () => null };
  assert.equal(F.inButton({ target: text, composedPath: () => [text, { tagName: "DIV" }, {}] }), false);
});
