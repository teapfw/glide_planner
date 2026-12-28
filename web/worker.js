"use strict";
// Runs functions of the Rust core on request. Each worker has a core of its own; see core/src/lib.rs.
let core = null;

function run({ name, args, given }) {
  if (given) {
    const single = given instanceof Float32Array;
    const at = core[single ? "input32" : "input"](given.length);
    new given.constructor(core.memory.buffer, at, given.length).set(given);
  }
  const count = core[name](...args);
  if (count < 0) {
    const text = new Uint8Array(core.memory.buffer, core.message(), -count);
    return { refused: new TextDecoder().decode(text) };
  }
  if (!count) return {};
  const single = name === "altitudes" || name === "edges";
  // A copy, because the core reuses this memory.
  return { data: single ? new Float32Array(core.memory.buffer, core.output32(), count).slice()
    : new Float64Array(core.memory.buffer, core.output(), count).slice() };
}

onmessage = async ({ data: message }) => {
  try {
    if (message.module) {
      core = (await WebAssembly.instantiate(message.module)).exports;
      return;
    }
    if (message.name === "own_edges") { // for the worker that collects them, which needs no copy
      core.edges(...message.args);
      core.keep_edges(message.args[0]);
      postMessage({ id: message.id });
      return;
    }
    const answer = run(message);
    postMessage({ id: message.id, ...answer }, answer.data ? [answer.data.buffer] : []);
  } catch (error) {
    postMessage({ id: message.id, crashed: String(error?.stack || error) });
  }
};
