import type { FirstFrameModel } from "./api";

export const DEFAULT_IMAGE_MODEL: FirstFrameModel = "gpt-image-2";

/** 服务端记录的模型是任意字符串（含历史占位值）；只认当前可选模式。 */
export function imageModelOrDefault(
  model: string | null | undefined,
): FirstFrameModel {
  return model === "gpt-image-2" || model === "nano-banana-pro-2k"
    ? model
    : DEFAULT_IMAGE_MODEL;
}

export function ImageModelSelect({
  ariaLabel,
  disabled = false,
  id,
  value,
  onChange,
}: {
  ariaLabel: string;
  disabled?: boolean;
  id: string;
  value: FirstFrameModel;
  onChange: (model: FirstFrameModel) => void;
}) {
  return (
    <select
      aria-label={ariaLabel}
      disabled={disabled}
      id={id}
      onChange={(event) => onChange(event.target.value as FirstFrameModel)}
      value={value}
    >
      <option value="gpt-image-2">标准图像（默认）</option>
      <option value="nano-banana-pro-2k">高清图像</option>
    </select>
  );
}
