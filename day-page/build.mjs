#!/usr/bin/env node
// Build an offline test copy of the Tim's Day page.
//
//   node day-page/build.mjs <index.html> [--old <old index.html>] [--out <dir>]
//
// 1. Checks that every inline <script> in the page parses (a syntax error blanks the whole page).
// 2. Writes <out>/page.html: the page with fake-claude.js and checks.js in front of its own script. The calendar ids
//    the fake runtime needs are read from the page itself, so none are stored in this public repo.
// 3. With --old, writes <out>/old.html the same way, to compare the live version with an edited one.
// 4. Copies recipes.json from beside the page if it's there, and writes <out>/index.html with a link per scenario.
// Then: node day-page/serve.mjs  and open http://127.0.0.1:8765/ (the tab title says PASS or FAIL).
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
export const SCENARIOS = ["off", "auto", "undo", "failsave", "calfail"];

export function scripts(html) {
  return [...html.matchAll(/<script(\s[^>]*)?>([\s\S]*?)<\/script>/gi)].filter((m) => !/\bsrc=/.test(m[1] || "")).map((m) => m[2]);
}

export function syntaxErrors(html) {
  const out = [];
  scripts(html).forEach((code, i) => {
    try { new vm.Script(code, { filename: `inline script ${i + 1}` }); } catch (e) { out.push(`inline script ${i + 1}: ${e.message}`); }
  });
  return out;
}

export function calendarIds(html) {
  const get = (name) => (html.match(new RegExp(`const ${name} = "([^"]+)"`)) || [])[1];
  const ids = { BOT: get("BOT"), FOOD: get("FOOD") };
  if (!ids.BOT || !ids.FOOD) throw new Error("couldn't find `const BOT = \"…\"` and `const FOOD = \"…\"` in the page");
  return ids;
}

export function testCopy(html) {
  const inject = `<script>window.__DAY = ${JSON.stringify(calendarIds(html))};</script>\n` +
    `<script>${fs.readFileSync(path.join(HERE, "fake-claude.js"), "utf8")}</script>\n` +
    `<script>${fs.readFileSync(path.join(HERE, "checks.js"), "utf8")}</script>\n`;
  const i = html.search(/<script[\s>]/i);
  if (i < 0) throw new Error("the page has no <script>");
  return html.slice(0, i) + inject + html.slice(i);
}

function main(argv) {
  const args = { files: [] };
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === "--old") args.old = argv[++i];
    else if (argv[i] === "--out") args.out = argv[++i];
    else args.files.push(argv[i]);
  }
  if (args.files.length !== 1) { console.error("usage: node day-page/build.mjs <index.html> [--old <old index.html>] [--out <dir>]"); process.exit(2); }
  const out = args.out || path.join(HERE, "out");
  fs.mkdirSync(out, { recursive: true });
  let bad = false;
  const pages = [["page", args.files[0]], ...(args.old ? [["old", args.old]] : [])];
  for (const [name, file] of pages) {
    const html = fs.readFileSync(file, "utf8");
    const errs = syntaxErrors(html);
    if (errs.length) { bad = true; console.error(`${file}: syntax errors\n  ` + errs.join("\n  ")); }
    else console.log(`${file}: ${scripts(html).length} inline scripts parse`);
    fs.writeFileSync(path.join(out, name + ".html"), testCopy(html));
  }
  const recipes = path.join(path.dirname(args.files[0]), "recipes.json");
  if (fs.existsSync(recipes)) fs.copyFileSync(recipes, path.join(out, "recipes.json"));
  const links = pages.map(([name]) => `<h2>${name}.html</h2><ul>` + SCENARIOS.map((s) => `<li><a href="${name}.html#${s}">${s}</a></li>`).join("") + "</ul>").join("");
  fs.writeFileSync(path.join(out, "index.html"), `<!DOCTYPE html><meta charset="utf-8"><title>Day page checks</title><h1>Day page checks</h1>
<p>Open each scenario; the tab title says PASS or FAIL. Scenarios: ${SCENARIOS.join(", ")}.</p>${links}`);
  console.log(`wrote ${out}`);
  process.exit(bad ? 1 : 0);
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) main(process.argv.slice(2));
