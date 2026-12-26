import { writeFileSync } from "node:fs";
import { join } from "node:path";

// 固定串行负载，每轮计时只包括调用和模拟传输。常规回归只跑一轮。
export async function measureContracts(
  run: () => Promise<void>,
  count: () => number,
) {
  const dir = process.env.CONTRACT_BENCH_DIR;
  if (!dir) return run();
  for (let i = 0; i < 10; i++) await run();
  const samples = [];
  for (let i = 0; i < 60; i++) {
    const before = count();
    const start = performance.now();
    await run();
    samples.push({ ms: performance.now() - start, requests: count() - before });
  }
  writeFileSync(
    join(dir, "contract-samples.json"),
    JSON.stringify({ node: process.version, samples }),
  );
}
