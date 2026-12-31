import {
  type FormEvent,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import {
  BrandLogo,
  BrandProvider,
  PublicBranding,
  useBrand,
} from "../BrandIdentity";
import {
  companyHint,
  companyQuery,
  forgetCompanyHint,
  parseBrand,
} from "../branding";
import { CompanyEditor, type Edit } from "./CompanyEditor";
import {
  type CompanySession,
  CompanySessionError,
  companyRequest,
} from "./companyApi";
import { PageBanner } from "./ui/PageBanner";
import { formatDateTime } from "./ui/vocabulary";
import "./company.css";

function LoginHeading() {
  const brand = useBrand();
  return (
    <section className="admin-login__brand">
      <div className="admin-login__brand-mark">
        <BrandLogo />
        <h1>{brand?.login_title || brand?.name || "公司管理"}</h1>
      </div>
      <p>{brand?.login_description || "管理员工、创作权限与公司积分"}</p>
    </section>
  );
}

function Dashboard({
  session,
  onRefresh,
  onLogout,
  onExpired,
}: {
  session: CompanySession;
  onRefresh: (message?: string) => void;
  onLogout: () => void;
  onExpired: (reason: string) => void;
}) {
  const { members, tenant } = session;
  const [edit, setEdit] = useState<Edit | null>(null);
  const active = tenant.status === "ACTIVE";
  const expires = formatDateTime(tenant.valid_until);
  const metrics = [
    ["可用积分", tenant.balance_credits],
    ["在途积分", tenant.reserved_credits],
    ...(active
      ? [
          ["累计消耗积分", tenant.charged_credits],
          [
            "累计实付",
            (tenant.paid_fen / 100).toLocaleString("zh-CN", {
              style: "currency",
              currency: "CNY",
            }),
          ],
          ["退款扣回积分", tenant.refunded_credits],
        ]
      : []),
  ];
  return (
    <BrandProvider brand={parseBrand(tenant)} title="公司管理">
      <main className="admin-shell company-portal">
        <div className="company-body">
          <header className="admin-header">
            <div className="admin-login__brand-mark">
              <BrandLogo />
              <h1>{tenant.name}</h1>
            </div>
            <div className="admin-actions">
              {active && (
                <button type="button" onClick={() => setEdit("brand")}>
                  品牌设置
                </button>
              )}
              <button type="button" onClick={() => onRefresh()}>
                刷新
              </button>
              <button type="button" onClick={onLogout}>
                退出管理
              </button>
            </div>
          </header>
          <div className="company-bar">
            <span>
              {active ? "授权至" : "授权已于"} {expires} {active ? "" : "到期"}
            </span>
            {tenant.renewal_requested_at ? (
              <span>续期申请待核单</span>
            ) : (
              <button type="button" onClick={() => setEdit("renewal-request")}>
                申请续期
              </button>
            )}
          </div>
          <dl className="company-metrics">
            {metrics.map(([label, value]) => (
              <div key={label}>
                <dt>{label}</dt>
                <dd>{value}</dd>
              </div>
            ))}
          </dl>
          {active && (
            <>
              <p className="admin-hint">
                待付款 {tenant.pending_payment_count} 笔 · 待结算{" "}
                {tenant.pending_count} 笔 · 待退付 {tenant.pending_refund_count}{" "}
                笔
              </p>
              {tenant.reconciliation_count > 0 && (
                <PageBanner tone="warning">
                  有 {tenant.reconciliation_count} 项账务需联系平台核对。
                </PageBanner>
              )}
              <details className="company-charges">
                <summary>最近 10 笔创作消费</summary>
                {!Array.isArray(session.recent_charges) ? (
                  <p className="admin-hint">
                    暂时无法读取消费记录，请稍后刷新。
                  </p>
                ) : session.recent_charges.length ? (
                  <ol>
                    {session.recent_charges.slice(0, 10).map((charge) => (
                      <li key={charge.operation_id}>
                        <div>
                          {charge.service} · {charge.display_name}
                          <small>{formatDateTime(charge.completed_at)}</small>
                          <small>流水号 {charge.operation_id}</small>
                        </div>
                        <strong>{charge.charged_credits} 积分</strong>
                      </li>
                    ))}
                  </ol>
                ) : (
                  <p className="admin-hint">
                    暂无消费记录，首笔创作结算后可在这里查看。
                  </p>
                )}
              </details>
              <div className="company-bar">
                <h2>公司成员</h2>
                <div className="admin-actions">
                  <a
                    href={`/login?company=${encodeURIComponent(tenant.slug)}`}
                    target="_blank"
                    rel="noreferrer"
                  >
                    进入创作端
                  </a>
                  <button type="button" onClick={() => setEdit("members")}>
                    开通员工
                  </button>
                </div>
              </div>
              {!members.some((m) => m.member_type === "EMPLOYEE") && (
                <p className="admin-hint">
                  还没有员工。开通员工后，勾选所需创作权限即可使用。
                </p>
              )}
              <div className="admin-table-wrap">
                <table className="admin-data-table">
                  <thead>
                    <tr>
                      {[
                        "成员",
                        "状态",
                        "创作权限",
                        "月上限",
                        "累计消耗",
                        "待结算",
                        "操作",
                      ].map((x) => (
                        <th key={x}>{x}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {members.map((m) => (
                      <tr key={m.id}>
                        <td>
                          {m.display_name}
                          {m.member_type === "ADMIN" ? " · 管理员" : ""}
                          <small>{m.username}</small>
                        </td>
                        <td>{m.is_active ? "启用" : "已停用"}</td>
                        <td>{m.businesses.length} 项</td>
                        <td>{m.monthly_quota_credits ?? "不限"}</td>
                        <td>{m.charged_credits} 分</td>
                        <td>{m.pending_count} 笔</td>
                        <td>
                          <button
                            type="button"
                            aria-label={`编辑 ${m.username}`}
                            onClick={() => setEdit(m)}
                          >
                            编辑
                          </button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
          {edit && (
            <CompanyEditor
              edit={edit}
              session={session}
              onClose={() => setEdit(null)}
              onSaved={onRefresh}
              onExpired={onExpired}
            />
          )}
        </div>
      </main>
    </BrandProvider>
  );
}

export function CompanyPage() {
  const [session, setSession] = useState<CompanySession | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const version = useRef(0);
  const clear = useCallback((reason = "") => {
    version.current++;
    setSession(null);
    setLoading(false);
    setError(reason);
    setNotice("");
    forgetCompanyHint();
  }, []);
  const load = useCallback(async (credentials?: object, success = "") => {
    const ticket = ++version.current;
    setSession(null);
    setLoading(true);
    setError("");
    setNotice("");
    try {
      const next = await companyRequest<CompanySession>(
        "session",
        credentials ? "POST" : "GET",
        credentials,
      );
      if (ticket !== version.current) return;
      if (!next.csrf_token || !next.user_id || !next.tenant?.id)
        throw new Error("公司信息不完整，请重新登录。");
      // 打开另一家公司发来的链接时，不把浏览器上一次的会话直接展示给来访者。
      const hint = companyHint();
      if (hint && hint !== next.tenant.slug) {
        if (credentials) {
          await companyRequest("session", "DELETE", undefined, next.csrf_token);
          if (ticket !== version.current) return;
          setError("账号与当前公司不符，请从所属公司的入口登录。");
          return;
        }
        setError("公司入口已切换，请重新登录。");
        return;
      }
      forgetCompanyHint();
      setSession(next);
      setNotice(success);
    } catch (e) {
      if (ticket !== version.current) return;
      if (!(e instanceof CompanySessionError))
        setError(e instanceof Error ? e.message : "读取失败，请重试。");
    } finally {
      if (ticket === version.current) setLoading(false);
    }
  }, []);
  useEffect(() => {
    void load();
    // 从浏览器历史缓存恢复时重新核实当前 Cookie，不沿用旧公司的快照。
    const restore = (event: PageTransitionEvent) => {
      if (event.persisted) void load();
    };
    window.addEventListener("pageshow", restore);
    return () => {
      version.current++;
      window.removeEventListener("pageshow", restore);
    };
  }, [load]);
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (loading) return;
    const data = new FormData(event.currentTarget);
    void load({
      username: String(data.get("username")).trim(),
      password: data.get("password"),
    });
  }
  async function logout() {
    if (!session) return;
    const token = session.csrf_token;
    clear();
    setLoading(true);
    const ticket = version.current;
    try {
      await companyRequest("session", "DELETE", undefined, token);
    } catch (e) {
      if (ticket === version.current && !(e instanceof CompanySessionError))
        setError("未确认退出，请重新连接并检查会话。");
    } finally {
      if (ticket === version.current) setLoading(false);
    }
  }
  if (session)
    return (
      <>
        {notice && <PageBanner tone="notice">{notice}</PageBanner>}
        <Dashboard
          session={session}
          onRefresh={(text) => void load(undefined, text)}
          onLogout={() => void logout()}
          onExpired={clear}
        />
      </>
    );
  return (
    <main className="admin-shell admin-shell--gate company-portal">
      {loading ? (
        <p role="status">正在核对公司会话…</p>
      ) : (
        <div className="admin-login">
          <PublicBranding title="公司管理">
            <LoginHeading />
          </PublicBranding>
          <section className="admin-login__card">
            <h2>公司管理员登录</h2>
            <form className="admin-login__form" onSubmit={submit}>
              <label className="admin-login__control">
                管理员账号
                <input
                  name="username"
                  required
                  maxLength={32}
                  autoComplete="username"
                />
              </label>
              <label className="admin-login__control">
                密码
                <input
                  name="password"
                  type="password"
                  required
                  maxLength={128}
                  autoComplete="current-password"
                />
              </label>
              <button className="admin-login__submit" type="submit">
                登录公司管理
              </button>
            </form>
            {error && (
              <>
                <PageBanner tone="error">{error}</PageBanner>
                <button type="button" onClick={() => void load()}>
                  重新检查会话
                </button>
              </>
            )}
            <a href={`/login${companyQuery()}`}>员工登录创作端</a>
          </section>
        </div>
      )}
    </main>
  );
}
