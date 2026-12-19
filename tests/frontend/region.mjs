/* 前端纯函数测试的公共加载器：从 webapp/static/app.js 里抽取
   "== name ==" … "== /name ==" 标记区间，在 node:vm 里求值后导出指定函数
   （保持前端无构建步骤）。ctx 作为区间代码的全局环境注入——区间里引用的
   iconSvg / toast / setTimeout 等由各用例自己 stub。 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const APP = join(dirname(fileURLToPath(import.meta.url)),
                 "..", "..", "webapp", "static", "app.js");
const SRC = readFileSync(APP, "utf8");

export function loadRegion(name, exports, ctx = {}) {
  const start = SRC.indexOf(`/* == ${name} == */`);
  const end = SRC.indexOf(`/* == /${name} == */`);
  assert.ok(start >= 0 && end > start, `app.js 缺少 ${name} 标记区间`);
  const body = `${SRC.slice(start, end)}\n;({ ${exports.join(", ")} });`;
  return vm.runInNewContext(body, ctx);
}

/* vm 里造的对象原型属于另一个 realm，deepStrictEqual 会因此失败：
   展开成当前 realm 的普通对象再比较 */
export const plain = o => ({ ...o });
