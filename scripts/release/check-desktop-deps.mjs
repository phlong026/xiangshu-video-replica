import { spawnSync } from "node:child_process";
import { resolve } from "node:path";

// Cargo.lock 包含非交付平台依赖。按安装包目标检查实际构建树，避免恢复 ZIP 解包
// 等已排除路径。确需引入这些依赖时须先复核 RustSec 公告及上游修复版本。
const targets = process.argv.slice(2);
if (!targets.length) {
  targets.push("x86_64-pc-windows-msvc", "aarch64-apple-darwin", "x86_64-apple-darwin");
}

for (const target of targets) {
  const tree = spawnSync(
    "cargo",
    [
      "tree",
      "--manifest-path",
      "client/src-tauri/Cargo.toml",
      "--locked",
      "--target",
      target,
      "--edges",
      "normal,build",
      "--prefix",
      "none",
      "--color",
      "never",
    ],
    { cwd: resolve(import.meta.dirname, "../.."), encoding: "utf8", timeout: 120_000 },
  );
  if (tree.status !== 0 || !tree.stdout.trim()) {
    console.error(`无法检查 ${target} 的桌面依赖，停止构建。`, tree.error ?? tree.stderr);
    process.exit(1);
  }
  const blocked = tree.stdout.match(/^(zip|glib|proc-macro-error|chrono) v.*$/gm);
  if (blocked) {
    console.error(`请复核 ${target} 的桌面依赖和 RustSec 公告，停止构建。`, blocked);
    process.exit(1);
  }
}
