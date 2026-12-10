// Type-check the site's JS against the pinned Supabase types. Runs in scripts/check.sh and CI.
import { createRequire } from "node:module";
import { existsSync, readdirSync } from "node:fs";
import { fileURLToPath } from "node:url";
const tooling = fileURLToPath(new URL("./", import.meta.url));
if (!existsSync(`${tooling}node_modules/typescript`)) {
  console.error("Site type check needs its pinned tools. Run: npm ci --prefix house-site/dev");
  process.exit(1);
}
const require = createRequire(`${tooling}package.json`),
  ts = require("typescript");
const root = fileURLToPath(new URL("../", import.meta.url));
const files = readdirSync(`${root}/js`)
  .filter((f) => f.endsWith(".js"))
  .map((f) => `${root}/js/${f}`);
const options = {
  allowJs: true,
  checkJs: true,
  noEmit: true,
  strict: true,
  target: ts.ScriptTarget.ES2022,
  module: ts.ModuleKind.ESNext,
  moduleResolution: ts.ModuleResolutionKind.Bundler,
  lib: ["lib.es2022.d.ts", "lib.dom.d.ts", "lib.dom.iterable.d.ts"],
  skipLibCheck: true,
  baseUrl: root,
  paths: {
    "@supabase/supabase-js": [
      require
        .resolve("@supabase/supabase-js")
        .replace(/index\.cjs$/, "index.d.mts"),
    ],
  },
};
const program = ts.createProgram(files, options),
  diagnostics = ts.getPreEmitDiagnostics(program);
for (const d of diagnostics)
  console.log(
    `${d.file?.fileName}:${d.file ? d.file.getLineAndCharacterOfPosition(d.start).line + 1 : 0} ${ts.flattenDiagnosticMessageText(d.messageText, " ")}`,
  );
console.log(`${diagnostics.length} type diagnostics`);
process.exitCode = diagnostics.length ? 1 : 0;
