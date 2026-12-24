import type { ShotCard, ShotConsistencyIssue, ShotMotion } from "./api";

export type ShotSubject = {
  subject_id: string;
  label: string;
  kind: "PERSON" | "OBJECT";
  visibility: "VISIBLE" | "PARTIAL" | "OFFSCREEN" | "UNKNOWN";
};

export type ShotSubjectAction = {
  subject_id: string;
  translation: "STATIONARY" | "MOVING" | "UNKNOWN";
  gait: "NONE" | "WALKING" | "RUNNING" | "UNKNOWN" | "NOT_APPLICABLE";
  turning: "NONE" | "TURNING" | "UNKNOWN";
  gesture: "NONE" | "GESTURING" | "UNKNOWN" | "NOT_APPLICABLE";
  direction: ShotMotion["subject_direction"];
  path: string;
  hand_detail: string;
  description?: string;
};

export type ShotFacts = {
  schema_version: "storyboard.facts.v1";
  camera_shot_id: string;
  entry_boundary: "VIDEO_START" | "CUT" | "DISSOLVE" | "CONTINUOUS" | "UNKNOWN";
  subjects: ShotSubject[];
  primary_subject_id: string | null;
  actions: ShotSubjectAction[];
  camera: { motion: ShotMotion["camera_motion"]; detail: string };
  relative_motion: string;
  evidence: Array<{
    source: "VIDEO" | "AUDIO" | "METADATA" | "MANUAL";
    fields: string[];
    start_time: number;
    end_time: number;
    observation: string;
    status?: "CURRENT" | "STALE";
  }>;
};

export const FACT_OPTIONS = {
  translation: [
    ["UNKNOWN", "待确认"],
    ["STATIONARY", "无空间位移"],
    ["MOVING", "有空间位移"],
  ],
  gait: [
    ["UNKNOWN", "待确认"],
    ["NONE", "未迈步"],
    ["WALKING", "行走"],
    ["RUNNING", "跑动"],
    ["NOT_APPLICABLE", "不适用"],
  ],
  turning: [
    ["UNKNOWN", "待确认"],
    ["NONE", "未转身"],
    ["TURNING", "转身"],
  ],
  gesture: [
    ["UNKNOWN", "待确认"],
    ["NONE", "无手势"],
    ["GESTURING", "做手势"],
    ["NOT_APPLICABLE", "不适用"],
  ],
  direction: [
    ["unknown", "待确认"],
    ["toward_camera", "向镜头"],
    ["away_from_camera", "背离镜头"],
    ["left", "向画面左"],
    ["right", "向画面右"],
    ["lateral", "横向移动"],
    ["in_place", "原地"],
    ["none", "无"],
  ],
  camera: [
    ["UNKNOWN", "待确认"],
    ["STATIC", "固定机位"],
    ["PUSH_IN", "推近"],
    ["PULL_BACK", "拉远"],
    ["HANDHELD_TRACKING", "手持跟拍"],
    ["PAN", "横摇"],
    ["TILT", "纵摇"],
    ["FOLLOW", "跟随主体"],
    ["ORBIT", "环绕"],
    ["CRANE_UP", "升高"],
    ["CRANE_DOWN", "降低"],
    ["ZOOM_IN", "变焦拉近"],
    ["ZOOM_OUT", "变焦拉远"],
  ],
  entry_boundary: [
    ["UNKNOWN", "进入方式待确认"],
    ["VIDEO_START", "视频开始"],
    ["CUT", "硬切"],
    ["DISSOLVE", "叠化"],
    ["CONTINUOUS", "同镜头连续"],
  ],
  kind: [
    ["PERSON", "人物"],
    ["OBJECT", "物体"],
  ],
  visibility: [
    ["UNKNOWN", "可见情况待确认"],
    ["VISIBLE", "可见"],
    ["PARTIAL", "部分可见"],
    ["OFFSCREEN", "画外"],
  ],
} as const;

export function factLabel(
  options: readonly (readonly [string, string])[],
  value: string,
): string {
  return options.find(([key]) => key === value)?.[1] ?? "待确认（未识别）";
}

function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function hasStrings(
  value: unknown,
  fields: string[],
): value is Record<string, unknown> {
  return (
    isObject(value) && fields.every((field) => typeof value[field] === "string")
  );
}

/** 只解释当前契约；保留原对象中的附加证据，未知枚举由控件显式显示待确认。 */
export function readShotFacts(value: unknown): ShotFacts | null {
  if (
    !hasStrings(value, [
      "camera_shot_id",
      "entry_boundary",
      "relative_motion",
    ]) ||
    value.schema_version !== "storyboard.facts.v1" ||
    !(
      value.primary_subject_id === null ||
      typeof value.primary_subject_id === "string"
    ) ||
    !Array.isArray(value.subjects) ||
    !value.subjects.every((subject) =>
      hasStrings(subject, ["subject_id", "label", "kind", "visibility"]),
    ) ||
    !Array.isArray(value.actions) ||
    !value.actions.every(
      (action) =>
        hasStrings(action, [
          "subject_id",
          "translation",
          "gait",
          "turning",
          "gesture",
          "direction",
          "path",
          "hand_detail",
        ]) &&
        (action.description === undefined ||
          typeof action.description === "string"),
    ) ||
    !hasStrings(value.camera, ["motion", "detail"]) ||
    !Array.isArray(value.evidence) ||
    !value.evidence.every(
      (evidence) =>
        isObject(evidence) &&
        hasStrings(evidence, ["source", "observation"]) &&
        Array.isArray(evidence.fields) &&
        evidence.fields.every((field) => typeof field === "string") &&
        typeof evidence.start_time === "number" &&
        Number.isFinite(evidence.start_time) &&
        typeof evidence.end_time === "number" &&
        Number.isFinite(evidence.end_time) &&
        (evidence.status === undefined || typeof evidence.status === "string"),
    )
  )
    return null;
  return value as unknown as ShotFacts;
}

export function unknownSubjectAction(subjectId: string): ShotSubjectAction {
  return {
    subject_id: subjectId,
    translation: "UNKNOWN",
    gait: "UNKNOWN",
    turning: "UNKNOWN",
    gesture: "UNKNOWN",
    direction: "unknown",
    path: "",
    hand_detail: "",
  };
}

/** 旧观察仍保留可回看，但已修改字段不能继续借用它宣称经过视频确认。 */
export function invalidateShotEvidence(
  facts: ShotFacts,
  fields?: string[],
): ShotFacts {
  const overlaps = (left: string, right: string) =>
    left === right ||
    left.startsWith(`${right}.`) ||
    right.startsWith(`${left}.`);
  return {
    ...facts,
    evidence: facts.evidence.map((evidence) =>
      !fields ||
      evidence.fields.some((observed) =>
        fields.some((changed) => overlaps(observed, changed)),
      )
        ? { ...evidence, status: "STALE" }
        : evidence,
    ),
  };
}

const DIRECTIONAL_DIRECTIONS = new Set<ShotMotion["subject_direction"]>([
  "toward_camera",
  "away_from_camera",
  "left",
  "right",
  "lateral",
]);

/** 服务端 FACTS_DIRECTION_CONFLICT 的本地镜像，用于判断问题在修正后是否已消失。 */
function actionHasDirectionConflict(action: ShotSubjectAction): boolean {
  return (
    (action.translation === "STATIONARY" &&
      DIRECTIONAL_DIRECTIONS.has(action.direction)) ||
    (action.translation === "MOVING" &&
      (action.direction === "none" || action.direction === "in_place"))
  );
}

export function hasFactsDirectionConflict(facts: ShotFacts): boolean {
  return facts.actions.some(actionHasDirectionConflict);
}

function inferMovingDirection(
  action: ShotSubjectAction,
): ShotSubjectAction["direction"] {
  const text = [action.description ?? "", action.path, action.hand_detail].join(
    " ",
  );
  if (/背离镜头|背对镜头|背向镜头|走远|远离镜头|向后走|向后移动/.test(text))
    return "away_from_camera";
  if (/向镜头|朝镜头|迎面|走近镜头|向前走|向前移动/.test(text))
    return "toward_camera";
  if (/向左|往左|左前方|左移|向画面左/.test(text)) return "left";
  if (/向右|往右|右前方|右移|向画面右/.test(text)) return "right";
  if (/横穿|横向|穿过画面|横移/.test(text)) return "lateral";
  return "unknown";
}

/**
 * 位移方向矛盾可以确定修正：保留更可靠的位移/步态/转身观察，只把方向归一。
 * 无空间位移时只能是 none / in_place；有空间位移时不能是 none / in_place，
 * 优先从观察文字推断方向，推断不出记为 unknown，避免再把已确认的事实拦在保存门外。
 */
export function repairFactsDirectionConflicts(facts: ShotFacts): {
  facts: ShotFacts;
  changed: boolean;
} {
  const changedFields: string[] = [];
  const actions = facts.actions.map((action) => {
    if (!actionHasDirectionConflict(action)) return action;
    const direction: ShotSubjectAction["direction"] =
      action.translation === "STATIONARY"
        ? action.gait === "WALKING" ||
          action.gait === "RUNNING" ||
          action.turning === "TURNING"
          ? "in_place"
          : "none"
        : inferMovingDirection(action);
    changedFields.push(`actions.${action.subject_id}.direction`);
    return { ...action, direction };
  });
  if (changedFields.length === 0) return { facts, changed: false };
  return {
    facts: invalidateShotEvidence({ ...facts, actions }, changedFields),
    changed: true,
  };
}

export const AUTO_FIXABLE_SHOT_ISSUE_CODES: ReadonlySet<string> = new Set([
  "FACTS_DIRECTION_CONFLICT",
]);

function issueTargetIndexes(
  shots: ShotCard[],
  issue: ShotConsistencyIssue,
): number[] {
  const allWithFacts = shots.flatMap((shot, index) =>
    readShotFacts(shot.facts) ? [index] : [],
  );
  const shotId = issue.shot_id?.trim();
  if (!shotId) return allWithFacts;
  const matched = shots.flatMap((shot, index) =>
    shot.shot_id?.trim() === shotId ? [index] : [],
  );
  // 编号对不上时保守地按全部带事实的分镜处理：方向矛盾本身没有歧义。
  return matched.length ? matched : allWithFacts;
}

/** 按当前编辑后的分镜过滤已消除的可自动修正问题，其余问题原样保留。 */
export function pendingShotConsistencyIssues(
  shots: ShotCard[],
  issues: ShotConsistencyIssue[],
): ShotConsistencyIssue[] {
  return issues.filter((issue) => {
    if (!AUTO_FIXABLE_SHOT_ISSUE_CODES.has(issue.code)) return true;
    const indexes = issueTargetIndexes(shots, issue);
    // 分镜尚未读回时不能把服务端问题当成已消除，否则会提前放开首帧生成。
    if (indexes.length === 0) return true;
    return indexes.some((index) => {
      const facts = readShotFacts(shots[index]?.facts);
      return facts ? hasFactsDirectionConflict(facts) : true;
    });
  });
}

/** 对分镜表里的可自动修正冲突做一次性修复（目前仅位移方向矛盾）。 */
export function repairShotConsistencyConflicts(
  shots: ShotCard[],
  issues: ShotConsistencyIssue[],
): { shots: ShotCard[]; repaired: number } {
  const targets = new Set<number>();
  for (const issue of issues) {
    if (!AUTO_FIXABLE_SHOT_ISSUE_CODES.has(issue.code)) continue;
    for (const index of issueTargetIndexes(shots, issue)) targets.add(index);
  }
  let repaired = 0;
  const next = shots.map((shot, index) => {
    if (!targets.has(index)) return shot;
    const facts = readShotFacts(shot.facts);
    if (!facts) return shot;
    const result = repairFactsDirectionConflicts(facts);
    if (!result.changed) return shot;
    repaired += 1;
    return { ...shot, facts: result.facts };
  });
  return { shots: next, repaired };
}

export function formatSubjectAction(action: ShotSubjectAction): string {
  return [
    `位移：${factLabel(FACT_OPTIONS.translation, action.translation)}`,
    `步态：${factLabel(FACT_OPTIONS.gait, action.gait)}`,
    `转身：${factLabel(FACT_OPTIONS.turning, action.turning)}`,
    `手势：${factLabel(FACT_OPTIONS.gesture, action.gesture)}`,
    `方向：${factLabel(FACT_OPTIONS.direction, action.direction)}`,
    action.path,
    action.hand_detail,
    action.description,
  ]
    .filter(Boolean)
    .join("；");
}

export function formatShotFacts(facts: ShotFacts): string {
  const subject = facts.subjects.find(
    (item) => item.subject_id === facts.primary_subject_id,
  );
  return [
    subject
      ? `${subject.label || subject.subject_id}（${subject.subject_id}）`
      : "主要主体待确认",
    formatShotActions(facts),
    `镜头：${factLabel(FACT_OPTIONS.camera, facts.camera.motion)}`,
    facts.camera.detail,
    facts.relative_motion,
  ]
    .filter(Boolean)
    .join("；");
}

function formatShotActions(facts: ShotFacts): string {
  return (
    facts.subjects
      .map((subject) => {
        const action = facts.actions.find(
          (item) => item.subject_id === subject.subject_id,
        );
        return `${subject.label || subject.subject_id}（${subject.subject_id}）：${action ? formatSubjectAction(action) : "动作待确认"}`;
      })
      .join("；") || "无人物出镜"
  );
}

/** 这是界面预览，不把旧派生文字重新解释成事实；服务端保存时统一重算正式文字。 */
export function shotFactsView<T extends Partial<ShotCard>>(shot: T): T {
  const facts = readShotFacts(shot.facts);
  if (!facts)
    return shot.facts == null
      ? shot
      : {
          ...shot,
          subject: "主体待确认",
          person_count: null,
          action: "结构化事实待确认",
          camera_motion: "待确认",
          transition: "待确认",
          segment_kind: null,
          boundary_reason: "事实格式暂不支持，已保留原始内容",
        };
  const people = facts.subjects.filter((subject) => subject.kind === "PERSON");
  const count =
    facts.subjects.some(
      (subject) => !["PERSON", "OBJECT"].includes(subject.kind),
    ) ||
    people.some(
      (subject) =>
        !["VISIBLE", "PARTIAL", "OFFSCREEN"].includes(subject.visibility),
    )
      ? null
      : new Set(
          people
            .filter(
              (subject) =>
                subject.visibility === "VISIBLE" ||
                subject.visibility === "PARTIAL",
            )
            .map((subject) => subject.subject_id),
        ).size;
  const subject = facts.subjects.find(
    (item) => item.subject_id === facts.primary_subject_id,
  );
  const boundary = factLabel(FACT_OPTIONS.entry_boundary, facts.entry_boundary);
  return {
    ...shot,
    subject: subject
      ? `${subject.label || subject.subject_id}（${subject.subject_id}）`
      : count === 0
        ? "无人物出镜"
        : "主要主体待确认",
    person_count: count,
    action: formatShotActions(facts),
    camera_motion: [
      factLabel(FACT_OPTIONS.camera, facts.camera.motion),
      facts.camera.detail,
    ]
      .filter(Boolean)
      .join("；"),
    transition: boundary,
    segment_kind:
      facts.entry_boundary === "CUT" || facts.entry_boundary === "DISSOLVE"
        ? "SHOT_CUT"
        : facts.entry_boundary === "VIDEO_START" ||
            facts.entry_boundary === "CONTINUOUS"
          ? "ACTION_BEAT"
          : null,
    boundary_reason: `${facts.camera_shot_id || "摄影镜头待确认"} · ${boundary}`,
  };
}
