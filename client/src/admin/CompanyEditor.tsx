import { useRef, useState } from "react";
import {
  type CompanyMember,
  type CompanySession,
  CompanySessionError,
  companyRequest,
} from "./companyApi";
import { ConfirmDialog } from "./ui/ConfirmDialog";

export type Edit = "brand" | "renewal-request" | "members" | CompanyMember;

async function brandFields(data: FormData) {
  const file = data.get("logo");
  let logo_png: string | null | undefined;
  if (file instanceof File && file.size) {
    if (file.type !== "image/png" || file.size > 524288)
      throw new Error("请上传不超过 512 KB 的静态 PNG。");
    if (data.has("remove")) throw new Error("请在上传和移除标志中选择一项。");
    logo_png = await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result).split(",")[1]);
      reader.onerror = () => reject(new Error("图片读取失败，请重新选择。"));
      reader.readAsDataURL(file);
    });
  } else if (data.has("remove")) logo_png = null;
  return {
    name: String(data.get("name")).trim(),
    login_title: String(data.get("title")).trim() || null,
    login_description: String(data.get("description")).trim() || null,
    primary_color: data.get("color") || null,
    logo_png,
  };
}

function grants(data: FormData, member?: CompanyMember) {
  return {
    ...(member
      ? { is_active: member.member_type === "ADMIN" || data.has("active") }
      : {
          display_name: String(data.get("display_name")).trim(),
          username: String(data.get("username")).trim(),
          password: data.get("password"),
        }),
    businesses: data.getAll("business"),
    allow_api_keys: data.has("api"),
    allow_publish_accounts: data.has("publish"),
    monthly_quota_credits: data.get("quota") ? Number(data.get("quota")) : null,
  };
}

export function CompanyEditor({
  edit,
  session,
  onClose,
  onSaved,
  onExpired,
}: {
  edit: Edit;
  session: CompanySession;
  onClose: () => void;
  onSaved: (notice: string) => void;
  onExpired: (reason: string) => void;
}) {
  const { tenant, businesses, csrf_token } = session;
  const member = typeof edit === "object" ? edit : undefined;
  const title =
    typeof edit === "object"
      ? `编辑成员 · ${edit.display_name}`
      : {
          members: "开通员工",
          brand: "品牌设置",
          "renewal-request": "申请续期",
        }[edit];
  const form = useRef<HTMLFieldSetElement>(null);
  const retry = useRef<{ reason: string; key: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function save(reason: string) {
    if (busy || !form.current?.form) return;
    const data = new FormData(form.current.form);
    setError("");
    setBusy(true);
    try {
      // 只在表单保持不变时复用请求号，口令不进入本地存储和重试标识。
      if (retry.current?.reason !== reason)
        retry.current = { reason, key: crypto.randomUUID() };
      const key = retry.current.key;
      const fields =
        edit === "brand"
          ? await brandFields(data)
          : edit === "renewal-request"
            ? {}
            : grants(data, member);
      const path =
        typeof edit === "object"
          ? `members/${encodeURIComponent(edit.id)}`
          : edit;
      await companyRequest(
        path,
        "POST",
        { ...fields, confirm: true, reason },
        csrf_token,
        key,
      );
      onSaved(
        edit === "renewal-request"
          ? "续期申请已提交，请等待平台核单。"
          : "更改已保存。",
      );
    } catch (e) {
      if (e instanceof CompanySessionError) onExpired(e.message);
      else setError(e instanceof Error ? e.message : "保存失败，请重试。");
    } finally {
      setBusy(false);
    }
  }
  return (
    <ConfirmDialog
      title={title}
      open
      busy={busy}
      error={error}
      onClose={onClose}
      onConfirm={(reason) => void save(reason)}
      level={member ? "reasonAndAck" : "reason"}
      confirmLabel={edit === "renewal-request" ? "提交申请" : "保存"}
    >
      <fieldset
        ref={form}
        disabled={busy}
        className="company-fields"
        onChange={() => {
          retry.current = null;
        }}
      >
        {edit === "brand" ? (
          <>
            <label>
              公司名称
              <input
                name="name"
                required
                maxLength={48}
                defaultValue={tenant.name}
              />
            </label>
            <label>
              登录标题
              <input
                name="title"
                maxLength={64}
                defaultValue={tenant.login_title ?? ""}
              />
            </label>
            <label>
              登录说明
              <textarea
                name="description"
                maxLength={140}
                defaultValue={tenant.login_description ?? ""}
              />
            </label>
            <label>
              品牌色
              <input
                name="color"
                pattern="#[a-fA-F0-9]{6}"
                placeholder="#C6A45F，留空恢复默认"
                defaultValue={tenant.primary_color ?? ""}
              />
            </label>
            <label>
              标志 · 静态 PNG，最大 512 像素、512 KB
              <input type="file" name="logo" accept="image/png" />
            </label>
            {tenant.logo_url && (
              <label>
                <input type="checkbox" name="remove" />
                移除原标志
              </label>
            )}
          </>
        ) : edit === "renewal-request" ? (
          <p>提交后请联系平台核单，续期不改变积分余额。</p>
        ) : (
          <>
            {!member && (
              <>
                <label>
                  姓名
                  <input name="display_name" required maxLength={64} />
                </label>
                <label>
                  员工账号
                  <input
                    name="username"
                    autoComplete="off"
                    required
                    minLength={3}
                    maxLength={32}
                  />
                </label>
                <label>
                  初始密码
                  <input
                    name="password"
                    type="password"
                    autoComplete="new-password"
                    required
                    minLength={6}
                    maxLength={128}
                  />
                </label>
              </>
            )}
            {member?.member_type === "EMPLOYEE" && (
              <label>
                <input
                  name="active"
                  type="checkbox"
                  defaultChecked={member.is_active}
                />
                启用账号
              </label>
            )}
            <label>
              每月积分上限
              <input
                name="quota"
                type="number"
                min={0}
                max={1000000000}
                step={1}
                placeholder="留空不限额，0 禁止支出"
                defaultValue={member?.monthly_quota_credits ?? ""}
              />
            </label>
            <strong>创作权限</strong>
            <div className="company-grants">
              {Object.entries(businesses).map(([key, label]) => (
                <label key={key}>
                  <input
                    type="checkbox"
                    name="business"
                    value={key}
                    defaultChecked={member?.businesses.includes(key)}
                  />
                  {label}
                </label>
              ))}
              <label>
                <input
                  type="checkbox"
                  name="api"
                  defaultChecked={member?.allow_api_keys}
                />
                接口密钥
              </label>
              <label>
                <input
                  type="checkbox"
                  name="publish"
                  defaultChecked={member?.allow_publish_accounts}
                />
                发布账号
              </label>
            </div>
            {member && (
              <p className="admin-hint">
                停用或收回对应权限会撤销密钥、暂停未提交排期。恢复后需重新授权与确认。
              </p>
            )}
          </>
        )}
      </fieldset>
    </ConfirmDialog>
  );
}
