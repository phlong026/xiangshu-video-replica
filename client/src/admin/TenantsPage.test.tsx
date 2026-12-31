import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { adminRead, adminWrite } from "../api.admin";
import { TenantsPage } from "./TenantsPage";

vi.mock("../api.admin", () => ({
  adminRead: vi.fn(),
  adminWrite: vi.fn(),
  createIdempotencyKey: () => "retry-key",
}));
it("平台核单以分为单位，网络失败重试沿用原凭据", async () => {
  vi.mocked(adminRead).mockResolvedValue({
    tenants: [
      {
        id: "acme",
        slug: "alpha",
        name: "甲公司",
        admin_username: "admin",
        status: "ACTIVE",
        paid_fen: 1020,
        known_cost_fen: 0,
      },
    ],
    unassigned_count: 1,
    unassigned_credits: 60,
  });
  vi.mocked(adminWrite)
    .mockRejectedValueOnce(new Error("超时"))
    .mockResolvedValueOnce({ order_no: "order-1", credits: 50 });
  render(<TenantsPage />);
  expect(await screen.findByText(/冻结 60 积分/)).toBeInTheDocument();
  fireEvent.click(screen.getByText("登记到账"));
  for (const [name, value] of [
    ["实收金额（元）", "512.25"],
    ["唯一核单凭据", "bank-test"],
    ["操作原因", "核对到账"],
  ]) {
    fireEvent.change(screen.getByLabelText(name), { target: { value } });
  }
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(screen.getByText("确认执行"));
  expect(await screen.findByText("超时")).toBeInTheDocument();
  fireEvent.click(screen.getByText("确认执行"));
  await waitFor(() => expect(adminWrite).toHaveBeenCalledTimes(2));
  expect(vi.mocked(adminWrite).mock.calls[0]).toEqual(
    vi.mocked(adminWrite).mock.calls[1],
  );
  expect(adminWrite).toHaveBeenCalledWith(
    "/api/control/platform/tenants/acme/recharge",
    { amount_fen: 51225, reference: "bank-test" },
    "核对到账",
    expect.any(String),
    "retry-key",
  );
  expect(await screen.findByText(/order-1/)).toBeVisible();
});
