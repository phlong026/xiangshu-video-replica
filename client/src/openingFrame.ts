/**
 * 开场容差（秒），必须与服务端 `server/app/h3_prompts.py` 的同名常量一致——
 * 服务端 `test_h3_prompts.py` 会比对两处字面量。首帧取自开场这段时间内、且仍在
 * 第一镜头里时，成片直接把它当作 0.00 秒的画面，不需要开场衔接。选帧面板的
 * 候选标签与手动合成是否必须填开场衔接都以它为准，两处说法才不会互相矛盾。
 * 容差只是必要条件：容差内但已不在第一镜头里的画面，前端判断不了，由服务端
 * 在合成时另行要求开场衔接。人物参考匹配不看它。
 */
export const OPENING_FRAME_TOLERANCE_SECONDS = 1;

/**
 * 首帧是否取自开场；时间戳未知或为负（历史选帧没有记录）不算。
 * 写成类型谓词：调用方据此继续使用时间戳时不必再判空。
 */
export function isOpeningFrame(
  timestamp: number | undefined,
): timestamp is number {
  return (
    timestamp !== undefined &&
    timestamp >= 0 &&
    timestamp <= OPENING_FRAME_TOLERANCE_SECONDS
  );
}
