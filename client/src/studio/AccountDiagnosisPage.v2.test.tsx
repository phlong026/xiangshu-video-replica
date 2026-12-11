import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  user: { id: "synthetic-user-a", role: "customer" },
  quote: vi.fn(),
  history: vi.fn(),
  submit: vi.fn(),
  lookup: vi.fn(),
  task: vi.fn(),
  report: vi.fn(),
  evidence: vi.fn(),
  png: vi.fn(),
}));
vi.mock("./context", () => ({
  useStudio: () => ({
    user: mocks.user,
    review: false,
    state: {},
    notify: vi.fn(),
    navigate: vi.fn(),
  }),
}));
vi.mock("../customer/CustomerRechargeDialog", () => ({
  CustomerRechargeDialog: () => null,
}));
vi.mock("../api", () => ({
  SESSION_EXPIRED_EVENT: "test-session-expired",
  CUSTOMER_SESSION_EXPIRED_EVENT: "test-customer-expired",
  CUSTOMER_SESSION_REPLACED_EVENT: "test-customer-replaced",
  CUSTOMER_SESSION_REVOKED_EVENT: "test-customer-revoked",
  getAccountDiagnosisEntryAvailability: mocks.quote,
  listAccountDiagnoses: mocks.history,
  createAccountDiagnosisV2Task: mocks.submit,
  lookupAccountDiagnosisV2Task: mocks.lookup,
  getAccountDiagnosisV2Task: mocks.task,
  getAccountDiagnosisV2Report: mocks.report,
  getAccountDiagnosisV2Evidence: mocks.evidence,
  getAccountDiagnosisV2EvidencePng: mocks.png,
  createAccountDiagnosis: vi.fn(),
  getAccountDiagnosis: vi.fn(),
  cancelDiagnosisCreationDraft: vi.fn(),
  confirmDiagnosisTopic: vi.fn(),
  prepareDiagnosisCreationDraft: vi.fn(),
}));

import { AccountDiagnosisPage } from "./AccountDiagnosisPage";

const storageKey = "account-diagnosis-v2:synthetic-user-a:customer:false:false";
const task = {
  taskId: "task-a",
  reportId: "report-a",
  reportAvailable: true,
  status: "SUCCEEDED",
};
const report = {
  reportId: "report-a",
  snapshotVersion: 7,
  report: {
    account: { nickname: "合成账号" },
    legacyScore: { score: 80, sample_size: 1 },
    completeness: "complete",
    modules: { topics: {} },
    evidence: [
      { evidenceId: "evidence-a", peerProvenance: { hasSnapshotPng: true } },
    ],
  },
};
const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
};
function record(extra: object = {}) {
  return JSON.stringify({
    key: "original-key",
    fingerprint: "00",
    maxCredits: 0,
    ...extra,
  });
}
async function enter() {
  fireEvent.change(screen.getByLabelText("抖音账号链接或抖音号"), {
    target: { value: "synthetic-account" },
  });
  fireEvent.click(screen.getByRole("button", { name: "开始诊断" }));
}

describe("V2 恢复与证据", () => {
  beforeEach(() => {
    localStorage.clear();
    mocks.user = { id: "synthetic-user-a", role: "customer" };
    for (const fn of [
      mocks.quote,
      mocks.history,
      mocks.submit,
      mocks.lookup,
      mocks.task,
      mocks.report,
      mocks.evidence,
      mocks.png,
    ])
      fn.mockReset();
    mocks.quote.mockResolvedValue({
      version: 2,
      quote: { enabled: true, freeQuota: true, member: true, priceCredits: 0 },
    });
    mocks.history.mockResolvedValue({ items: [] });
    mocks.task.mockResolvedValue(task);
    mocks.report.mockResolvedValue(report);
    vi.stubGlobal(
      "fetch",
      vi.fn(() => {
        throw new Error("测试禁止外部网络");
      }),
    );
    vi.stubGlobal("crypto", {
      randomUUID: vi.fn(() => "original-key"),
      subtle: { digest: vi.fn(async () => new Uint8Array([0]).buffer) },
    });
  });

  it("提交前持久化原键且丢响应后由用户用同一输入重试", async () => {
    mocks.submit
      .mockRejectedValueOnce(new Error("响应丢失"))
      .mockResolvedValueOnce(task);
    render(<AccountDiagnosisPage />);
    await screen.findByText("新用户首单免费");
    await enter();
    await screen.findByText("响应丢失");
    expect(JSON.parse(localStorage.getItem(storageKey) ?? "{}")).toEqual({
      key: "original-key",
      fingerprint: "00",
      maxCredits: 0,
    });
    await enter();
    await screen.findByText("合成账号");
    expect(mocks.submit.mock.calls.map((call) => call[1])).toEqual([
      "original-key",
      "original-key",
    ]);
  });

  it("刷新时以原键查回受理任务并读取同一报告", async () => {
    localStorage.setItem(storageKey, record());
    mocks.lookup.mockResolvedValue(task);
    mocks.evidence.mockResolvedValue({
      reportId: "report-a",
      snapshotVersion: 7,
      evidence: {
        evidenceId: "evidence-a",
        status: "available",
        coveredFields: ["frame"],
        peerProvenance: { hasSnapshotPng: true },
      },
    });
    mocks.png.mockResolvedValue(new Blob(["synthetic"]));
    vi.stubGlobal(
      "URL",
      Object.assign(URL, {
        createObjectURL: vi.fn(() => "blob:synthetic"),
        revokeObjectURL: vi.fn(),
      }),
    );
    const view = render(<AccountDiagnosisPage />);
    await screen.findByText("合成账号");
    expect(mocks.lookup.mock.calls[0][0]).toBe("original-key");
    expect(mocks.task.mock.calls[0][0]).toBe("task-a");
    expect(mocks.report.mock.calls[0][0]).toBe("report-a");
    fireEvent.click(
      screen.getByRole("button", { name: "查看证据 evidence-a" }),
    );
    await screen.findByAltText("证据原帧");
    expect(mocks.png.mock.calls[0].slice(0, 3)).toEqual([
      "report-a",
      "evidence-a",
      7,
    ]);
    view.unmount();
    render(<AccountDiagnosisPage />);
    await screen.findByText("合成账号");
    expect(mocks.task.mock.calls[1][0]).toBe("task-a");
    expect(mocks.submit).not.toHaveBeenCalled();
  });

  it("原键查无结果时保留未决并且不自动再次提交", async () => {
    localStorage.setItem(storageKey, record());
    mocks.lookup.mockRejectedValue(
      Object.assign(new Error("未找到"), { status: 404 }),
    );
    render(<AccountDiagnosisPage />);
    await screen.findByText("上次提交尚未确认，请输入原账号重新核对。");
    await waitFor(() => expect(mocks.lookup).toHaveBeenCalled());
    expect(JSON.parse(localStorage.getItem(storageKey) ?? "{}").key).toBe(
      "original-key",
    );
    expect(mocks.submit).not.toHaveBeenCalled();
  });

  it("回查的报告尚不可读时不请求报告", async () => {
    localStorage.setItem(storageKey, record());
    const unavailable = { ...task, reportAvailable: false, status: "FAILED" };
    mocks.lookup.mockResolvedValue(unavailable);
    mocks.task.mockResolvedValue(unavailable);
    render(<AccountDiagnosisPage />);
    await screen.findByText("这次诊断未生成报告。");
    expect(mocks.lookup.mock.calls[0][0]).toBe("original-key");
    expect(mocks.task.mock.calls[0][0]).toBe("task-a");
    expect(mocks.report).not.toHaveBeenCalled();
    expect(mocks.submit).not.toHaveBeenCalled();
  });

  it("已知任务刷新后恢复报告且显式新建才换键", async () => {
    localStorage.setItem(
      storageKey,
      record({ taskId: "task-a", reportId: "report-a" }),
    );
    render(<AccountDiagnosisPage />);
    await screen.findByText("合成账号");
    fireEvent.click(screen.getByRole("button", { name: "新建诊断" }));
    expect(localStorage.getItem(storageKey)).toBeNull();
    vi.mocked(crypto.randomUUID).mockReturnValueOnce(
      "11111111-1111-4111-8111-111111111111",
    );
    mocks.submit.mockResolvedValue(task);
    await enter();
    await screen.findByText("合成账号");
    expect(mocks.submit.mock.calls[0][1]).toBe(
      "11111111-1111-4111-8111-111111111111",
    );
  });

  it("切换账号时旧任务响应不能覆盖新页面", async () => {
    const late = deferred<typeof task>();
    localStorage.setItem(
      storageKey,
      record({ taskId: "task-a", reportId: "report-a" }),
    );
    mocks.task.mockReturnValue(late.promise);
    const view = render(<AccountDiagnosisPage />);
    await waitFor(() => expect(mocks.task).toHaveBeenCalled());
    mocks.user = { id: "synthetic-user-b", role: "customer" };
    view.rerender(<AccountDiagnosisPage />);
    late.resolve(task);
    await waitFor(() =>
      expect(screen.queryByText("合成账号")).not.toBeInTheDocument(),
    );
    expect(mocks.report).not.toHaveBeenCalled();
  });

  it("同版证据和 PNG 按报告身份读取并在卸载时释放", async () => {
    localStorage.setItem(
      storageKey,
      record({ taskId: "task-a", reportId: "report-a" }),
    );
    mocks.evidence.mockResolvedValue({
      reportId: "report-a",
      snapshotVersion: 7,
      evidence: {
        evidenceId: "evidence-a",
        status: "available",
        coveredFields: ["frame"],
        peerProvenance: { hasSnapshotPng: true },
      },
    });
    mocks.png.mockResolvedValue(new Blob(["synthetic"], { type: "image/png" }));
    const create = vi.fn(() => "blob:synthetic");
    const revoke = vi.fn();
    vi.stubGlobal(
      "URL",
      Object.assign(URL, { createObjectURL: create, revokeObjectURL: revoke }),
    );
    const view = render(<AccountDiagnosisPage />);
    await screen.findByText("合成账号");
    fireEvent.click(
      screen.getByRole("button", { name: "查看证据 evidence-a" }),
    );
    await screen.findByAltText("证据原帧");
    expect(mocks.evidence.mock.calls[0].slice(0, 3)).toEqual([
      "report-a",
      "evidence-a",
      7,
    ]);
    expect(mocks.png.mock.calls[0].slice(0, 3)).toEqual([
      "report-a",
      "evidence-a",
      7,
    ]);
    view.unmount();
    expect(revoke).toHaveBeenCalledWith("blob:synthetic");
  });

  it("展示证据后报告撤权会释放图片并提供重新核对", async () => {
    localStorage.setItem(
      storageKey,
      record({ taskId: "task-a", reportId: "report-a" }),
    );
    mocks.evidence.mockResolvedValue({
      reportId: "report-a",
      snapshotVersion: 7,
      evidence: {
        evidenceId: "evidence-a",
        status: "available",
        coveredFields: [],
        peerProvenance: { hasSnapshotPng: true },
      },
    });
    mocks.png.mockResolvedValue(new Blob(["synthetic"]));
    const revoke = vi.fn();
    vi.stubGlobal(
      "URL",
      Object.assign(URL, {
        createObjectURL: vi.fn(() => "blob:shown"),
        revokeObjectURL: revoke,
      }),
    );
    render(<AccountDiagnosisPage />);
    await screen.findByText("合成账号");
    fireEvent.click(
      screen.getByRole("button", { name: "查看证据 evidence-a" }),
    );
    await screen.findByAltText("证据原帧");
    mocks.report.mockRejectedValueOnce(
      Object.assign(new Error("报告已撤权"), { status: 403 }),
    );
    fireEvent.click(screen.getByRole("button", { name: "重新核对报告" }));
    await screen.findByText("报告已撤权");
    expect(screen.queryByText("合成账号")).not.toBeInTheDocument();
    expect(screen.queryByAltText("证据原帧")).not.toBeInTheDocument();
    expect(revoke).toHaveBeenCalledWith("blob:shown");
    expect(
      screen.getByRole("button", { name: "重新核对诊断" }),
    ).toBeInTheDocument();
    expect(JSON.parse(localStorage.getItem(storageKey) ?? "{}").taskId).toBe(
      "task-a",
    );
  });

  it("展示证据后会话撤权会释放图片并提供退出", async () => {
    localStorage.setItem(
      storageKey,
      record({ taskId: "task-a", reportId: "report-a" }),
    );
    mocks.evidence.mockResolvedValue({
      reportId: "report-a",
      snapshotVersion: 7,
      evidence: {
        evidenceId: "evidence-a",
        status: "available",
        coveredFields: [],
        peerProvenance: { hasSnapshotPng: true },
      },
    });
    mocks.png.mockResolvedValue(new Blob(["synthetic"]));
    const revoke = vi.fn();
    vi.stubGlobal(
      "URL",
      Object.assign(URL, {
        createObjectURL: vi.fn(() => "blob:shown"),
        revokeObjectURL: revoke,
      }),
    );
    render(<AccountDiagnosisPage />);
    await screen.findByText("合成账号");
    fireEvent.click(
      screen.getByRole("button", { name: "查看证据 evidence-a" }),
    );
    await screen.findByAltText("证据原帧");
    fireEvent(window, new Event("test-customer-revoked"));
    expect(
      await screen.findByText("登录状态已变化，请重新登录。"),
    ).toBeInTheDocument();
    expect(screen.queryByText("合成账号")).not.toBeInTheDocument();
    expect(screen.queryByAltText("证据原帧")).not.toBeInTheDocument();
    expect(revoke).toHaveBeenCalledWith("blob:shown");
    expect(
      screen.getByRole("button", { name: "返回工作台" }),
    ).toBeInTheDocument();
  });

  it("同页换版后使用新快照且忽略旧 PNG 迟到响应", async () => {
    localStorage.setItem(
      storageKey,
      record({ taskId: "task-a", reportId: "report-a" }),
    );
    mocks.evidence.mockImplementation(async (_report, _id, version) => ({
      reportId: "report-a",
      snapshotVersion: version,
      evidence: {
        evidenceId: "evidence-a",
        status: "available",
        coveredFields: [],
        peerProvenance: { hasSnapshotPng: true },
      },
    }));
    const late = deferred<Blob>();
    mocks.png
      .mockReturnValueOnce(late.promise)
      .mockResolvedValueOnce(new Blob(["new"]));
    const create = vi.fn(() => "blob:new");
    const revoke = vi.fn();
    vi.stubGlobal(
      "URL",
      Object.assign(URL, { createObjectURL: create, revokeObjectURL: revoke }),
    );
    render(<AccountDiagnosisPage />);
    await screen.findByText("合成账号");
    fireEvent.click(
      screen.getByRole("button", { name: "查看证据 evidence-a" }),
    );
    await waitFor(() => expect(mocks.png).toHaveBeenCalledTimes(1));
    mocks.report.mockResolvedValue({ ...report, snapshotVersion: 8 });
    fireEvent.click(screen.getByRole("button", { name: "重新核对报告" }));
    await screen.findByText("合成账号");
    fireEvent.click(
      screen.getByRole("button", { name: "查看证据 evidence-a" }),
    );
    await screen.findByAltText("证据原帧");
    await act(async () => {
      late.resolve(new Blob(["old"]));
    });
    await waitFor(() => expect(mocks.png).toHaveBeenCalledTimes(2));
    expect(mocks.png.mock.calls[1].slice(0, 3)).toEqual([
      "report-a",
      "evidence-a",
      8,
    ]);
    expect(create).toHaveBeenCalledTimes(1);
  });

  it("单项证据缺失时保留授权报告和显式新建入口", async () => {
    localStorage.setItem(
      storageKey,
      record({ taskId: "task-a", reportId: "report-a" }),
    );
    mocks.evidence.mockRejectedValue(
      Object.assign(new Error("证据不存在"), {
        status: 404,
        code: "ACCOUNT_DIAGNOSIS_EVIDENCE_NOT_FOUND",
      }),
    );
    render(<AccountDiagnosisPage />);
    await screen.findByText("合成账号");
    fireEvent.click(
      screen.getByRole("button", { name: "查看证据 evidence-a" }),
    );
    await screen.findByText("证据不存在");
    expect(screen.getByText("合成账号")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "新建诊断" })).toBeEnabled();
    expect(mocks.png).not.toHaveBeenCalled();
  });

  it("单项 PNG 缺失时保留授权报告和显式新建入口", async () => {
    localStorage.setItem(
      storageKey,
      record({ taskId: "task-a", reportId: "report-a" }),
    );
    mocks.report.mockResolvedValue({
      ...report,
      report: {
        ...report.report,
        evidence: [
          ...report.report.evidence,
          {
            evidenceId: "evidence-b",
            peerProvenance: { hasSnapshotPng: true },
          },
        ],
      },
    });
    mocks.evidence.mockImplementation(async (_report, id) => ({
      reportId: "report-a",
      snapshotVersion: 7,
      evidence: {
        evidenceId: id,
        status: "available",
        coveredFields: [],
        peerProvenance: { hasSnapshotPng: true },
      },
    }));
    mocks.png
      .mockResolvedValueOnce(new Blob(["synthetic"]))
      .mockRejectedValueOnce(
        Object.assign(new Error("原帧不存在"), {
          status: 404,
          code: "ACCOUNT_DIAGNOSIS_EVIDENCE_NOT_FOUND",
        }),
      );
    const revoke = vi.fn();
    vi.stubGlobal(
      "URL",
      Object.assign(URL, {
        createObjectURL: vi.fn(() => "blob:shown"),
        revokeObjectURL: revoke,
      }),
    );
    render(<AccountDiagnosisPage />);
    await screen.findByText("合成账号");
    fireEvent.click(
      screen.getByRole("button", { name: "查看证据 evidence-a" }),
    );
    await screen.findByAltText("证据原帧");
    fireEvent.click(
      screen.getByRole("button", { name: "查看证据 evidence-b" }),
    );
    await screen.findByText("原帧不存在");
    expect(screen.queryByAltText("证据原帧")).not.toBeInTheDocument();
    expect(revoke).toHaveBeenCalledWith("blob:shown");
    expect(screen.getByText("合成账号")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "新建诊断" })).toBeEnabled();
  });

  it("证据 JSON 的报告级 404 清除当前报告并保留恢复身份", async () => {
    localStorage.setItem(
      storageKey,
      record({ taskId: "task-a", reportId: "report-a" }),
    );
    mocks.evidence.mockRejectedValue(
      Object.assign(new Error("报告不可用"), {
        status: 404,
        code: "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND",
      }),
    );
    render(<AccountDiagnosisPage />);
    await screen.findByText("合成账号");
    fireEvent.click(
      screen.getByRole("button", { name: "查看证据 evidence-a" }),
    );
    await screen.findByText("当前账号无权查看该报告或报告已变更。");
    expect(screen.queryByText("合成账号")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "重新核对诊断" }),
    ).toBeInTheDocument();
    expect(JSON.parse(localStorage.getItem(storageKey) ?? "{}").taskId).toBe(
      "task-a",
    );
  });

  it("证据 PNG 的报告级 404 清除当前报告和证据", async () => {
    localStorage.setItem(
      storageKey,
      record({ taskId: "task-a", reportId: "report-a" }),
    );
    mocks.evidence.mockResolvedValue({
      reportId: "report-a",
      snapshotVersion: 7,
      evidence: {
        evidenceId: "evidence-a",
        status: "available",
        coveredFields: [],
        peerProvenance: { hasSnapshotPng: true },
      },
    });
    mocks.png.mockRejectedValue(
      Object.assign(new Error("报告不可用"), {
        status: 404,
        code: "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND",
      }),
    );
    render(<AccountDiagnosisPage />);
    await screen.findByText("合成账号");
    fireEvent.click(
      screen.getByRole("button", { name: "查看证据 evidence-a" }),
    );
    await screen.findByText("当前账号无权查看该报告或报告已变更。");
    expect(screen.queryByText("合成账号")).not.toBeInTheDocument();
    expect(screen.queryByAltText("证据原帧")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "重新核对诊断" }),
    ).toBeInTheDocument();
  });

  it("旧报告的证据 JSON 报告级 404 迟到不能清除另一份报告", async () => {
    localStorage.setItem(
      storageKey,
      record({ taskId: "task-a", reportId: "report-a" }),
    );
    const late = deferred<never>();
    mocks.evidence.mockReturnValue(late.promise);
    render(<AccountDiagnosisPage />);
    await screen.findByText("合成账号");
    fireEvent.click(
      screen.getByRole("button", { name: "查看证据 evidence-a" }),
    );
    await waitFor(() => expect(mocks.evidence).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "新建诊断" }));
    mocks.submit.mockResolvedValue({
      ...task,
      taskId: "task-b",
      reportId: "report-b",
    });
    mocks.report.mockResolvedValue({
      ...report,
      reportId: "report-b",
      report: { ...report.report, account: { nickname: "新报告" } },
    });
    await enter();
    await screen.findByText("新报告");
    await act(async () => {
      late.reject(
        Object.assign(new Error("报告不可用"), {
          status: 404,
          code: "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND",
        }),
      );
    });
    expect(screen.getByText("新报告")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "重新核对诊断" }),
    ).not.toBeInTheDocument();
  });

  it("旧快照的 PNG 报告级 404 迟到不能清除同报告新快照", async () => {
    localStorage.setItem(
      storageKey,
      record({ taskId: "task-a", reportId: "report-a" }),
    );
    mocks.evidence.mockImplementation(async (_report, _id, version) => ({
      reportId: "report-a",
      snapshotVersion: version,
      evidence: {
        evidenceId: "evidence-a",
        status: "available",
        coveredFields: [],
        peerProvenance: { hasSnapshotPng: true },
      },
    }));
    const late = deferred<Blob>();
    mocks.png
      .mockReturnValueOnce(late.promise)
      .mockResolvedValueOnce(new Blob(["new"]));
    vi.stubGlobal(
      "URL",
      Object.assign(URL, {
        createObjectURL: vi.fn(() => "blob:new"),
        revokeObjectURL: vi.fn(),
      }),
    );
    render(<AccountDiagnosisPage />);
    await screen.findByText("合成账号");
    fireEvent.click(
      screen.getByRole("button", { name: "查看证据 evidence-a" }),
    );
    await waitFor(() => expect(mocks.png).toHaveBeenCalledTimes(1));
    mocks.report.mockResolvedValue({ ...report, snapshotVersion: 8 });
    fireEvent.click(screen.getByRole("button", { name: "重新核对报告" }));
    await screen.findByText("合成账号");
    fireEvent.click(
      screen.getByRole("button", { name: "查看证据 evidence-a" }),
    );
    await screen.findByAltText("证据原帧");
    await act(async () => {
      late.reject(
        Object.assign(new Error("报告不可用"), {
          status: 404,
          code: "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND",
        }),
      );
    });
    expect(screen.getByText("合成账号")).toBeInTheDocument();
    expect(screen.getByAltText("证据原帧")).toBeInTheDocument();
    expect(mocks.png.mock.calls[1].slice(0, 3)).toEqual([
      "report-a",
      "evidence-a",
      8,
    ]);
  });

  it("V2 关闭时保留 V1 默认入口", async () => {
    mocks.quote.mockResolvedValue({
      version: 1,
      availability: {
        enabled: true,
        freeQuota: true,
        member: true,
        priceCredits: 0,
      },
    });
    render(<AccountDiagnosisPage />);
    await screen.findByText("新用户首单免费");
    expect(mocks.lookup).not.toHaveBeenCalled();
    expect(mocks.submit).not.toHaveBeenCalled();
  });
});
