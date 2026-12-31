import { apiBaseUrl } from "./apiBase";

// 公司短码只是展示提示，不能据此给业务请求附加公司或身份。
const companySlug = /^[a-z0-9][a-z0-9-]{1,39}$/;
export function companyHint(): string | null {
  const values = new URLSearchParams(window.location.search).getAll("company");
  return values.length === 1 && companySlug.test(values[0]) ? values[0] : null;
}

export function companyQuery(): string {
  const slug = companyHint();
  return slug ? `?company=${slug}` : "";
}

export function forgetCompanyHint(): void {
  const url = new URL(window.location.href);
  if (!url.searchParams.has("company")) return;
  url.searchParams.delete("company");
  window.history.replaceState(window.history.state, "", url);
}

export type Branding = {
  slug: string;
  name: string;
  logo_url: string | null;
  primary_color: string | null;
  login_title: string | null;
  login_description: string | null;
  version: number;
};

function label(value: unknown, limit: number) {
  if (typeof value !== "string") return null;
  const text = value.trim();
  return text && [...text].length <= limit ? text : null;
}

// 只接受当前版本的站内图片，拒绝外部跟踪地址、内联代码和跨公司图片。
export function parseBrand(value: unknown): Branding | null {
  if (!value || typeof value !== "object") return null;
  const data = value as Partial<Branding>;
  const { slug, version, primary_color } = data;
  const name = label(data.name, 48);
  if (
    !name ||
    typeof slug !== "string" ||
    !companySlug.test(slug) ||
    typeof version !== "number" ||
    !Number.isSafeInteger(version) ||
    version < 1
  )
    return null;
  const path = `/api/branding/${slug}/logo?v=${version}`;
  return {
    name,
    slug,
    version,
    logo_url: data.logo_url === path ? `${apiBaseUrl()}${path}` : null,
    primary_color:
      typeof primary_color === "string" && /^#[0-9a-f]{6}$/i.test(primary_color)
        ? primary_color
        : null,
    login_title: label(data.login_title, 64),
    login_description: label(data.login_description, 140),
  };
}

export async function publicBrand(slug: string, signal: AbortSignal) {
  if (!companySlug.test(slug)) return null;
  const response = await fetch(`${apiBaseUrl()}/api/branding/${slug}`, {
    signal,
    credentials: "omit",
    cache: "no-store",
    redirect: "error",
    referrerPolicy: "no-referrer",
  });
  if (!response.ok) return null;
  const brand = parseBrand(await response.json());
  return brand?.slug === slug ? brand : null;
}
