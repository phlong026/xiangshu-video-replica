import { describe, expect, it } from "vitest";

import { isOpeningFrame, openingShotWindow } from "./openingFrame";

// 与服务端 h3_prompts 的规则一致：开场容差只是必要条件，画面还要落在第一镜头
// 的时间窗里（左闭右开）；时间窗读不出时不做第一镜头判断。
describe("开场帧判定", () => {
  it("没有第一镜头时间窗时只看开场容差", () => {
    expect(isOpeningFrame(0.8)).toBe(true);
    expect(isOpeningFrame(0.8, null)).toBe(true);
    expect(isOpeningFrame(0.8, openingShotWindow(null))).toBe(true);
  });

  it("容差内的画面还要落在第一镜头里", () => {
    const shortOpening = { start_time: 0, end_time: 0.5 };
    expect(isOpeningFrame(0.4, shortOpening)).toBe(true);
    expect(isOpeningFrame(0.5, shortOpening)).toBe(false);
    expect(isOpeningFrame(0.8, shortOpening)).toBe(false);
  });

  it("片头有黑场时，第一镜头里的画面也算开场", () => {
    const afterLeadIn = { start_time: 0.6, end_time: 3 };
    expect(isOpeningFrame(0.2, afterLeadIn)).toBe(false);
    expect(isOpeningFrame(0.8, afterLeadIn)).toBe(true);
    expect(isOpeningFrame(1.5, afterLeadIn)).toBe(true);
    expect(isOpeningFrame(1.6, afterLeadIn)).toBe(false);
  });

  it("时间窗读不出时按没有时间窗处理", () => {
    expect(openingShotWindow({ start_time: "0", end_time: 1 })).toBeNull();
    expect(
      openingShotWindow({ start_time: 0, end_time: Number.NaN }),
    ).toBeNull();
    expect(openingShotWindow(undefined)).toBeNull();
  });

  it("时间戳未知或为负不算开场画面", () => {
    expect(isOpeningFrame(undefined, { start_time: 0, end_time: 3 })).toBe(
      false,
    );
    expect(isOpeningFrame(-1, { start_time: 0, end_time: 3 })).toBe(false);
  });
});
