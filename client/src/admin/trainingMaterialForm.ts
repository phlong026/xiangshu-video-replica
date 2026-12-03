/** 表单输入的标签串 → 数组：逗号/顿号/换行分隔，strip、去空、保序去重。 */
export function parseTagInput(raw: string): string[] {
  const seen: string[] = [];
  for (const piece of raw.split(/[,，、\n]/)) {
    const tag = piece.trim().replace(/\s+/g, " ");
    if (tag && !seen.includes(tag)) seen.push(tag);
  }
  return seen;
}

export function trainingTagError(tags: string[]): string {
  if (!tags.length) return "请至少填写 1 个标签。";
  if (tags.length > 5) return "最多可填写 5 个标签。";
  for (const tag of tags) {
    if (Array.from(tag).length > 20) return "单个标签不超过 20 字。";
    // 对齐服务端的 Unicode 字母、数字、下划线、连字符与空格。
    if (!/^[\p{L}\p{N}_ -]+$/u.test(tag)) return "标签含不支持的字符。";
  }
  return "";
}

// 浏览器文件选择和拖放共用服务端认可的后缀与 MIME 配对。
const formats: Record<string, string> = {
  mp4: "video/mp4",
  mov: "video/quicktime",
  webm: "video/webm",
  mp3: "audio/mpeg",
  m4a: "audio/mp4",
  wav: "audio/wav",
  jpg: "image/jpeg",
  jpeg: "image/jpeg",
  png: "image/png",
  gif: "image/gif",
  webp: "image/webp",
  pdf: "application/pdf",
  doc: "application/msword",
  docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  xls: "application/vnd.ms-excel",
  xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  ppt: "application/vnd.ms-powerpoint",
  pptx: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
};
export const acceptedTrainingFiles = Object.keys(formats)
  .map((ext) => `.${ext}`)
  .join(",");

export function trainingFileError(file: File): string {
  const extension = file.name.split(".").pop()?.toLowerCase();
  if (
    !file.name.includes(".") ||
    !extension ||
    formats[extension] !== file.type
  ) {
    return "仅支持视频、音频、图片和文档，请检查文件格式和后缀。";
  }
  if (file.size === 0) return "文件为空，请重新选择。";
  if (file.size > 2 * 1024 ** 3) return "文件超过 2 GiB 上限。";
  return "";
}

export function trainingFileSize(bytes: number): string {
  if (bytes >= 1024 ** 3) return `${+(bytes / 1024 ** 3).toFixed(2)} GiB`;
  if (bytes >= 1024 ** 2) return `${+(bytes / 1024 ** 2).toFixed(1)} MiB`;
  if (bytes >= 1024) return `${+(bytes / 1024).toFixed(1)} KiB`;
  return `${bytes} B`;
}
