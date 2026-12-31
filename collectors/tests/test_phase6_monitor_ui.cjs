const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

// 1. WorkspaceCache split "data" / "state" key support
{
  const storeMap = new Map();
  const fakeIndexedDB = {
    open() {
      const req = {};
      queueMicrotask(() => {
        const db = {
          createObjectStore() {},
          close() {},
          transaction(_storeName, _mode) {
            const tx = {};
            const objectStore = {
              put(val, key) { storeMap.set(key, val); const r = {result: key}; queueMicrotask(() => tx.oncomplete && tx.oncomplete()); return r; },
              get(key) { const r = {result: storeMap.get(key)}; queueMicrotask(() => tx.oncomplete && tx.oncomplete()); return r; },
              delete(key) { storeMap.delete(key); const r = {result: undefined}; queueMicrotask(() => tx.oncomplete && tx.oncomplete()); return r; },
            };
            return Object.assign(tx, {objectStore: () => objectStore});
          },
        };
        req.result = db;
        if (req.onupgradeneeded) req.onupgradeneeded();
        if (req.onsuccess) req.onsuccess();
      });
      return req;
    },
  };
  const ctx = {window: {}, indexedDB: fakeIndexedDB, Map, Promise, Error};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../monitor/web/workspace-cache.js"), "utf8"), ctx);

  (async () => {
    await ctx.window.CollectorWorkspaceCache.action("db1", "put", {rows: [1, 2, 3]}, "data");
    await ctx.window.CollectorWorkspaceCache.action("db1", "put", {page: 2}, "state");
    const data = await ctx.window.CollectorWorkspaceCache.action("db1", "get", undefined, "data");
    const state = await ctx.window.CollectorWorkspaceCache.action("db1", "get", undefined, "state");
    assert.deepEqual(data, {rows: [1, 2, 3]});
    assert.deepEqual(state, {page: 2});
    await ctx.window.CollectorWorkspaceCache.action("db1", "delete");
    assert.equal(await ctx.window.CollectorWorkspaceCache.action("db1", "get", undefined, "data"), undefined);
    assert.equal(await ctx.window.CollectorWorkspaceCache.action("db1", "get", undefined, "state"), undefined);

    // 2. Canvas fast-path scatter rendering for >= 800 points (zero <circle> DOM nodes)
    class Element {
      constructor(tag) {
        this.tag = tag;
        this.children = [];
        this.attrs = {};
        this.style = {};
        this.classList = {toggle() {}, contains: () => false, add() {}, remove() {}};
        this.listeners = {};
      }
      setAttribute(k, v) { this.attrs[k] = String(v); }
      getAttribute(k) { return this.attrs[k]; }
      append(...items) { this.children.push(...items); }
      replaceChildren(...items) { this.children = items; }
      addEventListener(type, fn) { this.listeners[type] = fn; }
      getBoundingClientRect() { return {left: 0, top: 0, width: 680, height: 520}; }
      getContext(kind) {
        if (this.tag !== "canvas" || kind !== "2d") return null;
        return {
          clearRect() {},
          save() {},
          restore() {},
          scale() {},
          beginPath() {},
          moveTo() {},
          arc() { this.arcCalls = (this.arcCalls || 0) + 1; },
          fill() {},
          stroke() {},
        };
      }
    }
    const scatterCtx = {
      window: {devicePixelRatio: 1, CollectorKorean: {value: r => r.korean}},
      document: {
        documentElement: {},
        createElement: tag => new Element(tag),
        createElementNS: (_, tag) => new Element(tag),
        querySelectorAll: () => [],
      },
      getComputedStyle: () => ({getPropertyValue: () => ""}),
      Intl,
      Number,
      Math,
    };
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../monitor/web/scatter.js"), "utf8"), scatterCtx);
    assert.equal(typeof scatterCtx.window.CollectorScatter.clearSelection, "function");

    const bigHost = new Element("div");
    bigHost.clientWidth = 680;
    const manyRows = Array.from({length: 1500}, (_, i) => ({
      reel_id: `CODE${i}`,
      x: 10 + i,
      y: 20 + (i % 500),
      korean: i % 3 === 0,
      username: i === 42 ? "target_creator" : "other",
    }));
    scatterCtx.window.CollectorScatter(bigHost, manyRows, "x", "y", "X", "Y", r => r.reel_id, true, "target_creator");
    const svg = bigHost.children.find(c => c.tag === "svg");
    const canvas = bigHost.children.find(c => c.tag === "canvas");
    assert.ok(svg, "expected svg axes container");
    assert.ok(canvas, "expected canvas point layer for 1500 points");
    assert.equal(svg.children.filter(c => c.tag === "circle").length, 0, "expected zero SVG circle nodes in canvas mode");

    console.log("PASS: Phase 6 WorkspaceCache split keys and Canvas scatter fast-path");
  })().catch(err => {
    console.error(err);
    process.exit(1);
  });
}
