import { describe, expect, it } from "vitest";
import { DEFAULT_IMAGE_MODEL, imageModelOrDefault } from "./ImageModelSelect";

describe("imageModelOrDefault", () => {
  it("沿用发布版本记录的可选模式", () => {
    expect(imageModelOrDefault("nano-banana-pro-2k")).toBe(
      "nano-banana-pro-2k",
    );
    expect(imageModelOrDefault("gpt-image-2")).toBe("gpt-image-2");
  });

  it("历史占位值、未知模式与空值都回退默认模式", () => {
    expect(imageModelOrDefault("deterministic-v1")).toBe(DEFAULT_IMAGE_MODEL);
    expect(imageModelOrDefault("local_simple_upload")).toBe(
      DEFAULT_IMAGE_MODEL,
    );
    expect(imageModelOrDefault(null)).toBe(DEFAULT_IMAGE_MODEL);
    expect(imageModelOrDefault(undefined)).toBe(DEFAULT_IMAGE_MODEL);
  });
});
