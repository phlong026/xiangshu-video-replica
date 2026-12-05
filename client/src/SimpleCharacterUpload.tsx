import { useRef, useState } from "react";

import {
  CharacterSheetTaskError,
  type FirstFrameModel,
  type SimpleCharacterResult,
  uploadSimpleCharacter,
} from "./api";
import { DEFAULT_IMAGE_MODEL, ImageModelSelect } from "./ImageModelSelect";
import { StudioDialog } from "./studio/ui";

const MAX_UPLOAD_BYTES = 10 * 1024 * 1024;
// 浏览器给 BMP/TIFF/AVIF 的 MIME 常为空或非标准写法（如 image/x-ms-bmp），按扩展名兜底。
const TYPE_BY_EXTENSION: Record<string, string> = {
  png: "image/png",
  jpg: "image/jpeg",
  jpeg: "image/jpeg",
  jfif: "image/jpeg",
  webp: "image/webp",
  gif: "image/gif",
  bmp: "image/bmp",
  tif: "image/tiff",
  tiff: "image/tiff",
  avif: "image/avif",
};
const ALLOWED_TYPES = new Set(Object.values(TYPE_BY_EXTENSION));
const ACCEPT = [
  ...ALLOWED_TYPES,
  ...Object.keys(TYPE_BY_EXTENSION).map((extension) => `.${extension}`),
].join(",");
const FORMAT_LABEL = "PNG、JPEG、WebP、GIF、BMP、TIFF 或 AVIF";

function uploadableImage(file: File): File | null {
  if (ALLOWED_TYPES.has(file.type)) return file;
  const extension = file.name.split(".").pop()?.toLowerCase() ?? "";
  const type = TYPE_BY_EXTENSION[extension];
  if (!type) return null;
  // 服务端按表单里的 Content-Type 选择格式校验，所以换成标准 MIME 重新包装。
  return new File([file], file.name, {
    type,
    lastModified: file.lastModified,
  });
}

export function SimpleCharacterUpload({
  onCreated,
  onGenerationFailed,
  onGenerationProgress,
  onGenerationStarted,
  projectId = null,
  recoveryBlocked = false,
}: {
  onCreated: (
    result: SimpleCharacterResult,
    displayName: string,
    model: FirstFrameModel,
  ) => void;
  onGenerationFailed?: (message: string, recoveryRequired?: boolean) => void;
  onGenerationProgress?: (progress: number, stage: string) => void;
  onGenerationStarted?: (file: File, displayName: string) => void;
  projectId?: string | null;
  recoveryBlocked?: boolean;
}) {
  const [busy, setBusy] = useState(false);
  const [displayName, setDisplayName] = useState("");
  const [error, setError] = useState("");
  const [fileName, setFileName] = useState("");
  const [model, setModel] = useState<FirstFrameModel>(DEFAULT_IMAGE_MODEL);
  const [message, setMessage] = useState("");
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [authorization, setAuthorization] = useState<{
    file: File;
    name: string;
    model: FirstFrameModel;
  }>();
  const [authorizationAccepted, setAuthorizationAccepted] = useState(false);
  const submittingRef = useRef(false);
  const [recovery, setRecovery] = useState<{
    file: File;
    name: string;
    model: FirstFrameModel;
  }>();

  function pickFile(file: File | undefined) {
    setAuthorization(undefined);
    setAuthorizationAccepted(false);
    setError("");
    setMessage("");
    if (!file) {
      setFileName("");
      return;
    }
    if (!uploadableImage(file)) {
      setFileName("");
      setError(`仅支持 ${FORMAT_LABEL} 图片。`);
      return;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      setFileName("");
      setError("图片超过 10MB 限制。");
      return;
    }
    setFileName(file.name);
  }

  function submit() {
    const file = fileInputRef.current?.files?.[0];
    const name = displayName.trim();
    if (!file || !name) {
      setError("请选择图片并填写人物名称。");
      return;
    }
    const image = uploadableImage(file);
    if (!image || image.size > MAX_UPLOAD_BYTES) {
      setError(`请选择不超过 10MB 的 ${FORMAT_LABEL} 图片。`);
      return;
    }
    setAuthorizationAccepted(false);
    setAuthorization({ file: image, name, model });
  }

  async function confirmAndSubmit() {
    const submitted = recovery ?? authorization;
    if (
      !submitted ||
      (!recovery && !authorizationAccepted) ||
      submittingRef.current
    )
      return;
    const { file, name, model: submittedModel } = submitted;
    submittingRef.current = true;
    setAuthorization(undefined);
    setAuthorizationAccepted(false);
    setBusy(true);
    setError("");
    setMessage("");
    onGenerationStarted?.(file, name);
    let progress = 8;
    onGenerationProgress?.(progress, "正在上传授权图片");
    const progressTimer = window.setInterval(() => {
      progress = Math.min(
        92,
        progress + (progress < 56 ? 4 : progress < 78 ? 2 : 1),
      );
      const stage =
        progress < 28
          ? "正在上传授权图片"
          : progress < 58
            ? "正在分析人物特征"
            : "正在生成多视角拼合图";
      onGenerationProgress?.(progress, stage);
    }, 3_000);
    try {
      const result = await uploadSimpleCharacter(
        projectId,
        file,
        name,
        "",
        "2026-09-14-v1",
        submittedModel,
      );
      setRecovery(undefined);
      onGenerationProgress?.(100, "多视角拼合图已生成");
      setMessage(`人物“${name}”五视图拼合图已生成，可在下方预览与下载。`);
      setDisplayName("");
      setFileName("");
      if (fileInputRef.current) {
        fileInputRef.current.value = "";
      }
      onCreated(result, name, submittedModel);
    } catch (requestError) {
      const requestMessage =
        requestError instanceof Error
          ? requestError.message
          : "一键创建人物失败，请重试。";
      setError(requestMessage);
      const recoveryRequired =
        requestError instanceof CharacterSheetTaskError &&
        requestError.recoveryRequired;
      setRecovery(
        recoveryRequired ? { file, name, model: submittedModel } : undefined,
      );
      onGenerationFailed?.(requestMessage, recoveryRequired);
    } finally {
      window.clearInterval(progressTimer);
      setBusy(false);
      submittingRef.current = false;
    }
  }

  return (
    <section className="simple-character-upload" aria-label="一键上传人物">
      <div className="simple-character-upload__intro">
        <p className="simple-character-upload__title">
          上传人物图片，生成五视图拼合图
        </p>
        <p className="simple-character-upload__note">
          授权图片 PNG / JPEG / WebP / GIF / BMP / TIFF / AVIF，不超过 10MB
        </p>
        <p className="simple-character-upload__note">
          建议使用正面或微侧、双眼清楚、光线均匀的手机原相机照片。
        </p>
      </div>
      <div className="simple-character-upload-form">
        <label>
          人物名称
          <input
            disabled={busy || Boolean(recovery) || recoveryBlocked}
            onChange={(event) => setDisplayName(event.target.value)}
            placeholder="例如：荣哥"
            type="text"
            value={displayName}
          />
        </label>
        <div className="simple-character-upload__picker">
          <input
            accept={ACCEPT}
            aria-label="授权图片"
            hidden
            onChange={(event) => pickFile(event.target.files?.[0])}
            ref={fileInputRef}
            type="file"
          />
          <button
            className="secondary-button"
            disabled={busy || Boolean(recovery) || recoveryBlocked}
            onClick={() => fileInputRef.current?.click()}
            type="button"
          >
            选择图片
          </button>
          <span className="simple-character-upload__file">
            {fileName || "未选择图片"}
          </span>
        </div>
        <label htmlFor="simple-character-model">
          生成模式
          <ImageModelSelect
            ariaLabel="五视图生成模式"
            disabled={busy || Boolean(recovery) || recoveryBlocked}
            id="simple-character-model"
            onChange={setModel}
            value={model}
          />
        </label>
        <button
          className="simple-character-upload__submit"
          disabled={busy || (recoveryBlocked && !recovery)}
          onClick={recovery ? () => void confirmAndSubmit() : submit}
          type="button"
        >
          {busy
            ? "正在读取或生成拼合图…"
            : recovery
              ? "核对上次生成状态"
              : recoveryBlocked
                ? "请先核对未完成任务"
                : "一键生成五视图拼合图"}
        </button>
      </div>
      {error ? (
        <p className="settings-error" role="alert">
          {error}
        </p>
      ) : null}
      {message ? <p className="setup-success">{message}</p> : null}
      {authorization ? (
        <StudioDialog
          title="人物图像使用授权"
          onClose={() => setAuthorization(undefined)}
        >
          <p>
            即将上传：{authorization.file.name}，用于生成“{authorization.name}
            ”的人物多视图。
          </p>
          <p>
            请确认图片为本人照片，或已获得照片中人物及其他相关权利人的明确授权，且授权范围包含上传、AI
            图像处理和人物多视图生成。
          </p>
          <p>
            确认后，平台将上传该图片并提交至已配置的图像生成服务进行处理，保存生成结果及本次授权记录。此授权不代替数字人分身或声音克隆的单独授权。
          </p>
          <p>
            上传者应确保图片来源和授权真实、合法，不得上传未经授权的他人照片。因未经授权上传、虚假声明或超出授权范围使用图片造成的风险、侵权及纠纷，由上传责任人依法承担相应责任。
          </p>
          <label style={{ display: "flex", alignItems: "flex-start", gap: 8 }}>
            <input
              type="checkbox"
              style={{ width: "auto", flexShrink: 0, marginTop: 4 }}
              checked={authorizationAccepted}
              onChange={(event) =>
                setAuthorizationAccepted(event.target.checked)
              }
            />
            我已阅读并确认以上图像授权声明
          </label>
          <div className="dialog-actions">
            <button
              type="button"
              className="secondary-button"
              onClick={() => setAuthorization(undefined)}
            >
              取消上传
            </button>
            <button
              type="button"
              disabled={!authorizationAccepted}
              onClick={() => void confirmAndSubmit()}
            >
              确认授权并生成
            </button>
          </div>
        </StudioDialog>
      ) : null}
    </section>
  );
}
