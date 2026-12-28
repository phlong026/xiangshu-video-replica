import { useLayoutEffect, useMemo, useRef, useState } from "react";
import { getAssetDownloadUrl } from "../api";
import { useStudio } from "./context";

type PreviewOptions = {
  projectId?: string;
  // 源视频总是重签，候选图只在重试时重签，首帧和弹窗沿用接口默认缓存。
  mode?: "source" | "candidate";
  enabled?: boolean;
  onResolved?: (url: string) => void;
};

export function useAssetPreview(
  assetId: string | undefined,
  { projectId, mode, enabled = true, onResolved }: PreviewOptions,
) {
  const { user } = useStudio();
  const scope = useMemo(
    () => ({ accountId: user.id, projectId, assetId, mode }),
    [user.id, projectId, assetId, mode],
  );
  const [retry, setRetry] = useState<{
    scope: typeof scope;
    attempt: number;
  }>();
  const attempt = retry?.scope === scope ? retry.attempt : 0;
  const request = useMemo(() => ({ scope, attempt }), [scope, attempt]);
  const [result, setResult] = useState<{
    request: typeof request;
    url?: string;
    loaded?: boolean;
    failed?: boolean;
    cause?: unknown;
  }>();
  const current = result?.request === request ? result : undefined;
  const active = Boolean(assetId && (enabled || attempt));
  const callback = useRef(onResolved);
  useLayoutEffect(() => {
    callback.current = onResolved;
  }, [onResolved]);
  // 严格模式重放同一次请求时复用 Promise。切换账号、项目或素材即使再切回，也要隔离旧响应。
  const pending = useRef<{
    request: typeof request;
    promise: ReturnType<typeof getAssetDownloadUrl>;
  }>(undefined);
  useLayoutEffect(() => {
    if (!active || !assetId) return;
    let valid = true;
    const promise =
      pending.current?.request === request
        ? pending.current.promise
        : mode
          ? getAssetDownloadUrl(assetId, {
              fresh: mode === "source" || attempt > 0,
            })
          : getAssetDownloadUrl(assetId);
    pending.current = { request, promise };
    void promise
      .then(({ url }) => {
        if (!valid) return;
        callback.current?.(url);
        setResult({ request, url });
      })
      .catch((cause: unknown) => {
        if (valid) setResult({ request, failed: true, cause });
      });
    return () => {
      valid = false;
    };
  }, [active, assetId, mode, attempt, request]);

  return {
    url: current?.url,
    loading: active && !current,
    failed: current?.failed,
    cause: current?.cause,
    loaded: current?.loaded,
    retry: () => setRetry({ scope, attempt: attempt + 1 }),
    onLoad: () => {
      if (current?.url) setResult({ ...current, loaded: true });
    },
    onError: () => setResult({ request, failed: true }),
  };
}
