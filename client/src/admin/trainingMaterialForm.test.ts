import { describe, expect, it } from "vitest";

import { parseTagInput } from "./trainingMaterialForm";

describe("parseTagInput", () => {
  it("去除全部空白，合并仅空格差异的同义标签", () => {
    expect(parseTagInput("AI 即创、AI即创， IP 克隆\nIP克隆")).toEqual([
      "AI即创",
      "IP克隆",
    ]);
  });

  it("保留分隔符拆分与保序去重", () => {
    expect(parseTagInput(" 庭院 、庭院，外观\n外观")).toEqual(["庭院", "外观"]);
  });
});
