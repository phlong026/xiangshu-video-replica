import { writeFileSync } from "node:fs";
import { join } from "node:path";

// 正常回归只走一次断言。显式指定已有输出目录时才预热、复测并保留每次样本。
export async function measureStudio(
  name: string,
  operation: (index: number) => void | Promise<void>,
  counters: () => Record<string, number>,
) {
  const dir = process.env.STUDIO_BENCH_DIR;
  if (!dir) return operation(0);
  for (let i = 0; i < 10; i++) await operation(i);
  const initial = counters();
  const ms: number[] = [];
  for (let i = 0; i < 60; i++) {
    const start = performance.now();
    await operation(i);
    ms.push(performance.now() - start);
  }
  const counts = counters();
  for (const key of Object.keys(counts)) counts[key] -= initial[key];
  writeFileSync(
    join(dir, `${name}.json`),
    JSON.stringify({ node: process.version, name, ms, counts }),
  );
}
