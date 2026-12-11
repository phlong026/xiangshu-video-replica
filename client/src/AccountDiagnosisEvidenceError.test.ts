import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("@tauri-apps/api/core", () => ({
  isTauri: () => false,
  invoke: vi.fn(),
}));
vi.mock("@tauri-apps/api/event", () => ({ listen: vi.fn() }));

import {
  getAccountDiagnosisV2Evidence,
  getAccountDiagnosisV2EvidencePng,
  setCustomerSessionToken,
} from "./api";

afterEach(() => {
  setCustomerSessionToken(null);
  vi.unstubAllGlobals();
});

describe("诊断证据真实客户端错误解析", () => {
  it("PNG 授权请求保留报告级与单项缺失的真实错误码", async () => {
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            detail: {
              code: "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND",
              message: "报告不可用",
            },
          }),
          { status: 404, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            detail: {
              code: "ACCOUNT_DIAGNOSIS_EVIDENCE_NOT_FOUND",
              message: "证据不可用",
            },
          }),
          { status: 404, headers: { "Content-Type": "application/json" } },
        ),
      );
    vi.stubGlobal("fetch", fetcher);
    setCustomerSessionToken("synthetic-session");
    await expect(
      getAccountDiagnosisV2EvidencePng("report-a", "evidence-a", 7),
    ).rejects.toMatchObject({
      status: 404,
      code: "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND",
    });
    await expect(
      getAccountDiagnosisV2EvidencePng("report-a", "evidence-a", 7),
    ).rejects.toMatchObject({
      status: 404,
      code: "ACCOUNT_DIAGNOSIS_EVIDENCE_NOT_FOUND",
    });
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(fetcher.mock.calls[0][0]).toContain(
      "/reports/report-a/evidence/evidence-a/png?snapshotVersion=7",
    );
    expect(
      new Headers(fetcher.mock.calls[0][1].headers).get("Authorization"),
    ).toBe("Bearer synthetic-session");
  });

  it("JSON 授权请求保留报告级与单项缺失的真实错误码", async () => {
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            detail: {
              code: "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND",
              message: "报告不可用",
            },
          }),
          { status: 404, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            detail: {
              code: "ACCOUNT_DIAGNOSIS_EVIDENCE_NOT_FOUND",
              message: "证据不可用",
            },
          }),
          { status: 404, headers: { "Content-Type": "application/json" } },
        ),
      );
    vi.stubGlobal("fetch", fetcher);
    setCustomerSessionToken("synthetic-session");
    await expect(
      getAccountDiagnosisV2Evidence("report-a", "evidence-a", 7),
    ).rejects.toMatchObject({
      status: 404,
      code: "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND",
    });
    await expect(
      getAccountDiagnosisV2Evidence("report-a", "evidence-a", 7),
    ).rejects.toMatchObject({
      status: 404,
      code: "ACCOUNT_DIAGNOSIS_EVIDENCE_NOT_FOUND",
    });
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(fetcher.mock.calls[0][0]).toContain(
      "/reports/report-a/evidence/evidence-a?snapshotVersion=7",
    );
    expect(
      new Headers(fetcher.mock.calls[0][1].headers).get("Authorization"),
    ).toBe("Bearer synthetic-session");
  });
});
