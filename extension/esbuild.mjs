import { build } from "esbuild";

await build({
  entryPoints: ["src/extension.ts"],
  bundle: true,
  outfile: "dist/extension.js",
  platform: "node",
  format: "cjs",
  target: "node20",
  // `vscode` is the editor's own module. The other two are `ws`'s native
  // speedups: it requires them in a try/catch and falls back to JavaScript,
  // so leaving them out keeps the bundle pure JavaScript, and bundling them
  // is not even possible when they are installed — they are `.node` binaries.
  external: ["vscode", "bufferutil", "utf-8-validate"],
  sourcemap: true,
  logLevel: "info",
});
