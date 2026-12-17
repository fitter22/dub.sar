const PYODIDE_INDEX = "https://cdn.jsdelivr.net/pyodide/v314.0.7/full/";

interface LoadMessage {
  type: "load";
  runtimeBaseUrl?: string;
}

interface RunMessage {
  type: "run";
  id: number;
  source: string;
  backend: string;
  stdin: string;
}

type Inbound = LoadMessage | RunMessage;

interface PyodideLike {
  loadPackage: (name: string) => Promise<unknown>;
  runPythonAsync: (code: string) => Promise<unknown>;
  globals: {
    set: (name: string, value: string) => void;
  };
  runPython: (code: string) => string;
}

const scope = globalThis as unknown as {
  location: { origin: string; href: string };
  onmessage: ((event: MessageEvent<Inbound>) => void) | null;
  postMessage: (message: unknown) => void;
};

let pyodide: PyodideLike | null = null;
let loading: Promise<void> | null = null;
let runtimeBase = new URL("runtime/", scope.location.href).href;

async function ensureRuntime(base?: string): Promise<void> {
  if (base) {
    runtimeBase = base;
  }
  if (pyodide) {
    return;
  }
  if (!loading) {
    loading = (async () => {
      const moduleUrl = `${PYODIDE_INDEX}pyodide.mjs`;
      const pyodideModule = (await import(/* @vite-ignore */ moduleUrl)) as {
        loadPyodide: (options: { indexURL: string }) => Promise<PyodideLike>;
      };
      const runtime = await pyodideModule.loadPyodide({ indexURL: PYODIDE_INDEX });
      const manifestUrl = new URL("manifest.json", runtimeBase).href;
      const manifest = (await (await fetch(manifestUrl)).json()) as { wheel: string };
      const wheelUrl = new URL(manifest.wheel, runtimeBase).href;
      const runnerUrl = new URL("runner.py", runtimeBase).href;
      await runtime.loadPackage("micropip");
      runtime.globals.set("wheel_url", wheelUrl);
      await runtime.runPythonAsync("import micropip\nawait micropip.install(wheel_url)\n");
      const runner = await (await fetch(runnerUrl)).text();
      runtime.runPython(runner);
      pyodide = runtime;
    })().catch((error: unknown) => {
      loading = null;
      throw error;
    });
  }
  await loading;
}

scope.onmessage = (event: MessageEvent<Inbound>) => {
  const message = event.data;
  if (message.type === "load") {
    ensureRuntime(message.runtimeBaseUrl)
      .then(() => {
        const version = pyodide?.runPython("__import__('dubsar').__version__") ?? "";
        scope.postMessage({ type: "ready", version });
      })
      .catch((error: unknown) => {
        scope.postMessage({
          type: "ready-error",
          message: error instanceof Error ? error.message : String(error),
        });
      });
    return;
  }
  ensureRuntime()
    .then(() => {
      if (!pyodide) {
        throw new Error("The runtime did not load.");
      }
      pyodide.globals.set("source_text", message.source);
      pyodide.globals.set("backend_name", message.backend);
      pyodide.globals.set("stdin_text", message.stdin);
      const started = Date.now();
      const raw = pyodide.runPython("execute(source_text, backend_name, stdin_text)");
      const payload = JSON.parse(String(raw)) as Record<string, unknown>;
      scope.postMessage({
        type: "result",
        id: message.id,
        elapsedMs: Date.now() - started,
        ...payload,
      });
    })
    .catch((error: unknown) => {
      scope.postMessage({
        type: "result",
        id: message.id,
        ok: false,
        errorType: "InternalError",
        diagnostic: error instanceof Error ? error.message : String(error),
      });
    });
};
