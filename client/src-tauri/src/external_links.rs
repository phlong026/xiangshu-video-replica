//! 把外部网页链接交给系统默认浏览器打开。
//!
//! Tauri 的 WebView2 默认会取消 `window.open` / `target="_blank"` 的新窗口请求
//! （wry 在未注册 `on_new_window` 时直接 `SetHandled(true)`），因此素材库卡片与
//! 提示词教程等外链在桌面端点击没有反应。主窗口注册处理器后统一由这里打开系统
//! 浏览器；只允许 http/https，避免 file/javascript 等协议被系统打开器执行。

use std::process::Command;

use tauri::Url;

pub(crate) fn is_external_web_url(url: &Url) -> bool {
    matches!(url.scheme(), "http" | "https") && url.host_str().is_some()
}

pub(crate) fn open_external_url(url: &Url) -> Result<(), String> {
    if !is_external_web_url(url) {
        return Err("仅支持打开 http/https 链接".into());
    }
    open_in_system_browser(url.as_str()).map_err(|error| format!("无法打开外部链接：{error}"))
}

pub(crate) fn open_in_system_browser(url: &str) -> std::io::Result<()> {
    let mut command = match std::env::consts::OS {
        "windows" => {
            let mut command = Command::new("rundll32.exe");
            command.arg("url.dll,FileProtocolHandler");
            command
        }
        "macos" => Command::new("open"),
        _ => Command::new("xdg-open"),
    };
    command.arg(url).spawn().map(|_| ())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn url(value: &str) -> Url {
        value.parse().expect("test URL must parse")
    }

    #[test]
    fn allows_only_http_and_https_urls_with_host() {
        assert!(is_external_web_url(&url("https://example.com/a?b=1")));
        assert!(is_external_web_url(&url("http://example.com")));
        assert!(!is_external_web_url(&url("javascript:alert(1)")));
        assert!(!is_external_web_url(&url(
            "file:///C:/Windows/System32/calc.exe"
        )));
        assert!(!is_external_web_url(&url("about:blank")));
        assert!(!is_external_web_url(&url("mailto:a@example.com")));
        assert!(!is_external_web_url(&url("data:text/html,hi")));
    }

    #[test]
    fn rejects_non_web_schemes_before_spawning_browser() {
        assert!(open_external_url(&url("javascript:alert(1)")).is_err());
        assert!(open_external_url(&url("file:///C:/Windows/System32/calc.exe")).is_err());
        assert!(open_external_url(&url("about:blank")).is_err());
    }
}
