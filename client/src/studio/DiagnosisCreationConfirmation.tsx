import { useEffect, useRef, useState } from "react";
import { customerVisibleErrorMessage } from "../api";
import type { components } from "../generated/api";
import { Button, Hint, StudioDialog } from "./ui";

export type DiagnosisTopicBrief = Omit<
  components["schemas"]["DiagnosisTopic"],
  "evidenceRefs"
> & {
  actorId: string;
  reportId: string;
  snapshotVersion: number;
  evidenceRefs: string[];
};

type Draft = {
  actorId: string;
  draftId: string;
  expiresAt: string;
  cancel: (draftId: string) => Promise<void>;
};

export type DiagnosisCreationIntent = Draft &
  (
    | {
        kind: "reference";
        title: string;
        canonicalVideoId: string;
        projectId: string;
        assetId: string;
      }
    | {
        kind: "topic";
        brief: DiagnosisTopicBrief;
        confirm: (draftId: string) => Promise<DiagnosisTopicBrief>;
      }
  );

export function DiagnosisTopicDetails({
  brief,
}: {
  brief: DiagnosisTopicBrief;
}) {
  return (
    <>
      <ul>
        {brief.titleCandidates.map((title) => (
          <li key={title}>{title}</li>
        ))}
      </ul>
      <p>{brief.opening}</p>
      <p>
        {brief.format}
        {brief.durationSeconds == null
          ? ""
          : ` · 建议 ${brief.durationSeconds} 秒`}
      </p>
      <p>{brief.rationale.text}</p>
      <details>
        <summary>选题依据</summary>
        <p>
          报告 {brief.reportId} · 版本 {brief.snapshotVersion}
        </p>
        <p>行动 {brief.actionIds.join("、")}</p>
        <p>证据 {brief.evidenceRefs.join("、")}</p>
      </details>
      <ul>
        {brief.materials.map((material) => (
          <li key={material}>{material}</li>
        ))}
      </ul>
    </>
  );
}

export function DiagnosisCreationConfirmation<T>({
  intent,
  submit,
  onAccepted,
  onDismiss,
}: {
  intent: DiagnosisCreationIntent;
  submit: () => Promise<T>;
  onAccepted: (result: T) => void;
  onDismiss: () => void;
}) {
  const expiresAt = Date.parse(intent.expiresAt);
  const [remaining, setRemaining] = useState(() => expiresAt - Date.now());
  const [busy, setBusy] = useState(false);
  const [closed, setClosed] = useState(false);
  const [error, setError] = useState("");
  const runningRef = useRef(false);
  const mountedRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    const timer = window.setTimeout(
      () => setRemaining(0),
      Math.max(0, expiresAt - Date.now()),
    );
    return () => {
      mountedRef.current = false;
      window.clearTimeout(timer);
    };
  }, [expiresAt]);

  const expired = !(remaining > 0);
  const validSource =
    intent.kind === "topic" || /^\d{15,25}$/.test(intent.canonicalVideoId);
  const run = async (confirm: boolean) => {
    if (runningRef.current) return;
    if (!(expiresAt > Date.now())) {
      setRemaining(0);
      if (!confirm) {
        setClosed(true);
        onDismiss();
      }
      return;
    }
    if (confirm && !validSource) return;
    runningRef.current = true;
    setBusy(true);
    setError("");
    try {
      if (confirm) {
        const result = await submit();
        if (!mountedRef.current) return;
        onAccepted(result);
      } else {
        await intent.cancel(intent.draftId);
        if (mountedRef.current) onDismiss();
      }
      if (mountedRef.current) setClosed(true);
    } catch (cause) {
      if (mountedRef.current)
        setError(customerVisibleErrorMessage(cause, "操作失败，请重试。"));
    } finally {
      runningRef.current = false;
      if (mountedRef.current) setBusy(false);
    }
  };

  if (closed) return null;
  return (
    <StudioDialog
      title={intent.kind === "reference" ? "确认参考作品拆解" : "确认专属选题"}
      onClose={() => void run(false)}
      canClose={!busy}
    >
      {intent.kind === "reference" ? (
        <>
          {validSource ? (
            <a
              href={`https://www.douyin.com/video/${intent.canonicalVideoId}`}
              target="_blank"
              rel="noreferrer"
            >
              {intent.title}
            </a>
          ) : (
            <Hint>参考作品来源不可用，请返回诊断报告重新选择。</Hint>
          )}
          <p>确认后按工作台拆解计费规则受理。</p>
        </>
      ) : (
        <DiagnosisTopicDetails brief={intent.brief} />
      )}
      {expired ? <Hint>创作草稿已过期，请返回诊断报告重新选择。</Hint> : null}
      {error ? <p role="alert">{error}</p> : null}
      <footer>
        <Button variant="quiet" disabled={busy} onClick={() => void run(false)}>
          取消
        </Button>
        <Button
          disabled={busy || expired || !validSource}
          onClick={() => void run(true)}
        >
          {intent.kind === "reference"
            ? "确认并提交拆解"
            : "确认并进入文案工坊"}
        </Button>
      </footer>
    </StudioDialog>
  );
}
