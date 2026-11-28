// Run markdownlint with explicit inputs; don't discover other configs or ignores.
import { readFileSync } from "node:fs";
import { lint, readConfig } from "markdownlint/sync";

const { config } = readConfig(".markdownlint-readme.json");
const results = lint({
  strings: { "README.md": readFileSync("README.md", "utf8") },
  config,
  noInlineConfig: true,
});
if (results["README.md"].length) {
  console.error(JSON.stringify(results, null, 2));
  process.exitCode = 1;
}
