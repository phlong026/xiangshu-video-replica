import {
  createContext,
  type ReactNode,
  useContext,
  useEffect,
  useLayoutEffect,
  useState,
  useSyncExternalStore,
} from "react";
import zhongshuLogoMark from "./assets/brand/zhongshu-logo-mark.svg";
import neutralLogo from "./assets/icons/clapperboard.svg";
import { type Branding, companyHint, publicBrand } from "./branding";
import "./brand-identity.css";

const BrandContext = createContext<Branding | null>(null);

export function useBrand() {
  return useContext(BrandContext);
}

function watchNavigation(sync: () => void) {
  window.addEventListener("popstate", sync);
  return () => window.removeEventListener("popstate", sync);
}

export function PublicBranding({
  children,
  title,
}: {
  children: ReactNode;
  title?: string;
}) {
  const slug = useSyncExternalStore(watchNavigation, companyHint);
  const [brand, setBrand] = useState<Branding | null>(null);
  useEffect(() => {
    setBrand(null);
    if (!slug) return;
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 5000);
    void publicBrand(slug, controller.signal)
      .then((next) => {
        if (!controller.signal.aborted) setBrand(next);
      })
      .catch(() => {})
      .finally(() => window.clearTimeout(timeout));
    return () => {
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [slug]);
  return (
    <BrandProvider
      key={slug}
      brand={brand?.slug === slug ? brand : null}
      title={title}
    >
      {children}
    </BrandProvider>
  );
}

// 深色工作台上的正文和焦点色需保持可见，深色主色仅原样用于按钮背景。
function accentColors(color: string) {
  const rgb = [1, 3, 5].map((start) =>
    Number.parseInt(color.slice(start, start + 2), 16),
  );
  const [r, g, b] = rgb.map((byte) => {
    const channel = byte / 255;
    return channel <= 0.04045
      ? channel / 12.92
      : ((channel + 0.055) / 1.055) ** 2.4;
  });
  const luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b;
  return {
    "--brand-primary": color,
    "--brand-ink": luminance > 0.179 ? "#000" : "#fff",
    "--brand-accent":
      luminance >= 0.27
        ? color
        : `rgb(${rgb.map((byte) => Math.round(byte * 0.42 + 148)).join(",")})`,
  };
}

export function BrandProvider({
  brand,
  title = "创作工作台",
  children,
}: {
  brand: Branding | null;
  title?: string;
  children: ReactNode;
}) {
  const [failed, setFailed] = useState<string | null>(null);
  const logo = brand?.logo_url === failed ? null : brand?.logo_url;
  useLayoutEffect(() => {
    if (!brand) return;
    const oldTitle = document.title;
    document.title = `${brand.name} · ${title}`;
    const icons = [
      ...document.head.querySelectorAll<HTMLLinkElement>('link[rel~="icon"]'),
    ];
    const icon = document.createElement("link");
    icon.rel = "icon";
    icon.href = logo ?? neutralLogo;
    for (const previous of icons) previous.remove();
    document.head.append(icon);
    const style = document.documentElement.style;
    const colors: Record<string, string> = brand.primary_color
      ? accentColors(brand.primary_color)
      : {};
    for (const [key, value] of Object.entries(colors))
      style.setProperty(key, value);
    return () => {
      document.title = oldTitle;
      icon.remove();
      document.head.append(...icons);
      for (const key of Object.keys(colors)) style.removeProperty(key);
    };
  }, [brand, title, logo]);
  return (
    <BrandContext.Provider value={brand}>
      <LogoContext.Provider
        value={{ src: logo, fail: () => setFailed(logo ?? null) }}
      >
        {children}
      </LogoContext.Provider>
    </BrandContext.Provider>
  );
}

const LogoContext = createContext<{ src?: string | null; fail?: () => void }>(
  {},
);

export function BrandLogo({ sidebar = false }: { sidebar?: boolean }) {
  const brand = useBrand();
  const logo = useContext(LogoContext);
  return (
    <img
      key={logo.src}
      src={brand ? logo.src || neutralLogo : zhongshuLogoMark}
      alt={brand?.name ?? "众墅之家"}
      width={sidebar ? 50.4 : undefined}
      height={sidebar ? 43.2 : undefined}
      className={
        brand
          ? logo.src
            ? "brand-logo"
            : "brand-logo brand-logo--default"
          : undefined
      }
      onError={logo.src ? logo.fail : undefined}
      referrerPolicy="no-referrer"
    />
  );
}

export function BrandIdentity() {
  const brand = useBrand();
  return (
    <span className="brand-identity" title={brand?.name}>
      <BrandLogo sidebar />
      <span className="brand-identity__text">
        <strong>{brand?.name ?? "众墅之家 AI 即创"}</strong>
        <small>{brand ? "视频创作平台" : "乡墅爆款视频创作平台"}</small>
      </span>
    </span>
  );
}

export function AccountStory({
  children,
  login = false,
}: {
  children: ReactNode;
  login?: boolean;
}) {
  const brand = useBrand();
  return (
    <section
      className="account-access-story"
      aria-label={brand?.name ?? "众墅之家 AI 即创"}
    >
      <div className="account-official-brand">
        <BrandLogo />
        <span>{brand?.name ?? "AI 即创"}</span>
      </div>
      <div className="account-access-message">
        <h1>{(login && brand?.login_title) || children}</h1>
        <i aria-hidden="true" />
        {(!brand || brand.login_description) && (
          <p>{brand?.login_description ?? "众墅之家 · AI 即创"}</p>
        )}
      </div>
    </section>
  );
}
