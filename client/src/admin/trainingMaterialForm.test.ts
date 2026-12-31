import { describe, expect, it } from "vitest";

import { parseTagInput, trainingUrlError } from "./trainingMaterialForm";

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

describe("trainingUrlError", () => {
  it("只接受 http/https 完整网址", () => {
    expect(trainingUrlError("https://example.com/a?b=1")).toBe("");
    expect(trainingUrlError(" http://example.com/课程 ")).toBe("");
    expect(trainingUrlError("")).toBe("请填写跳转网址。");
    expect(trainingUrlError("javascript:alert(1)")).toContain("http://");
    expect(trainingUrlError("ftp://example.com/x")).toContain("http://");
    expect(trainingUrlError("example.com/x")).toContain("格式无效");
    expect(trainingUrlError("https://example.com/a b")).toContain("空白");
  });
});
