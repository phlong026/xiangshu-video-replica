import {
  type FormEvent,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { createIdempotencyKey, uploadTrainingMaterial } from "../api.admin";
import {
  acceptedTrainingFiles,
  parseTagInput,
  trainingFileError,
  trainingFileSize,
  trainingTagError,
} from "./trainingMaterialForm";

function titleFromFile(file: File | null) {
  return file?.name.replace(/\.[^.]+$/, "").slice(0, 120) ?? "";
}

export function TrainingMaterialUploadDialog({
  tagOptions,
  onClose,
  onUploaded,
}: {
  tagOptions: string[];
  onClose: () => void;
  onUploaded: (title: string, visible: boolean) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  const chooseButton = useRef<HTMLButtonElement>(null);
  const progressRegion = useRef<HTMLDivElement>(null);
  const uploadKeys = useRef(new WeakMap<File, Map<string, string>>());
  const inFlight = useRef(false);
  const [file, setFile] = useState<File | null>(null);
  const [title, setTitle] = useState("");
  const [tagsInput, setTagsInput] = useState("");
  const [description, setDescription] = useState("");
  const [sortOrder, setSortOrder] = useState("0");
  const [reason, setReason] = useState("");
  const [visible, setVisible] = useState(true);
  const [dragging, setDragging] = useState(false);
  const [submitted, setSubmitted] = useState(false);
  const [dropError, setDropError] = useState("");
  const [uploadError, setUploadError] = useState("");
  const [percent, setPercent] = useState<number | null>(null);
  const busy = percent !== null;
  const tags = parseTagInput(tagsInput);
  const fileError =
    dropError ||
    (file ? trainingFileError(file) : submitted ? "请先选择一个文件。" : "");
  const tagError = trainingTagError(tags);
  const weight = Number(sortOrder);
  const orderError = !Number.isInteger(weight)
    ? "排序权重必须为整数。"
    : weight < -2147483648 || weight > 2147483647
      ? "排序权重超出可保存的范围。"
      : "";

  useLayoutEffect(() => {
    const el = dialog.current;
    if (!el) return;
    const opener = document.activeElement;
    if (typeof el.showModal === "function") el.showModal();
    else el.setAttribute("open", "");
    chooseButton.current?.focus();
    return () => {
      el.close?.();
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus();
    };
  }, []);

  useLayoutEffect(() => {
    // 初次选择后拖放按钮被文件行替换，让键盘焦点留在这一行。
    if (file) chooseButton.current?.focus();
  }, [file]);

  useEffect(() => {
    if (!busy) return;
    progressRegion.current?.focus();
    const warn = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [busy]);

  function selectFile(next: File | null) {
    if (inFlight.current) return;
    if (!title.trim() || title === titleFromFile(file))
      setTitle(titleFromFile(next));
    setFile(next);
    setDragging(false);
    setDropError("");
    setUploadError("");
    if (picker.current) picker.current.value = "";
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (inFlight.current) return;
    setSubmitted(true);
    const form = event.currentTarget;
    if (!file || fileError) {
      chooseButton.current?.focus();
      return;
    }
    const field = [
      [!title.trim(), "title"],
      [tagError, "tags"],
      [orderError, "sortOrder"],
      [!reason.trim(), "reason"],
    ].find(([problem]) => problem)?.[1];
    if (field) {
      const input = form.querySelector<HTMLInputElement>(`[name="${field}"]`);
      const details = input?.closest("details");
      if (details) details.open = true;
      input?.focus();
      return;
    }
    const data = {
      title: title.trim(),
      tags,
      description: description.trim(),
      sortOrder: weight,
      visible,
      reason: reason.trim(),
    };
    const fields = JSON.stringify(data);
    // 服务端可能已保存但应答丢失。恢复到试过的提交内容时，要重放对应请求。
    let fileKeys = uploadKeys.current.get(file);
    if (!fileKeys) {
      fileKeys = new Map();
      uploadKeys.current.set(file, fileKeys);
    }
    const idempotencyKey = fileKeys.get(fields) ?? createIdempotencyKey();
    fileKeys.set(fields, idempotencyKey);
    inFlight.current = true;
    setUploadError("");
    setPercent(0);
    try {
      await uploadTrainingMaterial({
        ...data,
        file,
        idempotencyKey,
        onProgress: setPercent,
      });
    } catch (cause) {
      setUploadError(
        cause instanceof Error ? cause.message : "上传失败，请重试。",
      );
      setPercent(null);
      return;
    } finally {
      inFlight.current = false;
    }
    onUploaded(data.title, visible);
  }

  const extension = file?.name.split(".").pop()?.toUpperCase();
  const cta = uploadError ? "重新上传" : visible ? "上传并上架" : "上传为草稿";
  return (
    <dialog
      ref={dialog}
      aria-labelledby="tm-upload-heading"
      className="tm-upload"
      onCancel={(event) => {
        event.preventDefault();
        if (!inFlight.current) onClose();
      }}
      onKeyDown={(event) => {
        if (event.key === "Escape" && event.nativeEvent.isComposing)
          event.preventDefault();
      }}
      onClick={(event) => {
        if (event.target === event.currentTarget && !inFlight.current)
          onClose();
      }}
    >
      <form noValidate onSubmit={submit} onChange={() => setUploadError("")}>
        <header className="tm-upload__header">
          <h2 id="tm-upload-heading">上传培训素材</h2>
          <button
            className="tm-upload__close"
            type="button"
            aria-label="关闭"
            disabled={busy}
            onClick={onClose}
          >
            ×
          </button>
        </header>
        <div className="tm-upload__body">
          <fieldset
            className="tm-upload__file"
            disabled={busy}
            data-dragging={dragging}
            onDragOver={(event) => {
              event.preventDefault();
              if (!busy) setDragging(true);
            }}
            onDragLeave={(event) => {
              if (
                !event.currentTarget.contains(
                  event.relatedTarget instanceof Node
                    ? event.relatedTarget
                    : null,
                )
              )
                setDragging(false);
            }}
            onDrop={(event) => {
              event.preventDefault();
              setDragging(false);
              if (busy) return;
              const files = event.dataTransfer.files;
              if (files.length === 1) selectFile(files[0]);
              else if (files.length > 1) {
                selectFile(null);
                setDropError("每次可上传一个文件，请重新选择。");
              }
            }}
          >
            <legend className="tm-upload__sr">素材文件</legend>
            <input
              type="file"
              hidden
              aria-label="选择文件"
              ref={picker}
              accept={acceptedTrainingFiles}
              disabled={busy}
              onChange={(event) => {
                const next = event.currentTarget.files?.[0];
                if (next) selectFile(next);
              }}
            />
            {file ? (
              <div className="tm-upload__selected">
                <span className="tm-upload__file-icon" aria-hidden="true">
                  {extension}
                </span>
                <div className="tm-upload__file-info">
                  <strong title={file.name}>{file.name}</strong>
                  <span>
                    {trainingFileSize(file.size)}
                    {!fileError && !busy && (
                      <span className="tm-upload__verified">
                        {" "}
                        · 文件校验通过
                      </span>
                    )}
                  </span>
                </div>
                {!busy && (
                  <button
                    className="tm-upload__change"
                    ref={chooseButton}
                    type="button"
                    onClick={() => picker.current?.click()}
                  >
                    更换文件
                  </button>
                )}
              </div>
            ) : (
              <button
                type="button"
                ref={chooseButton}
                className="tm-upload__drop"
                onClick={() => picker.current?.click()}
              >
                <span className="tm-upload__upload-mark" aria-hidden="true">
                  <svg
                    aria-hidden="true"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.65"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  >
                    <path d="M12 15V3m-5 5 5-5 5 5M4 15v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4" />
                  </svg>
                </span>
                <strong>
                  拖拽文件到这里，或<span>选择文件</span>
                </strong>
                <small>视频、音频、图片或文档 · 单个文件最大 2 GiB</small>
              </button>
            )}
          </fieldset>
          {fileError && (
            <p className="tm-upload__error" role="alert">
              {fileError}
            </p>
          )}
          {busy ? (
            <div
              className="tm-upload__transfer"
              ref={progressRegion}
              tabIndex={-1}
            >
              <div className="tm-upload__meter-label">
                <strong role="status">
                  {percent === 100 ? "正在保存素材" : "正在上传"}
                </strong>
                <span>{percent}%</span>
              </div>
              <progress aria-label="上传进度" value={percent} max={100} />
              <p>
                {percent === 100
                  ? "文件已传完，保存完成后会自动关闭此窗口。"
                  : "请保持此页面打开，直到上传完成。"}
              </p>
              <dl>
                <div>
                  <dt>素材标题</dt>
                  <dd>{title}</dd>
                </div>
                <div>
                  <dt>发布方式</dt>
                  <dd>{visible ? "立即上架" : "保存为草稿"}</dd>
                </div>
              </dl>
            </div>
          ) : (
            <>
              <div className="tm-upload__pair">
                <div className="tm-upload__field">
                  <label htmlFor="tm-title">标题</label>
                  <input
                    id="tm-title"
                    name="title"
                    required
                    maxLength={120}
                    value={title}
                    placeholder="选择文件后自动填写"
                    onChange={(e) => setTitle(e.target.value)}
                    aria-invalid={submitted && !title.trim()}
                    aria-describedby={
                      submitted && !title.trim() ? "tm-title-error" : undefined
                    }
                  />
                  {submitted && !title.trim() && (
                    <small id="tm-title-error" className="tm-upload__error">
                      请填写素材标题。
                    </small>
                  )}
                </div>
                <div className="tm-upload__field">
                  <label htmlFor="tm-tags">标签</label>
                  <input
                    id="tm-tags"
                    name="tags"
                    required
                    list={tagOptions.length ? "tm-tag-options" : undefined}
                    value={tagsInput}
                    onChange={(e) => setTagsInput(e.target.value)}
                    placeholder="如：入门教程、剪辑"
                    aria-describedby="tm-tags-hint"
                    aria-invalid={submitted && !!tagError}
                  />
                  <datalist id="tm-tag-options">
                    {tagOptions.map((tag) => (
                      <option key={tag} value={tag} />
                    ))}
                  </datalist>
                  <small
                    id="tm-tags-hint"
                    className={
                      submitted && tagError ? "tm-upload__error" : undefined
                    }
                  >
                    {submitted && tagError
                      ? tagError
                      : "1–5 个标签，用逗号或顿号分隔"}
                  </small>
                </div>
              </div>
              <details className="tm-upload__more">
                <summary>
                  说明与排序<span>选填</span>
                </summary>
                <div className="tm-upload__optional">
                  <div className="tm-upload__field">
                    <label htmlFor="tm-desc">说明</label>
                    <textarea
                      id="tm-desc"
                      rows={2}
                      maxLength={1000}
                      value={description}
                      placeholder="向客户介绍这份素材"
                      onChange={(e) => setDescription(e.target.value)}
                    />
                  </div>
                  <div className="tm-upload__field">
                    <label htmlFor="tm-order">排序权重</label>
                    <input
                      id="tm-order"
                      name="sortOrder"
                      aria-invalid={submitted && !!orderError}
                      type="number"
                      step="1"
                      value={sortOrder}
                      onChange={(e) => setSortOrder(e.target.value)}
                      aria-describedby="tm-order-hint"
                    />
                    <small
                      id="tm-order-hint"
                      className={
                        submitted && orderError ? "tm-upload__error" : undefined
                      }
                    >
                      {submitted && orderError ? orderError : "数字越大越靠前"}
                    </small>
                  </div>
                </div>
              </details>
              <label className="tm-upload__visibility">
                <span>
                  <strong>立即上架</strong>
                  <small id="tm-visibility-note">
                    {visible
                      ? "上传完成后，客户可预览和下载"
                      : "素材将保存为草稿，仅管理员可见"}
                  </small>
                </span>
                <input
                  type="checkbox"
                  aria-label="立即上架"
                  aria-describedby="tm-visibility-note"
                  checked={visible}
                  onChange={(e) => setVisible(e.target.checked)}
                />
              </label>
              <div className="tm-upload__field">
                <label htmlFor="tm-reason">操作原因</label>
                <input
                  id="tm-reason"
                  name="reason"
                  required
                  value={reason}
                  placeholder="如：更新十二月培训课程"
                  onChange={(e) => setReason(e.target.value)}
                  aria-invalid={submitted && !reason.trim()}
                  aria-describedby={
                    submitted && !reason.trim() ? "tm-reason-error" : undefined
                  }
                />
                {submitted && !reason.trim() && (
                  <small id="tm-reason-error" className="tm-upload__error">
                    请填写操作原因。
                  </small>
                )}
              </div>
            </>
          )}
          {uploadError && (
            <p role="alert" className="tm-upload__failure">
              <strong>上传失败</strong>
              {uploadError}
            </p>
          )}
        </div>
        <footer className="tm-upload__footer">
          <button type="button" disabled={busy} onClick={onClose}>
            取消
          </button>
          <button type="submit" disabled={busy}>
            {busy ? "处理中…" : cta}
          </button>
        </footer>
      </form>
    </dialog>
  );
}
