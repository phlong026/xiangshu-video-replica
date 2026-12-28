import type { AuditLogItem } from "../api.admin";
import { audit } from "../generated/audit";

// 这些事件由服务端返回展示名，历史下拉和本地回退只覆盖原有选项。
const serverOnlyEvents = new Set([
  "announcement.create",
  "announcement.update",
  "announcement.delete",
  "publish.stats.toggle",
  "publish.stats.sync",
  "support_ticket.create",
  "support_ticket.update",
  "refund.execution.mark",
]);

export const AUDIT_EVENT_LABELS: Record<string, string> = {};
for (const [event, label] of Object.entries(audit.eventLabels)) {
  if (serverOnlyEvents.has(event)) continue;
  // 历史记录仍有培训素材和直链操作，下拉顺序沿用导出操作之前的位置。
  if (event === "control.export") {
    Object.assign(AUDIT_EVENT_LABELS, {
      "training_material.create": "上传培训素材",
      "training_material.update": "修改培训素材",
      "training_material.delete": "删除培训素材",
      "pan123_direct_link.ok": "开通素材直链空间",
      "pan123_direct_link.failed": "开通素材直链空间失败",
    });
  }
  AUDIT_EVENT_LABELS[event] = label;
}

const groupLabels: Record<string, string> = audit.groupLabels;
export const AUDIT_GROUP_MEMBERS: Record<string, ReadonlySet<string>> = {};
for (const [group, events] of Object.entries(audit.eventGroups)) {
  const members = new Set(
    events.filter((event) => !serverOnlyEvents.has(event)),
  );
  // 服务端对账归资金，缺少分组标签的历史行仍按系统配置显示。
  if (group === "funds") members.delete("control.reconciliation.read");
  if (group === "system") members.add("control.reconciliation.read");
  AUDIT_GROUP_MEMBERS[group] = members;
}

// 这三个科目沿用审计页的通用配置项回退。
const serverOnlyServices = new Set([
  "video_768p_long",
  "rewrite_gemini",
  "account_diagnosis",
]);
export const BILLING_SERVICE_NAMES: Record<string, string> = Object.fromEntries(
  Object.entries(audit.serviceNames).filter(
    ([key]) => !serverOnlyServices.has(key),
  ),
);
// 共享文案缓存已退役，历史账单保留停用标识。
BILLING_SERVICE_NAMES.viral_copy += "（已停用）";

export function auditEventLabel(item: AuditLogItem): string {
  return (
    item.event_label ??
    AUDIT_EVENT_LABELS[item.event_type] ??
    "未映射操作（待核对）"
  );
}
export function auditGroupLabel(item: AuditLogItem): string {
  if (item.event_group_label) return item.event_group_label;
  const group = Object.entries(AUDIT_GROUP_MEMBERS).find(([, events]) =>
    events.has(item.event_type),
  )?.[0];
  return group ? groupLabels[group] : "待核对";
}
