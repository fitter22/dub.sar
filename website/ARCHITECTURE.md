# Website architecture

The public site is a static page plus one in-browser runtime. A visitor can read the landing page, edit a tablet, and execute it locally. Normal execution does not call a backend server.

## What runs a tablet

The playground uses one stable runtime: CPython compiled to WebAssembly, loaded through [Pyodide 314.0.7](https://cdn.jsdelivr.net/pyodide/v314.0.7/full/) from jsDelivr (aligned with Python 3.14). After that runtime is initialized, the page installs a wheel built from this repository and evaluates `website/runtime/runner.py`.

`execute(source, backend, stdin)` parses the tablet and runs either:

- the reference interpreter (`Interpreter.run`)
- the bytecode machine (`Compiler` then `VirtualMachine.execute`)

Both engines are the ones shipped in the `dubsar` package. The page does not reimplement the language in JavaScript, and it does not compile a fresh WebAssembly module for every tablet.

This is the stable-runtime approach. A second approach already exists in the language: `dubsar compile --target=wasm` emits WebAssembly text, and `wat2wasm` turns that text into a binary. The website build still produces that artifact for the 3-4-5 meter tablet (`sample.wat` and, when `wat2wasm` is on `PATH`, `sample.wasm`). That module demonstrates the compiler backend. The playground does not use it to run arbitrary source, because a per-program module would not cover the interpreter's full behavior (archive lookup, input, diagnostics) without a second implementation.

The native C backend is not available in the browser.

## Loading and subpath independence

Pyodide, the wheel, and the runner stay unloaded during the first paint. The page starts the download when the playground scrolls into view, when Try a tablet is used, or when a comparison tablet is opened. The web worker preserves the initialized runtime after the first load.

Assets are referenced relative to the site root (`./` base URL and `document.baseURI`), ensuring the site deploys correctly whether hosted at the domain root (`https://example.com/`) or under a subpath (such as `https://user.github.io/dub.sar/` or a local path).

`website/scripts/prepare_assets.py` writes the files the worker fetches:

- `catalog.json`, parsed from `examples/*.dub` (one catalog, the repository examples)
- `runtime/dubsar-<version>-*.whl`
- `runtime/runner.py`
- `runtime/manifest.json`, including the package version shown in the UI
- `runtime/sample.wat` and `runtime/sample.wasm`

## Editor and approximate highlighting

CodeMirror 6 provides the editor: line numbers, four-space indentation, bracket and quote closing, undo, and an explicitly approximate lexical layer for scholar keywords, comments (`#` and `𒑰`), strings, sexagesimal numerals, and identifiers. Cuneiform runs are highlighted as lexical tokens rather than keywords to avoid mis-styling valid cuneiform identifiers. Canonical parsing, sign-disambiguation, and execution take place in the DUB.SAR runtime inside Pyodide.

The typeface stack is Noto Sans, then Noto Sans Cuneiform, so Latin stays Latin and signs still have a font.

## Limits, races, and lifecycle recovery

- **Execution time limit**: The page thread abandons a run after 8 seconds by terminating the worker and creating a fresh worker on the next execution. That bound stops tablets that do not return.
- **Retryable load failures**: If Pyodide or wheel loading encounters a network error, the failed worker is terminated and reset, allowing the visitor to retry immediately without reloading the page.
- **Stale-result invalidation**: When a user selects a different example, restores baseline source, or edits the editor content during an active run, the pending request is invalidated so late-arriving results from previous source code are discarded.
- **Diagnostics**: Syntax, name, unit, and other `DubSarError` failures return formatted diagnostic text with line and column numbers. The editor moves the cursor to the indicated position.

## Deployment model

The website output in `website/dist/` is completely static and deployment-neutral. The hosting origin (whether a self-hosted ROCK Pi S0 via Cloudflare Tunnel, Caddy, Nginx, or static cloud hosting) only serves static HTML, CSS, JavaScript, and WebAssembly assets. Tablet execution happens entirely client-side inside the visitor's browser via Pyodide.
