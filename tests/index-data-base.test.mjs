import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const html = readFileSync(new URL("../docs/index.html", import.meta.url), "utf8");

const baseMatch = html.match(/  function dataBase\(loc\) \{[\s\S]*?\n  \}\n/);
assert.ok(baseMatch, "dataBase must exist in index.html");

function dataBase(loc) {
  const context = { loc, result: undefined };
  vm.runInNewContext(baseMatch[0] + "result = dataBase(loc);", context);
  return context.result;
}

test("GitHub Pages reads data from raw main of the same repo", () => {
  assert.equal(
    dataBase({ hostname: "dlddu.github.io", pathname: "/reconciler/" }),
    "https://raw.githubusercontent.com/dlddu/reconciler/main/",
  );
  assert.equal(
    dataBase({ hostname: "dlddu.github.io", pathname: "/reconciler/index.html" }),
    "https://raw.githubusercontent.com/dlddu/reconciler/main/",
  );
});

test("the user site's custom domain (dlddu.dev/<repo>/) also reads raw main", () => {
  assert.equal(
    dataBase({ hostname: "dlddu.dev", pathname: "/reconciler/" }),
    "https://raw.githubusercontent.com/dlddu/reconciler/main/",
  );
  assert.equal(dataBase({ hostname: "dlddu.dev", pathname: "/" }), "");
  assert.equal(dataBase({ hostname: "example.dev", pathname: "/reconciler/" }), "");
});

test("a local server at the repo root reads data/ one level above docs/", () => {
  assert.equal(dataBase({ hostname: "localhost", pathname: "/docs/" }), "../");
  assert.equal(dataBase({ hostname: "127.0.0.1", pathname: "/docs/index.html" }), "../");
});

test("other hosts and paths read from the page's own path", () => {
  assert.equal(dataBase({ hostname: "localhost", pathname: "/" }), "");
  assert.equal(dataBase({ hostname: "127.0.0.1", pathname: "/index.html" }), "");
  assert.equal(dataBase({ hostname: "", pathname: "/tmp/index.html" }), "");
});

test("a user site root (no repo segment) falls back to relative paths", () => {
  assert.equal(dataBase({ hostname: "dlddu.github.io", pathname: "/" }), "");
});

test("records come from RECORD_BASE, templates from DATA_BASE", () => {
  const helper = (name) => html.match(new RegExp(`  function ${name}\\(url\\) \\{[\\s\\S]*?\\n  \\}\\n`))?.[0] ?? "";
  assert.match(helper("fetchJSON"), /fetch\(RECORD_BASE \+ url,/);
  assert.match(helper("fetchText"), /fetch\(DATA_BASE \+ url,/);
});

test("records are read from the data-snapshot branch only on Pages", () => {
  const source = html.match(/  function snapshotBase\(base\) \{[\s\S]*?\n  \}\n/)[0];
  const snapshotBase = (base) => vm.runInNewContext(`${source}snapshotBase(base);`, { base });
  assert.equal(
    snapshotBase("https://raw.githubusercontent.com/dlddu/reconciler/main/"),
    "https://raw.githubusercontent.com/dlddu/reconciler/data-snapshot/",
  );
  assert.equal(snapshotBase("../"), "");
  assert.equal(snapshotBase(""), "");
});
