/**
 * 开场容差（秒），必须与服务端 `server/app/h3_prompts.py` 的同名常量一致——
 * 服务端 `test_h3_prompts.py` 会比对两处字面量。首帧取自开场这段时间内、且仍在
 * 第一镜头里时，成片直接把它当作 0.00 秒的画面，不需要开场衔接。选帧面板的
 * 推荐与候选标签、手动合成是否必须填开场衔接都以同一套判断为准，几处说法才不会
 * 互相矛盾。人物参考匹配不看它。
 */
export const OPENING_FRAME_TOLERANCE_SECONDS = 1.5;

/** 分镜第一镜头的时间窗（秒），左闭右开，边界判定与服务端合成时一致。 */
export type OpeningShotWindow = { start_time: number; end_time: number };

/**
 * 从分镜首镜头读出时间窗；没有首镜头、或时间不是有效数值时返回 null。
 * 服务端遇到读不出的时间窗不做第一镜头判断，这里保持一致，免得前端比服务端严。
 * 时间只认数值类型：旧数据若把时间存成数字字符串，这里算读不出，退回只看开场
 * 容差（合成时服务端仍按数值读并把关），比服务端的读法略保守。
 */
export function openingShotWindow(
  shot: { start_time?: unknown; end_time?: unknown } | null | undefined,
): OpeningShotWindow | null {
  if (!shot) {
    return null;
  }
  const start = readTime(shot.start_time);
  const end = readTime(shot.end_time);
  return start === null || end === null
    ? null
    : { start_time: start, end_time: end };
}

function readTime(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/**
 * 首帧是否取自开场；时间戳未知或为负（历史选帧没有记录）不算。
 * 写成类型谓词：调用方据此继续使用时间戳时不必再判空。
 *
 * 传入第一镜头时间窗时，容差内还不够：画面要落在第一镜头里才算开场。第一镜头
 * 不足 1 秒就结束、或片头有黑场时，两边的判断会不一样，而服务端合成时只认
 * 「容差内且在第一镜头里」。不传时间窗时只看容差。
 */
export function isOpeningFrame(
  timestamp: number | undefined,
  firstShotWindow?: OpeningShotWindow | null,
): timestamp is number {
  if (
    timestamp === undefined ||
    timestamp < 0 ||
    timestamp > OPENING_FRAME_TOLERANCE_SECONDS
  ) {
    return false;
  }
  return (
    firstShotWindow === undefined ||
    firstShotWindow === null ||
    (timestamp >= firstShotWindow.start_time &&
      timestamp < firstShotWindow.end_time)
  );
}
