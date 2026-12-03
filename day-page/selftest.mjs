#!/usr/bin/env node
// Checks build.mjs itself against a tiny made-up page (CI runs this; the real page isn't in this repo).
import assert from "node:assert/strict";
import { syntaxErrors, calendarIds, testCopy, scripts } from "./build.mjs";

const page = `<!DOCTYPE html><html><head><title>x</title></head><body><p>hi</p>
<script>
  const BOT = "bot-test@group.calendar.google.com";
  const FOOD = "food-test@group.calendar.google.com";
  console.log(BOT, FOOD);
</script></body></html>`;

assert.deepEqual(syntaxErrors(page), []);
assert.equal(syntaxErrors(page.replace("console.log(BOT, FOOD);", "console.log(BOT, FOOD;")).length, 1);
assert.deepEqual(calendarIds(page), { BOT: "bot-test@group.calendar.google.com", FOOD: "food-test@group.calendar.google.com" });
assert.throws(() => calendarIds("<script>const X = 1;</script>"));

const copy = testCopy(page);
const s = scripts(copy);
assert.equal(s.length, 4, "three injected scripts in front of the page's own");
assert.match(s[0], /window\.__DAY = \{"BOT":"bot-test@/);
assert.match(s[1], /window\.claude = /);
assert.match(s[2], /PASS|FAIL/);
assert.match(s[3], /const BOT = /);
assert.deepEqual(syntaxErrors(copy), [], "the fake runtime and the checks parse");
console.log("day-page selftest ok");
