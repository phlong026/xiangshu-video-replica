import { createHash } from "node:crypto";
import { expect, it } from "vitest";
import type { AuditLogItem } from "../api.admin";
import {
  AUDIT_EVENT_LABELS,
  AUDIT_GROUP_MEMBERS,
  auditEventLabel,
  auditGroupLabel,
  BILLING_SERVICE_NAMES,
} from "./auditVocabulary";

it("审计下拉顺序、各组成员及科目文案与迁移前的完整词典一致", () => {
  // 按展示顺序锁定完整基线，避免在测试里维护第二份词典。
  const digest = (value: unknown) =>
    createHash("sha256").update(JSON.stringify(value)).digest("hex");
  expect(digest(Object.entries(AUDIT_EVENT_LABELS))).toBe(
    "8f9773e2f88f56bbcb22d25621e33018fb7e52dd3c76bf062045874ebd671584",
  );
  expect(
    digest(
      Object.entries(AUDIT_GROUP_MEMBERS).map(([group, members]) => [
        group,
        [...members],
      ]),
    ),
  ).toBe("3e5a2e489dc65bdeea4a1843e6c6d9bac158281e103cd778c614ea428a8ff929");
  expect(digest(BILLING_SERVICE_NAMES)).toBe(
    "5116a8c6fcfd52099acc95850308aea19f3b7b0cd323aa6861ec774fc13b6498",
  );
});

it("服务端标签优先，空事件名保留，空分组名按历史归属回退", () => {
  const item = {
    event_type: "control.reconciliation.read",
    event_label: "查看对账结果",
    event_group_label: "资金",
  } as AuditLogItem;
  expect(auditEventLabel(item)).toBe("查看对账结果");
  expect(auditGroupLabel(item)).toBe("资金");
  expect(auditEventLabel({ ...item, event_label: "" })).toBe("");
  expect(auditGroupLabel({ ...item, event_group_label: "" })).toBe("系统配置");
});

it("历史操作、双组归属、停用科目和未知事件仍按原口径显示", () => {
  const item = (event_type: string) => ({ event_type }) as AuditLogItem;
  expect(auditEventLabel(item("training_material.delete"))).toBe(
    "删除培训素材",
  );
  expect(auditEventLabel(item("pan123_direct_link.failed"))).toBe(
    "开通素材直链空间失败",
  );
  expect(AUDIT_GROUP_MEMBERS.pricing.has("customer_package.grant")).toBe(true);
  expect(auditGroupLabel(item("customer_package.grant"))).toBe("资金");
  expect(BILLING_SERVICE_NAMES.viral_copy).toBe("爆款视频文案（已停用）");
  expect(BILLING_SERVICE_NAMES.video_768p_long).toBeUndefined();
  for (const event of [
    "announcement.create",
    "refund.execution.mark",
    "unknown",
  ]) {
    expect(auditEventLabel(item(event))).toBe("未映射操作（待核对）");
    expect(auditGroupLabel(item(event))).toBe("待核对");
  }
});
