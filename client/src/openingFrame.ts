/**
 * 开场容差（秒），必须与服务端 `server/app/h3_prompts.py` 的同名常量一致——
 * 服务端 `test_h3_prompts.py` 会比对两处字面量。首帧取自开场这段时间内时，成片
 * 直接把它当作 0.00 秒的画面，不需要开场衔接。选帧标签、手动合成、人物参考
 * 匹配都以它为准，几处说法才不会互相矛盾。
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
