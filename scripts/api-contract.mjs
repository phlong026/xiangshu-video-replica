import { execFileSync } from "node:child_process";
import { readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import openapiTS, { astToString, COMMENT_HEADER } from "openapi-typescript";

import { bindings } from "./api-bindings.mjs";
const root = new URL("../", import.meta.url);
process.chdir(fileURLToPath(root));

const biome = createRequire(import.meta.url).resolve(
  "@biomejs/biome/bin/biome",
);
const options = {
  maxBuffer: 16 * 1024 * 1024,
  timeout: 60_000,
};
// 导出契约只需要运行环境，隔离部署配置和凭据。
const { PATH, SystemRoot, LOCALAPPDATA, TEMP, TMP, HOME, PYTHONHASHSEED } =
  process.env;
const schema = execFileSync(
  "uv",
  [
    "--offline",
    "--cache-dir",
    ".uv-cache",
    "run",
    "--project",
    "server",
    "--no-sync",
    "python",
    "-X",
    "utf8",
    "-c",
    "import json, sys; sys.path.insert(0, 'server'); from app.main import app; print(json.dumps(app.openapi()))",
  ],
  {
    ...options,
    encoding: "utf8",
    env: { PATH, SystemRoot, LOCALAPPDATA, TEMP, TMP, HOME, PYTHONHASHSEED },
  },
);

const spec = JSON.parse(schema);
const ast = await openapiTS(spec, { cwd: root });
const outputs = {
  api: astToString(ast),
  workspace: bindings(spec, readFileSync("client/src/api.ts", "utf8"), false),
  control: bindings(
    spec,
    readFileSync("client/src/api.admin.ts", "utf8"),
    true,
  ),
};
for (const [name, source] of Object.entries(outputs)) {
  const target = `client/src/generated/${name}.ts`;
  const generated = execFileSync(
    process.execPath,
    [biome, "format", "--stdin-file-path", target],
    { ...options, encoding: "utf8", input: COMMENT_HEADER + source },
  );
  if (process.argv[2] === "--write") {
    writeFileSync(target, generated);
  } else if (readFileSync(target, "utf8") !== generated) {
    console.error(
      `${target} 与服务端契约不一致，请在仓库根目录运行 npm run generate:api。`,
    );
    process.exitCode = 1;
  }
}
