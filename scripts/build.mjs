#!/usr/bin/env node
// Sinoglot 前端构建：把可读源码 src/index.js 同步成 Loader 加载的 dist/index.js。
//
// 为什么要自带构建脚本：
//   Decky Loader 只认 dist/index.js，而商城 CI 会用 Decky CLI 跑 `npm run build`。
//   本插件的前端是手写的、不依赖 React 打包（直接用 Loader 注入的 window.SP_REACT
//   和全局 DFL 拼元素），没有任何 npm 依赖，所以构建 = 复制 + 语法体检，
//   不需要 rollup / webpack / pnpm 锁文件，CI 上离线也能跑通。

import { readFileSync, writeFileSync, mkdirSync } from "node:fs";
import { execFileSync } from "node:child_process";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const src = join(root, "src", "index.js");
const outDir = join(root, "dist");
const out = join(outDir, "index.js");

const code = readFileSync(src, "utf8");

if (!code.includes("export { index as default }")) {
  throw new Error("src/index.js 缺少 `export { index as default }`，Loader 会加载不到插件入口");
}
if (!code.includes("__DECKY_SECRET_INTERNALS")) {
  throw new Error("src/index.js 没连 Loader API（缺 __DECKY_SECRET_INTERNALS），面板调不到后端");
}

mkdirSync(outDir, { recursive: true });
writeFileSync(out, code, "utf8");

// 产物语法自检：语法坏了宁可构建失败，也不要让 Loader 白屏。
execFileSync(process.execPath, ["--check", out], { stdio: "inherit" });

console.log(`built ${out} (${code.length} bytes)`);
