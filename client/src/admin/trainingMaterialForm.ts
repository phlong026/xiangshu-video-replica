/** 表单输入的标签串 → 数组：逗号/顿号/换行分隔，去除全部空白、去空、保序去重。 */
export function parseTagInput(raw: string): string[] {
  const seen: string[] = [];
  for (const piece of raw.split(/[,，、\n]/)) {
    const tag = piece.trim().replace(/\s+/g, "");
    if (tag && !seen.includes(tag)) seen.push(tag);
  }
  return seen;
}

export function trainingTagError(tags: string[]): string {
  if (!tags.length) return "请至少填写 1 个标签。";
  if (tags.length > 5) return "最多可填写 5 个标签。";
  for (const tag of tags) {
    if (Array.from(tag).length > 20) return "单个标签不超过 20 字。";
    // 对齐服务端的 Unicode 字母/数字/下划线/连字符与空格。
    if (!/^[\p{L}\p{N}_ -]+$/u.test(tag)) return "标签含不支持的字符。";
  }
  return "";
}

/** 跳转网址前端预检（与后端同口径）：只接受 http/https 完整地址，最长 2048。 */
export function trainingUrlError(raw: string): string {
  const url = raw.trim();
  if (!url) return "请填写跳转网址。";
  if (Array.from(url).length > 2048) return "跳转网址过长。";
  if (
    Array.from(url).some((ch) => {
      const code = ch.codePointAt(0) ?? 0;
      return code < 0x20 || code === 0x7f || ch.trim() === "";
    })
  )
    return "跳转网址不能包含空白或控制字符。";
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return "跳转网址必须以 http:// 或 https:// 开头。";
    }
    if (!parsed.hostname) return "跳转网址缺少域名。";
  } catch {
    return "跳转网址格式无效。";
  }
  return "";
}
