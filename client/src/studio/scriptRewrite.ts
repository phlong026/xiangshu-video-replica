import {
  getLatestScriptRewriteTask,
  getScriptRewriteTask,
  rewriteProjectScript,
  type ScriptRewriteTask,
} from "../api";
import type { StudioDraft } from "./types";

type CopyPending = NonNullable<StudioDraft["pendingRewrite"]>;
type RewriteAttempt = { requestKey: string; startedAt: number };
type ReplicaPending = RewriteAttempt & {
  resultText: string;
  taskId?: string;
};
type PendingRecords = { copy: CopyPending; "replica-rewrite": ReplicaPending };
type RewritePage = keyof PendingRecords;

function pendingKey(page: RewritePage, accountId: string) {
  return `studio:pending-${page}:${accountId}`;
}

export function readPendingRewrite<P extends RewritePage>(
  page: P,
  accountId: string,
): PendingRecords[P] | undefined {
  try {
    const value = JSON.parse(
      sessionStorage.getItem(pendingKey(page, accountId)) ?? "null",
    );
    if (typeof value?.resultText !== "string") return;
    // 旧工坊记录允许缺少请求键和时间，复刻页用这两项判断是否可重试。
    if (page === "copy")
      return typeof value.scopeKey === "string" ? value : undefined;
    return typeof value.requestKey === "string" &&
      typeof value.startedAt === "number"
      ? value
      : undefined;
  } catch {
    return undefined;
  }
}

export function storePendingRewrite<P extends RewritePage>(
  page: P,
  accountId: string,
  pending?: PendingRecords[P],
) {
  try {
    const key = pendingKey(page, accountId);
    if (pending) sessionStorage.setItem(key, JSON.stringify(pending));
    else sessionStorage.removeItem(key);
  } catch {
    // 会话存储不可用时仍可提交，工坊还会保存云端草稿。
  }
}

export function lookupRewriteTask(
  taskId: string | undefined,
  projectId: string,
  identityId: string | null,
  sourceAssetId?: string | null,
) {
  return taskId
    ? getScriptRewriteTask(taskId)
    : getLatestScriptRewriteTask(projectId, identityId, sourceAssetId);
}

export function isRewriteRunning(task: ScriptRewriteTask) {
  return task.status === "PENDING" || task.status === "RUNNING";
}

// 离页后仍可能收到回执。同一个幂等键可以重试，只有对应的提交才能改恢复记录。
function ownsReplicaRewrite(accountId: string, attempt?: RewriteAttempt) {
  const active = readPendingRewrite("replica-rewrite", accountId);
  return (
    active?.requestKey === attempt?.requestKey &&
    active?.startedAt === attempt?.startedAt
  );
}

export async function submitRewriteTask(
  scope: ScriptRewriteScope,
  attempt: RewriteAttempt,
  copy?: {
    scopeKey: string;
    isCurrent: () => boolean;
    patchDraft: (patch: Partial<StudioDraft>) => void;
  },
) {
  const save = (record: ReplicaPending) => {
    if (!copy)
      return storePendingRewrite("replica-rewrite", scope.accountId, record);
    const pendingRewrite = { ...record, scopeKey: copy.scopeKey };
    storePendingRewrite("copy", scope.accountId, pendingRewrite);
    copy.patchDraft(
      "taskId" in record
        ? { pendingRewrite }
        : { pendingRewrite, rewriteCandidate: undefined },
    );
  };
  const submitted = {
    resultText: scope.resultText ?? scope.text,
    ...attempt,
  };
  save(submitted);
  const args = [
    scope.projectId,
    scope.text,
    scope.identityId || undefined,
    scope.sourceAssetId || undefined,
    attempt.requestKey,
  ] as const;
  const task = copy
    ? await rewriteProjectScript(...args, scope.instructions)
    : await rewriteProjectScript(...args);
  // 工坊只接管当前操作，复刻页离开后仍需留下任务 ID 供重进恢复。
  if (copy ? copy.isCurrent() : ownsReplicaRewrite(scope.accountId, attempt))
    save({ ...submitted, taskId: task.id });
  return task;
}

export function clearPendingRewrite(
  page: RewritePage,
  scope: ScriptRewriteScope,
  attempt?: RewriteAttempt,
) {
  // 会话存储不可写时仍需释放内存键。该操作独立校验作用域和请求键。
  if (attempt) clearScriptRewriteIdempotencyKey(scope, attempt.requestKey);
  if (
    page === "replica-rewrite" &&
    !ownsReplicaRewrite(scope.accountId, attempt)
  )
    return;
  storePendingRewrite(page, scope.accountId);
}

export function rewrittenDraft(
  script: StudioDraft["script"],
  task: ScriptRewriteTask,
  text: string,
): Partial<StudioDraft> {
  return {
    script: {
      ...script,
      text,
      confirmed: false,
      resultKind: "rewritten",
      rewriteTaskId: task.id,
    },
    scriptEdited: true,
  };
}

export function resolvePendingRewrite(
  scopeKey: string,
  cloud: StudioDraft["pendingRewrite"],
  local: StudioDraft["pendingRewrite"],
): StudioDraft["pendingRewrite"] {
  if (cloud?.scopeKey !== scopeKey)
    return local?.scopeKey === scopeKey ? local : undefined;
  if (local?.scopeKey !== scopeKey) return cloud;
  // 不同请求优先最新一次，同一请求的受理状态优先于滞后的云端保存。
  if (!cloud.requestKey || cloud.requestKey !== local.requestKey) {
    const order = (local.startedAt ?? 0) - (cloud.startedAt ?? 0);
    if (order) return order > 0 ? local : cloud;
  }
  return local.taskId && !cloud.taskId ? local : cloud;
}

export type ScriptRewriteScope = {
  accountId: string;
  projectId: string;
  /** 解析文案路径没有来源视频：二创按纯文本提交（与后端可选语义对齐）。 */
  sourceAssetId?: string;
  identityId: string;
  scriptId: string;
  scriptVersion: number;
  text: string;
  instructions?: string;
  resultText?: string;
  profileFingerprint?: string;
};

type InMemoryKeyState = {
  activeFingerprint?: string;
  keys: Map<string, string>;
};

const inMemoryKeys = new Map<string, InMemoryKeyState>();
const ACTIVE_FINGERPRINT = "$active";

function accountStorageKey(accountId: string) {
  return `studio:script-rewrite:${accountId}`;
}

function scopeFingerprint(scope: ScriptRewriteScope) {
  return JSON.stringify([
    scope.projectId,
    scope.sourceAssetId,
    scope.identityId,
    scope.scriptId,
    scope.scriptVersion,
    scope.text,
    scope.instructions ?? "",
    scope.profileFingerprint ?? "",
  ]);
}

function memoryKeys(accountId: string) {
  const storageKey = accountStorageKey(accountId);
  let state = inMemoryKeys.get(storageKey);
  if (!state) {
    state = { keys: new Map() };
    inMemoryKeys.set(storageKey, state);
  }
  return state;
}

function readStoredKeys(accountId: string): Record<string, string> {
  try {
    const decoded = JSON.parse(
      window.sessionStorage.getItem(accountStorageKey(accountId)) ?? "{}",
    );
    return decoded && typeof decoded === "object"
      ? (decoded as Record<string, string>)
      : {};
  } catch {
    return {};
  }
}

function writeStoredKeys(accountId: string, keys: Record<string, string>) {
  try {
    window.sessionStorage.setItem(
      accountStorageKey(accountId),
      JSON.stringify(keys),
    );
  } catch {
    // The in-memory copy still preserves retries for this mount.
  }
}

export function scriptRewriteIdempotencyKey(scope: ScriptRewriteScope): string {
  const fingerprint = scopeFingerprint(scope);
  const stored = readStoredKeys(scope.accountId);
  const memory = memoryKeys(scope.accountId);
  const previousFingerprint =
    stored[ACTIVE_FINGERPRINT] ?? memory.activeFingerprint;
  if (previousFingerprint && previousFingerprint !== fingerprint) {
    delete stored[previousFingerprint];
    memory.keys.delete(previousFingerprint);
  }
  stored[ACTIVE_FINGERPRINT] = fingerprint;
  memory.activeFingerprint = fingerprint;
  if (typeof stored[fingerprint] === "string" && stored[fingerprint]) {
    memory.keys.set(fingerprint, stored[fingerprint]);
    writeStoredKeys(scope.accountId, stored);
    return stored[fingerprint];
  }
  const existing = memory.keys.get(fingerprint);
  if (existing && previousFingerprint === fingerprint) {
    writeStoredKeys(scope.accountId, stored);
    return existing;
  }
  const created = crypto.randomUUID();
  memory.keys.set(fingerprint, created);
  stored[fingerprint] = created;
  writeStoredKeys(scope.accountId, stored);
  return created;
}

export function clearScriptRewriteIdempotencyKey(
  scope: ScriptRewriteScope,
  expectedKey: string,
) {
  const fingerprint = scopeFingerprint(scope);
  const stored = readStoredKeys(scope.accountId);
  if (stored[fingerprint] === expectedKey) {
    delete stored[fingerprint];
    writeStoredKeys(scope.accountId, stored);
  }
  const memory = memoryKeys(scope.accountId);
  if (memory.keys.get(fingerprint) === expectedKey)
    memory.keys.delete(fingerprint);
}

export function shouldClearScriptRewriteIdempotencyKey(error: unknown) {
  if (!error || typeof error !== "object") return false;
  const candidate = error as {
    code?: string;
    retryable?: boolean;
    status?: number;
  };
  if (candidate.code === "SCRIPT_REWRITE_SUBMISSION_UNCERTAIN") return false;
  if (candidate.retryable === true) return false;
  if (candidate.retryable === false) return true;
  return (
    candidate.status !== undefined &&
    candidate.status >= 400 &&
    candidate.status < 500
  );
}
