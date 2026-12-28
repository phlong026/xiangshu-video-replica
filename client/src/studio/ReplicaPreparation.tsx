import { useEffect, useRef, useState } from "react";
import {
  capturePromptSession,
  customerVisibleErrorMessage,
  type ScriptRewriteTask,
  ScriptRewriteTaskError,
  waitForScriptRewriteTask,
} from "../api";
import { useStudio } from "./context";
import {
  clearPendingRewrite,
  isRewriteRunning,
  lookupRewriteTask,
  readPendingRewrite,
  rewrittenDraft,
  type ScriptRewriteScope,
  scriptRewriteIdempotencyKey,
  shouldClearScriptRewriteIdempotencyKey,
  storePendingRewrite,
  submitRewriteTask,
} from "./scriptRewrite";
import type { StudioDraft } from "./types";
import { Button, Hint, Icon, Panel } from "./ui";

// S7：改写任务跨会话恢复。离开或刷新页面会丢掉会话内的等待，任务仍在后台跑，
// 但结果无人接收。重进时若无恢复，用户会把"结果未回填"当成失败而重复提交——
// 任务已成功后重复提交会重新扣费。pending 记录发起时的正文与幂等 key：同 tab
// 重进优先按 taskId 精确查询，跨会话回退到 latest 查询，并按来源/身份/正文
// 严格匹配后才回填，避免把别的改写结果错误覆盖到当前文案。

function replicaRewriteTaskMatches(
  task: ScriptRewriteTask,
  draft: StudioDraft,
  expectedText: string,
  referenceAssetId: string | undefined,
): boolean {
  return (
    task.project_id === draft.projectId &&
    (task.identity_id ?? "") === (draft.ipId ?? "") &&
    (task.source_asset_id ?? undefined) === referenceAssetId &&
    task.source_text === expectedText &&
    (task.instructions ?? "") === ""
  );
}

// 由复刻页统一解析项目。草稿来源也可能是提取文案的音轨或爆款视频 ID，
// 只有项目上的 reference_asset_id 能作为改写来源。
export function ReplicaNarration({
  referenceAssetId,
  referencePending = false,
}: {
  referenceAssetId?: string;
  referencePending?: boolean;
}) {
  const { state, user, review, patchDraft } = useStudio();
  const draft = state.draft;
  const readOnly = user.role === "auditor";
  const key = JSON.stringify([
    user.id,
    draft.id,
    draft.projectId,
    referenceAssetId,
    draft.ipId,
  ]);
  const latest = useRef({
    key,
    text: draft.script.text,
    revision: 0,
    draft,
    patchDraft,
    readOnly,
  });
  const revision =
    latest.current.revision +
    Number(
      latest.current.key !== key || latest.current.text !== draft.script.text,
    );
  latest.current = {
    key,
    text: draft.script.text,
    revision,
    draft,
    patchDraft,
    readOnly,
  };
  const mounted = useRef(true);
  const inFlight = useRef(false);
  const recoveryCheckedRef = useRef(new Set<string>());
  const recoveryOperationRef = useRef(0);
  const narrationRef = useRef<HTMLTextAreaElement | null>(null);
  const narrationChars = Array.from(draft.script.text).length;
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [undo, setUndo] = useState<{
    key: string;
    before: string;
    after: string;
  } | null>(null);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  // 口播文案框按内容自适应高度：固定大框在短文案时留出一整块空白，长文案又要
  // 内部滚动。夹在 84–264px 之间（与 CSS 的 min/max-height 同源），超出后才滚动。
  // biome-ignore lint/correctness/useExhaustiveDependencies: 文本变化是重算高度的唯一触发条件，effect 内部靠 scrollHeight 测量实际内容。
  useEffect(() => {
    const el = narrationRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(Math.max(el.scrollHeight, 84), 264)}px`;
  }, [draft.script.text]);
  const rewriteScope = (
    projectId: string,
    text: string,
  ): ScriptRewriteScope => {
    const currentDraft = latest.current.draft;
    return {
      accountId: user.id,
      projectId,
      sourceAssetId: referenceAssetId ?? "",
      identityId: currentDraft.ipId ?? "",
      scriptId: currentDraft.script.id,
      scriptVersion: currentDraft.script.version,
      text,
    };
  };
  const applyRewrite = (
    task: ScriptRewriteTask,
    text: string,
    before: string,
  ) => {
    setUndo({ key, before, after: text });
    latest.current.patchDraft(
      rewrittenDraft(latest.current.draft.script, task, text),
    );
    setMessage("AI 改写已完成，可继续编辑");
  };
  // S7：挂载恢复。等待中的任务只存在于会话内，重进时查询并接管：运行中的
  // 恢复等待、已完成的直接回填（附撤销）、失败的给出上次失败信息。正文在
  // 等待期间被编辑过时不覆盖；来源/身份/正文不匹配一律不动。
  // biome-ignore lint/correctness/useExhaustiveDependencies: 恢复检查按项目范围仅执行一次（recoveryCheckedRef 保证），依赖列表覆盖 effect 内实际读取的草稿字段。
  useEffect(() => {
    if (
      review ||
      readOnly ||
      referencePending ||
      !draft.projectId ||
      !draft.script.text.trim()
    )
      return;
    const checkKey = JSON.stringify([
      user.id,
      draft.projectId,
      referenceAssetId ?? "",
      draft.ipId ?? "",
    ]);
    if (recoveryCheckedRef.current.has(checkKey)) return;
    recoveryCheckedRef.current.add(checkKey);
    const operation = ++recoveryOperationRef.current;
    const started = { ...latest.current };
    const sessionCurrent = capturePromptSession();
    const current = () =>
      operation === recoveryOperationRef.current &&
      mounted.current &&
      sessionCurrent() &&
      latest.current.key === started.key &&
      !latest.current.readOnly;
    const projectId = draft.projectId;
    const pending = readPendingRewrite("replica-rewrite", user.id);
    const expectedText = pending?.resultText ?? draft.script.text;
    void (async () => {
      let task: ScriptRewriteTask | null;
      try {
        task = await lookupRewriteTask(
          pending?.taskId,
          projectId,
          draft.ipId ?? null,
          referenceAssetId ?? null,
        );
      } catch (cause) {
        if (current())
          setMessage(
            customerVisibleErrorMessage(
              cause,
              "读取上次 AI 改写任务失败，可重新提交。",
            ),
          );
        return;
      }
      if (
        !current() ||
        !task ||
        !replicaRewriteTaskMatches(
          task,
          latest.current.draft,
          expectedText,
          referenceAssetId,
        )
      )
        return;
      // 结果已经回填过（任务标记或正文任一命中）就不再处理，避免重复提示与撤销。
      if (
        task.id === latest.current.draft.script.rewriteTaskId ||
        task.result?.rewritten_text?.trim() === latest.current.draft.script.text
      ) {
        storePendingRewrite("replica-rewrite", user.id);
        return;
      }
      const scope = rewriteScope(projectId, expectedText);
      const recoveryFailed = (cause: unknown) => {
        if (shouldClearScriptRewriteIdempotencyKey(cause))
          clearPendingRewrite("replica-rewrite", scope, pending);
        if (current())
          setMessage(
            customerVisibleErrorMessage(cause, "上次 AI 改写未完成，请重试。"),
          );
      };
      let completed = task;
      if (isRewriteRunning(task)) {
        inFlight.current = true;
        if (current()) setBusy(true);
        try {
          completed = await waitForScriptRewriteTask(task.id);
        } catch (cause) {
          recoveryFailed(cause);
          return;
        } finally {
          inFlight.current = false;
          if (mounted.current) setBusy(false);
        }
      }
      if (!current()) return;
      const rewritten = completed.result?.rewritten_text?.trim();
      if (completed.status !== "SUCCEEDED" || !rewritten) {
        if (
          completed.status === "FAILED" ||
          completed.status === "SUBMISSION_UNCERTAIN"
        ) {
          recoveryFailed(new ScriptRewriteTaskError(completed));
        }
        return;
      }
      // 任务成功：还原结果。正文在等待期间被编辑过时不覆盖，仅提示。
      clearPendingRewrite("replica-rewrite", scope, pending);
      const latestScript = latest.current.draft.script;
      if (latestScript.text !== expectedText) {
        setMessage("AI 改写已完成，但文案已修改，结果未覆盖。");
        return;
      }
      applyRewrite(completed, rewritten, expectedText);
    })();
  }, [
    draft.id,
    draft.ipId,
    draft.projectId,
    draft.script.id,
    draft.script.text,
    referenceAssetId,
    referencePending,
    key,
    readOnly,
    review,
    user.id,
  ]);
  const rewrite = async () => {
    if (
      review ||
      readOnly ||
      referencePending ||
      inFlight.current ||
      !draft.projectId ||
      !draft.script.text.trim()
    )
      return;
    const started = { ...latest.current };
    const sessionCurrent = capturePromptSession();
    const current = () =>
      mounted.current &&
      sessionCurrent() &&
      latest.current.key === started.key &&
      !latest.current.readOnly;
    const scope = rewriteScope(draft.projectId, draft.script.text);
    // S7：上次留下的 pending 若正文一致，复用同一幂等 key——失败重试时服务端
    // 拉起原任务而不是新建任务；也已失效的旧 key 不会让新请求误命中旧结果。
    const retryPending = readPendingRewrite("replica-rewrite", user.id);
    const requestKey =
      retryPending && retryPending.resultText === scope.text
        ? retryPending.requestKey
        : scriptRewriteIdempotencyKey(scope);
    const attempt = {
      requestKey,
      startedAt: Math.max(Date.now(), (retryPending?.startedAt ?? 0) + 1),
    };
    inFlight.current = true;
    setBusy(true);
    setMessage("");
    try {
      const task = await submitRewriteTask(scope, attempt);
      const result = await waitForScriptRewriteTask(task.id);
      if (
        result.status !== "SUCCEEDED" ||
        !result.result?.rewritten_text?.trim()
      )
        throw new Error(
          result.error_message || "AI 改写未完成，当前文案已保留。",
        );
      clearPendingRewrite("replica-rewrite", scope, attempt);
      if (!current()) return;
      if (latest.current.revision !== started.revision) {
        setMessage("文案已修改，迟到的改写结果未覆盖当前内容。");
        return;
      }
      applyRewrite(result, result.result.rewritten_text, started.text);
    } catch (cause) {
      if (shouldClearScriptRewriteIdempotencyKey(cause)) {
        clearPendingRewrite("replica-rewrite", scope, attempt);
      }
      if (current())
        setMessage(
          customerVisibleErrorMessage(cause, "AI 改写失败，当前文案已保留。"),
        );
    } finally {
      inFlight.current = false;
      if (mounted.current) setBusy(false);
    }
  };
  return (
    <Panel className="creation-replica-narration">
      <div className="creation-panel-title-row">
        <span className="creation-replica-narration__title">
          口播文案
          {narrationChars > 0 ? <small>{narrationChars} 字</small> : null}
        </span>
        <Button
          variant="outline"
          disabled={
            readOnly ||
            review ||
            referencePending ||
            busy ||
            !draft.projectId ||
            !draft.script.text.trim()
          }
          onClick={() => void rewrite()}
        >
          <Icon name="sparkles" />
          {busy ? "AI 改写中…" : "AI 改写"}
        </Button>
      </div>
      <textarea
        ref={narrationRef}
        aria-label="口播文案"
        className="creation-textarea"
        rows={3}
        readOnly={readOnly}
        value={draft.script.text}
        onChange={(event) => {
          if (!readOnly)
            patchDraft({
              script: {
                ...draft.script,
                text: event.target.value,
                confirmed: false,
              },
              scriptEdited: true,
            });
        }}
        placeholder="完成拆解后，原视频口播文案会出现在这里。"
      />
      <div className="creation-panel-title-row">
        {message && <Hint>{message}</Hint>}
        <Button
          variant="primary"
          disabled={
            readOnly ||
            review ||
            busy ||
            !draft.projectId ||
            draft.script.confirmed
          }
          onClick={() =>
            patchDraft({ script: { ...draft.script, confirmed: true } })
          }
        >
          {draft.script.confirmed
            ? "已确认"
            : draft.script.text.trim()
              ? "确认"
              : "确认无口播"}
        </Button>
        {undo?.key === key && undo.after === draft.script.text && (
          <Button
            variant="quiet"
            disabled={readOnly || busy}
            onClick={() => {
              patchDraft({
                script: {
                  ...draft.script,
                  text: undo.before,
                  confirmed: false,
                },
                scriptEdited: true,
              });
              setUndo(null);
              setMessage("已撤销上次改写");
            }}
          >
            撤销上次改写
          </Button>
        )}
      </div>
    </Panel>
  );
}
