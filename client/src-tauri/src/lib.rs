mod customer_credentials;
mod external_links;
mod publish_accounts;
mod video_downloads;
mod viral_audio;
mod viral_cache;
mod viral_decrypt;

use tauri::Manager;

// 升级安装完成后由前端调用。重启能力本可由 plugin-process 提供，但那会为了
// 一个函数多引一个插件；AppHandle::restart 原生等价（终止当前进程并以新
// 版本参数重新拉起），保持外壳依赖面最小。
#[tauri::command]
fn restart_app(app: tauri::AppHandle) -> Result<(), String> {
    app.restart()
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let context = tauri::generate_context!();
    #[cfg(target_os = "macos")]
    let context = {
        let mut context = context;
        // Intel 交叉构建曾丢失平台配置中的更新地址。在插件初始化前应用发行配置，
        // 让两种架构读取同一份经过构建流程校验的地址和公钥。
        if let Some(config) = option_env!("VIDEO_REPLICA_MACOS_UPDATER_CONFIG") {
            context.config_mut().plugins.0.insert(
                "updater".into(),
                serde_json::from_str(config).expect("invalid macOS release updater configuration"),
            );
        }
        context
    };
    tauri::Builder::default()
        .plugin(tauri_plugin_updater::Builder::new().build())
        .manage(video_downloads::VideoDownloads::default())
        .manage(publish_accounts::PublishAccounts::default())
        .invoke_handler(tauri::generate_handler![
            restart_app,
            publish_accounts::list_local_publish_accounts,
            publish_accounts::start_local_publish_login,
            publish_accounts::check_local_publish_login,
            publish_accounts::focus_local_publish_login,
            publish_accounts::cancel_local_publish_login,
            publish_accounts::open_local_publish_account,
            publish_accounts::open_kuaishou_creator,
            publish_accounts::remove_local_publish_account,
            publish_accounts::export_local_publish_account_state,
            customer_credentials::customer_device_instance_id,
            customer_credentials::customer_save_credentials,
            customer_credentials::customer_load_credentials,
            customer_credentials::customer_clear_session_token,
            customer_credentials::customer_clear_all_credentials,
            customer_credentials::customer_save_remembered_login,
            customer_credentials::customer_clear_remembered_login,
            video_downloads::choose_video_download,
            video_downloads::start_video_download,
            video_downloads::cancel_video_download,
            video_downloads::get_video_download_status,
            video_downloads::open_video_download_folder,
            viral_cache::viral_cache_ensure,
            viral_cache::viral_cache_status,
            viral_cache::viral_cache_list,
            viral_cache::viral_cache_delete,
            viral_cache::viral_cache_clear,
            viral_cache::viral_cache_open_folder,
            viral_cache::viral_cache_local_path,
            viral_cache::viral_cache_enforce_limit,
            viral_audio::local_video_extract_audio,
        ])
        .setup(|app| {
            // 缓存根目录落在应用数据目录下，必须在 App 就绪后才能解析，
            // 因此用 manage 而不是在 builder 链上直接构造。
            app.manage(viral_cache::ViralCache::from_app(app.handle())?);
            let main = app
                .config()
                .app
                .windows
                .iter()
                .find(|config| config.label == "main")
                .ok_or("main window configuration is missing")?;
            tauri::WebviewWindowBuilder::from_config(app, main)?
                .on_download(video_downloads::on_download)
                // WebView2 默认取消 window.open 新窗口请求；外链统一交给系统浏览器，
                // 并在应用内拒绝创建新 WebView 窗口。
                .on_new_window(|url, _features| {
                    if let Err(error) = external_links::open_external_url(&url) {
                        eprintln!("external link open failed: {error}");
                    }
                    tauri::webview::NewWindowResponse::Deny
                })
                .build()?;
            Ok(())
        })
        .build(context)
        .expect("failed to build desktop application")
        .run(|app, event| {
            if let tauri::RunEvent::WindowEvent {
                label,
                event: tauri::WindowEvent::Destroyed,
                ..
            } = event
            {
                if label == "main" {
                    publish_accounts::close_all_windows(app);
                }
            }
        });
}
