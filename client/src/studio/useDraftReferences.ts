import { useMemo } from "react";
import type { IndependentCapabilities } from "../api";
import { useStudio } from "./context";
import { validateReferences } from "./state";
import type { StudioData } from "./types";

export function draftReferences(
  ids: string[],
  { assets, materials }: Pick<StudioData, "assets" | "materials">,
  capabilities?: IndependentCapabilities,
) {
  return validateReferences(
    ids,
    assets,
    {
      maxReferenceImages: capabilities?.max_reference_images,
      maxReferenceVideos: capabilities?.max_reference_videos,
      maxReferenceAudios: capabilities?.max_reference_audios,
    },
    materials,
  );
}

// 编辑提示词不改变素材授权。提交时仍用最新草稿单独校验。
export function useDraftReferences() {
  const { state, data, videoCapabilities } = useStudio();
  const { referenceIds } = state.draft;
  const { assets, materials } = data;
  return useMemo(
    () =>
      draftReferences(referenceIds, { assets, materials }, videoCapabilities),
    [referenceIds, assets, materials, videoCapabilities],
  );
}
