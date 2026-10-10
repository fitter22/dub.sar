#!/usr/bin/env node
/**
 * Automated smoke test for the built website and Pyodide runtime.
 *
 * Verifies that:
 * 1. Build assets (manifest.json, wheel, runner.py, catalog.json) exist in dist/.
 * 2. Pyodide 314.0.7 loads and installs the generated DUB.SAR wheel via micropip.
 * 3. The runner executes tablets across interpreter and VM backends.
 * 4. Diagnostics, error locations, and input handling work as specified.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const distDir = path.resolve(__dirname, "../dist");

async function main() {
  console.log("Running website and runtime smoke tests...");

  // 1. Check build files
  const catalogPath = path.join(distDir, "catalog.json");
  const manifestPath = path.join(distDir, "runtime/manifest.json");
  const runnerPath = path.join(distDir, "runtime/runner.py");

  if (!fs.existsSync(catalogPath)) {
    throw new Error(`catalog.json not found in ${distDir}`);
  }
  if (!fs.existsSync(manifestPath)) {
    throw new Error(`manifest.json not found in ${distDir}/runtime`);
  }
  if (!fs.existsSync(runnerPath)) {
    throw new Error(`runner.py not found in ${distDir}/runtime`);
  }

  const catalog = JSON.parse(fs.readFileSync(catalogPath, "utf8"));
  if (!Array.isArray(catalog) || catalog.length < 40) {
    throw new Error(`catalog.json should contain at least 40 entries, found ${catalog.length}`);
  }
  console.log(`Verified catalog.json (${catalog.length} examples)`);

  const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
  const wheelPath = path.join(distDir, "runtime", manifest.wheel);
  if (!fs.existsSync(wheelPath)) {
    throw new Error(`Wheel file ${manifest.wheel} not found in ${distDir}/runtime`);
  }
  console.log(`Verified manifest.json and wheel (${manifest.wheel})`);

  // 2. Load Pyodide 314.0.7 and install wheel
  console.log("Loading Pyodide runtime in Node...");
  const { loadPyodide } = await import("pyodide");
  const pyodide = await loadPyodide();
  console.log(`Pyodide ${pyodide.version} initialized`);

  await pyodide.loadPackage("micropip");
  const wheelBuffer = fs.readFileSync(wheelPath);
  pyodide.FS.writeFile("/" + manifest.wheel, wheelBuffer);
  await pyodide.runPythonAsync(`import micropip; await micropip.install("emfs:/${manifest.wheel}")`);

  const version = pyodide.runPython("__import__('dubsar').__version__");
  if (version !== manifest.version) {
    throw new Error(`Version mismatch: wheel reports ${version}, manifest reports ${manifest.version}`);
  }
  console.log(`Installed dubsar package version ${version}`);

  // 3. Load runner.py
  const runnerCode = fs.readFileSync(runnerPath, "utf8");
  pyodide.runPython(runnerCode);

  // 4. Test 3-4-5 scholar tablet on interpreter backend
  const scholar345 = `problem
    w : 3 meter
    h : 4 meter
    w_sq : w w multiply
    h_sq : h h multiply
    hyp_sq : w_sq h_sq add
    hyp : hyp_sq square-root
result
    hyp
`;
  pyodide.globals.set("src", scholar345);
  pyodide.globals.set("backend", "interpreter");
  pyodide.globals.set("stdin", "");
  const resScholar = JSON.parse(pyodide.runPython("execute(src, backend, stdin)"));
  if (!resScholar.ok || !resScholar.output || resScholar.output[0] !== "5 meter") {
    throw new Error(`Unexpected interpreter result: ${JSON.stringify(resScholar)}`);
  }
  console.log("Interpreter backend: verified 3-4-5 triangle yields '5 meter'");

  // 5. Test 3-4-5 scholar tablet on bytecode VM backend
  pyodide.globals.set("backend", "vm");
  const resVm = JSON.parse(pyodide.runPython("execute(src, backend, stdin)"));
  if (!resVm.ok || !resVm.output || resVm.output[0] !== "5 meter") {
    throw new Error(`Unexpected VM result: ${JSON.stringify(resVm)}`);
  }
  console.log("VM backend: verified 3-4-5 triangle yields '5 meter'");

  // 6. Test diagnostic error reporting on invalid source
  const badSource = `problem
    x : 3 meter + 2 day
result
    x
`;
  pyodide.globals.set("src", badSource);
  pyodide.globals.set("backend", "interpreter");
  const resError = JSON.parse(pyodide.runPython("execute(src, backend, stdin)"));
  if (resError.ok || resError.errorType !== "DubSarUnitError" || resError.line !== 2 || resError.col !== 17) {
    throw new Error(`Unexpected error diagnostic result: ${JSON.stringify(resError)}`);
  }
  if (!resError.diagnostic || !resError.diagnostic.includes("DubSarUnitError")) {
    throw new Error(`Diagnostic message missing DubSarUnitError header: ${resError.diagnostic}`);
  }
  console.log("Diagnostics: verified error classification, line/col location, and formatted text");

  // 7. Test interactive input handling
  const inputSource = `problem
    a : ask "first"
    b : ask "second"
    sum : a b add
result
    sum
`;
  pyodide.globals.set("src", inputSource);
  pyodide.globals.set("stdin", "10\n20\n");
  const resInput = JSON.parse(pyodide.runPython("execute(src, backend, stdin)"));
  if (!resInput.ok || !resInput.output || resInput.output[0] !== "30") {
    throw new Error(`Unexpected input execution result: ${JSON.stringify(resInput)}`);
  }
  console.log("Interactive input: verified multi-line stdin processing");

  console.log("All website runtime smoke checks passed successfully!");
}

main().catch((err) => {
  console.error("Website runtime smoke test failed:", err);
  process.exit(1);
});
