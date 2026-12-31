import { type ReactNode, useEffect, useLayoutEffect, useState } from "react";
import { CustomerApiError, customerBranding } from "../api";
import { BrandProvider } from "../BrandIdentity";
import {
  type Branding,
  companyHint,
  forgetCompanyHint,
  parseBrand,
} from "../branding";
import type {
  CustomerCredentialStore,
  CustomerWorkspaceUser,
} from "./useCustomerSession";

type Resolution = {
  user: CustomerWorkspaceUser;
  brand: Branding | null;
  confirm: boolean;
  failed?: boolean;
};

// 先用当前会话核实公司。提示不一致时绝不挂载工作区，避免触发业务查询。
export function CustomerBrandGate({
  children,
  user,
  store,
  onLogout,
  onExpired,
}: {
  children: ReactNode;
  user: CustomerWorkspaceUser;
  store: CustomerCredentialStore;
  onLogout(): void;
  onExpired(): void;
}) {
  const [result, setResult] = useState<Resolution>();
  const [attempt, setAttempt] = useState(() => ({ hint: companyHint() }));
  const current = result?.user === user ? result : undefined;
  useEffect(() => {
    const { hint } = attempt;
    const controller = new AbortController();
    const { signal } = controller;
    async function resolve() {
      try {
        const token = await store.loadSessionToken();
        if (signal.aborted) return;
        if (!token) {
          onExpired();
          return;
        }
        const body = await customerBranding({ kind: "session", token }, signal);
        if (signal.aborted) return;
        const brand = parseBrand(body);
        setResult({
          user,
          brand,
          confirm: !!hint && hint !== brand?.slug,
          failed: !!hint && body !== null && brand === null,
        });
      } catch (cause) {
        if (signal.aborted) return;
        if (
          cause instanceof CustomerApiError &&
          (cause.status === 401 || cause.code === "BROWSER_CSRF_INVALID")
        ) {
          onExpired();
          return;
        }
        // 老服务端或无公司提示时沿用原入口。有提示却无法核实归属时允许重试、退出。
        setResult({ user, brand: null, confirm: false, failed: !!hint });
      }
    }
    void resolve();
    return () => controller.abort();
  }, [store, user, onExpired, attempt]);
  const ready = current && !current.failed && !current.confirm;
  useLayoutEffect(() => {
    if (ready) forgetCompanyHint();
  }, [ready]);

  if (ready && current)
    return <BrandProvider brand={current.brand}>{children}</BrandProvider>;
  return (
    <main className="centered-shell">
      {!current ? (
        <p role="status">正在进入工作区…</p>
      ) : (
        <section
          className="login-card company-check"
          aria-labelledby="company-check-title"
        >
          <h1 id="company-check-title">
            {current.failed ? "暂时无法核实公司" : "登录账号与公司链接不匹配"}
          </h1>
          <p>
            {current.failed
              ? "请检查网络后重试，或退出并换用其他账号。"
              : current.brand
                ? `当前账号属于${current.brand.name}。`
                : "当前账号未关联此公司。"}
          </p>
          {current.failed ? (
            <button
              type="button"
              onClick={() => {
                setResult(undefined);
                setAttempt({ hint: attempt.hint });
              }}
            >
              重新核实
            </button>
          ) : (
            <button
              type="button"
              onClick={() => setResult({ ...current, confirm: false })}
            >
              进入{current.brand?.name ?? "个人工作台"}
            </button>
          )}
          <button type="button" className="btn-secondary" onClick={onLogout}>
            退出登录
          </button>
        </section>
      )}
    </main>
  );
}
