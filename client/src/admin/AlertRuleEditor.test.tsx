import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import * as api from "../api.admin";
import { AlertDeliveryStatus } from "./AlertDeliveryStatus";
import { AlertRuleEditor } from "./AlertRuleEditor";

vi.mock("../api.admin", () => ({ adminRead: vi.fn() }));
beforeEach(() => vi.clearAllMocks());

it("edits category routes and independent code thresholds without changing recipients", () => {
  const policies = vi.fn();
  const rules = vi.fn();
  render(
    <AlertRuleEditor
      candidates={[]}
      policies={[]}
      rules={[
        {
          record_type: "VIDEO",
          error_code: "X",
          threshold_percent: 20,
          min_sample_size: 10,
        },
      ]}
      onPolicies={policies}
      onRules={rules}
    />,
  );
  fireEvent.change(screen.getByLabelText("高敏操作数量阈值"), {
    target: { value: "3" },
  });
  const changed = policies.mock.calls[0][0];
  expect(
    changed.find(
      (p: api.AlertNotificationPolicy) => p.key === "sensitive_events",
    ).threshold_count,
  ).toBe(3);
  expect(
    changed.every(
      (p: api.AlertNotificationPolicy) => p.recipient_user_id === null,
    ),
  ).toBe(true);
  fireEvent.change(screen.getByLabelText("采集预算80%通知通道"), {
    target: { value: "" },
  });
  expect(
    policies.mock.calls[1][0].find(
      (p: api.AlertNotificationPolicy) => p.key === "collection_budget",
    ).channel,
  ).toBeNull();
  fireEvent.change(screen.getByLabelText("规则1失败率（%）"), {
    target: { value: "25" },
  });
  expect(rules).toHaveBeenCalledWith([
    {
      record_type: "VIDEO",
      error_code: "X",
      threshold_percent: 25,
      min_sample_size: 10,
    },
  ]);
});

it("保存时保留本编辑器不认识的告警类别，不把它们从策略数组里抹掉", () => {
  // 策略数组整体覆盖提交：更新的服务端写入的类别要原样带回去（评审 F11）。
  const policies = vi.fn();
  const future = {
    key: "some_future_alert",
    enabled: false,
    threshold_count: 3,
    window_minutes: 60,
    channel: "email",
    recipient_user_id: "oncall",
  };
  render(
    <AlertRuleEditor
      candidates={[]}
      policies={[future] as unknown as api.AlertNotificationPolicy[]}
      onPolicies={policies}
      onRules={vi.fn()}
    />,
  );
  fireEvent.change(screen.getByLabelText("高敏操作数量阈值"), {
    target: { value: "3" },
  });
  const changed = policies.mock.calls[0][0];
  expect(
    changed.find(
      (p: api.AlertNotificationPolicy) => String(p.key) === "some_future_alert",
    ),
  ).toEqual(future);
  expect(changed).toHaveLength(10);
});

it("lets the on-call pause or reroute the balance alert without a count threshold", () => {
  const policies = vi.fn();
  render(
    <AlertRuleEditor
      candidates={[]}
      policies={[]}
      onPolicies={policies}
      onRules={vi.fn()}
    />,
  );
  // 出现一次就该报：不提供数量阈值，免得值守以为要凑样本才会通知。
  expect(screen.queryByLabelText("余额不足数量阈值")).not.toBeInTheDocument();
  fireEvent.click(screen.getByLabelText("余额不足启用"));
  const balance = policies.mock.calls[0][0].find(
    (p: api.AlertNotificationPolicy) => p.key === "provider_balance_error",
  );
  expect(balance).toMatchObject({
    enabled: false,
    threshold_count: 1,
    window_minutes: 60,
  });
  fireEvent.change(screen.getByLabelText("余额不足通知通道"), {
    target: { value: "" },
  });
  expect(
    policies.mock.calls[1][0].find(
      (p: api.AlertNotificationPolicy) => p.key === "provider_balance_error",
    ).channel,
  ).toBeNull();
});

it("首帧两类告警可配置：结构性否决默认 4 张起报可改，等选首帧超时一条即报", () => {
  const policies = vi.fn();
  render(
    <AlertRuleEditor
      candidates={[]}
      policies={[]}
      onPolicies={policies}
      onRules={vi.fn()}
    />,
  );
  fireEvent.change(screen.getByLabelText("首帧结构性否决数量阈值"), {
    target: { value: "6" },
  });
  const quality = policies.mock.calls[0][0].find(
    (p: api.AlertNotificationPolicy) =>
      p.key === "first_frame_quality_rejection",
  );
  expect(quality).toMatchObject({
    threshold_count: 6,
    window_minutes: 1440,
  });
  // 等客户选首帧超过时限的任务一条就要人跟：不提供数量阈值。
  expect(
    screen.queryByLabelText("等选首帧超时数量阈值"),
  ).not.toBeInTheDocument();
  fireEvent.click(screen.getByLabelText("等选首帧超时启用"));
  expect(
    policies.mock.calls[1][0].find(
      (p: api.AlertNotificationPolicy) =>
        p.key === "first_frame_choice_pending",
    ),
  ).toMatchObject({ enabled: false, threshold_count: 1 });
});

it("shows audit readers static configuration without edit controls", () => {
  render(
    <AlertRuleEditor
      readOnly
      candidates={[]}
      onPolicies={vi.fn()}
      onRules={vi.fn()}
    />,
  );
  expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
  expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
});

it("shows missing configuration and failed delivery; refresh only reads metadata", async () => {
  vi.mocked(api.adminRead).mockResolvedValue({
    configuration: [
      {
        key: "collection_budget",
        enabled: true,
        channel_configured: false,
        recipient_configured: false,
        recipient_display_name: null,
      },
    ],
    items: [
      {
        id: "fake",
        alert_key: "sensitive_events",
        state: "FAILED",
        attempts: 2,
        last_error: "EMAIL_DELIVERY_FAILED",
        recipient_display_name: "合成管理人",
      },
    ],
  });
  render(<AlertDeliveryStatus />);
  expect(await screen.findByText(/发送失败，后台将重试/)).toBeInTheDocument();
  expect(screen.getByText(/采集预算80%.*待配置/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "刷新通知状态" }));
  await waitFor(() => expect(api.adminRead).toHaveBeenCalledTimes(2));
  expect(api.adminRead).toHaveBeenLastCalledWith(
    "/api/control/alerts/deliveries",
    "读取通知状态失败",
  );
});
