const resolvedReferenceCache = new Map<string, string>();

export function clearCustomerTaskReferenceCache(): void {
  resolvedReferenceCache.clear();
}

/** Resolve persisted references with session-scoped caching (cleared on session change). */
export async function attachCustomerTaskReferences(
  path: string,
  payload: unknown,
  readReference: (type: string, id: string) => Promise<{ short_ref: string }>,
  readableMessage: (message: unknown, fallback: string) => string,
): Promise<unknown> {
  const family =
    path.startsWith("/api/generation-batches") ||
    path.startsWith("/api/generation-tasks")
      ? "VIDEO"
      : path.includes("first-frame-tasks")
        ? "FIRST_FRAME_IMAGE"
        : path.includes("character-sheet-tasks") ||
            (path.startsWith("/api/simple-characters/") &&
              (path.includes("task-status") ||
                path.includes("/tasks") ||
                path.includes("/scene-looks")))
          ? "CHARACTER_SHEET_IMAGE"
          : path.includes("character-generation-tasks") ||
              (path.startsWith("/api/character-versions/") &&
                path.includes("/generation-tasks"))
            ? "CHARACTER_VIEW_IMAGE"
            : path.startsWith("/api/oral/tasks")
              ? "ORAL_VIDEO"
              : path.includes("analysis-tasks")
                ? "ANALYSIS"
                : path.startsWith("/api/viral/replica-pipelines")
                  ? "REPLICA_PIPELINE"
                  : null;
  if (!family) return payload;
  const validRef = (ref: unknown): ref is string =>
    typeof ref === "string" && /^[0-9A-F]{8}$/.test(ref);
  const pending = new Map<string, Promise<string>>();
  const reference = (id: string) => {
    const cacheKey = `${family}:${id}`;
    const cached = resolvedReferenceCache.get(cacheKey);
    if (cached) return Promise.resolve(cached);
    let request = pending.get(id);
    if (!request) {
      request = readReference(family, id)
        .then((result) => {
          if (!validRef(result.short_ref)) throw new Error("Invalid reference");
          const label = `错误编号：${result.short_ref}`;
          resolvedReferenceCache.set(cacheKey, label);
          return label;
        })
        .catch(() => `任务编号：${id}`);
      pending.set(id, request);
    }
    return request;
  };
  async function visit(value: unknown, depth = 0): Promise<unknown> {
    if (depth > 4 || !value || typeof value !== "object") return value;
    if (Array.isArray(value))
      return Promise.all(value.map((item) => visit(item, depth + 1)));
    const row = { ...value } as Record<string, unknown>;
    for (const key of ["items", "tasks", "batch"]) {
      if (row[key]) row[key] = await visit(row[key], depth + 1);
    }
    if (typeof row.id !== "string" || Array.isArray(row.tasks)) return row;
    const failed =
      ["FAILED", "SUBMISSION_UNCERTAIN", "UNKNOWN", "ARCHIVE_FAILED"].includes(
        String(row.status),
      ) || row.archive_status === "ARCHIVE_FAILED";
    if (!failed) return row;
    if (family === "REPLICA_PIPELINE") {
      // 编排任务没有 error_message 字段：失败说明在 failure.message 里。
      const failure = row.failure;
      if (failure && typeof failure === "object" && !Array.isArray(failure)) {
        const failureRow = { ...(failure as Record<string, unknown>) };
        const inlineRef = row.shortRef ?? row.short_ref;
        const label = validRef(inlineRef)
          ? `错误编号：${inlineRef}`
          : await reference(row.id);
        failureRow.message = `${readableMessage(
          failureRow.message,
          "本次任务未完成，请核对任务状态后重试。",
        )} ${label}`;
        row.failure = failureRow;
      }
      return row;
    }
    const field =
      "error_message_redacted" in row
        ? "error_message_redacted"
        : "error_message";
    const message = readableMessage(
      row[field],
      "本次任务未完成，请核对任务状态后重试。",
    );
    const label =
      family === "VIDEO" && validRef(row.short_ref)
        ? `错误编号：${row.short_ref}`
        : await reference(row.id);
    row[field] = `${message} ${label}`;
    return row;
  }
  return visit(payload);
}
