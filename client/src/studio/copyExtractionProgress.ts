import { useSyncExternalStore } from "react";

// 每个工作台独立持有任务。横幅和防重复提交共用同一份快照。
export function createCopyExtractionProgress() {
  const listeners = new Set<() => void>();
  let snapshot:
    | { active: false }
    | { active: true; startedAt: number; detail: string; task: object } = {
    active: false,
  };
  const publish = (next: typeof snapshot) => {
    snapshot = next;
    for (const listener of listeners) listener();
  };

  return {
    getSnapshot: () => snapshot,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    reset: () => publish({ active: false }),
    begin(detail: string) {
      const task = {};
      publish({ active: true, startedAt: Date.now(), detail, task });
      return {
        isCurrent: () => snapshot.active && snapshot.task === task,
        update(next: string) {
          if (
            snapshot.active &&
            snapshot.task === task &&
            snapshot.detail !== next
          )
            publish({ ...snapshot, detail: next });
        },
        finish() {
          if (!snapshot.active || snapshot.task !== task) return false;
          publish({ active: false });
          return true;
        },
      };
    },
  };
}

export type CopyExtractionProgress = Pick<
  ReturnType<typeof createCopyExtractionProgress>,
  "subscribe" | "getSnapshot"
>;

// 独立渲染文案页时没有工作台任务。
const inactive = { active: false } as const;
const idle = {
  subscribe: () => () => {},
  getSnapshot: () => inactive,
};

export const useCopyExtractionProgress = (
  progress: CopyExtractionProgress = idle,
) => {
  const snapshot = useSyncExternalStore(
    progress.subscribe,
    progress.getSnapshot,
  );
  return snapshot.active ? snapshot : undefined;
};
