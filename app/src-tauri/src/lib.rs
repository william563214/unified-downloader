//! Tauri shell for 整合下載器 — spawns the `udl` Python sidecar and forwards JSON-lines.

mod hotkey;

use std::collections::HashMap;
use std::ffi::OsString;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{
    AppHandle, Emitter, Manager, RunEvent, State, WebviewUrl, WebviewWindowBuilder, WindowEvent,
};
use tauri_plugin_shell::process::{CommandChild, CommandEvent};
use tauri_plugin_shell::ShellExt;
use uuid::Uuid;

struct JobState {
    children: Mutex<HashMap<String, CommandChild>>,
}

#[derive(Clone, Serialize)]
struct UdlEventPayload {
    job_id: String,
    line: serde_json::Value,
}

#[derive(Clone, Serialize)]
struct ResolveResult {
    site: Option<String>,
    label: Option<String>,
    kind: Option<String>,
    url: String,
    supported: bool,
    status: Option<String>,
    message: Option<String>,
}

#[derive(Clone, Serialize)]
struct ProbeResult {
    site: Option<String>,
    kind: Option<String>,
    title: Option<String>,
    url: String,
    parts: Vec<serde_json::Value>,
    qualities: Vec<serde_json::Value>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    codecs: Vec<serde_json::Value>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    audio_qualities: Vec<serde_json::Value>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    subtitle_tracks: Vec<serde_json::Value>,
    default_part: Option<i64>,
    default_quality: Option<i64>,
    message: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pagination: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    naming_template: Option<String>,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
struct AppSettings {
    download_dir: String,
    // per-source folder; a missing entry uses download_dir
    #[serde(default)]
    site_dirs: HashMap<String, String>,
    max_concurrent: u32,
    workers: u32,
    ffmpeg_path: String,
    iwara_quality: String,
    iwara_cloudflare_bypass: bool,
    bilibili_quality: String,
    bilibili_part: String,
    #[serde(default = "default_on_duplicate")]
    on_duplicate: String,
    #[serde(default)]
    write_nfo: bool,
    #[serde(default)]
    write_cover: bool,
    #[serde(default)]
    embed_cover: bool,
    #[serde(default = "default_cover_naming")]
    cover_naming: String,
    #[serde(default = "default_site_flags")]
    nfo_sites: HashMap<String, bool>,
    #[serde(default = "default_site_flags")]
    cover_sites: HashMap<String, bool>,
    #[serde(default)]
    name_template: String,
    #[serde(default)]
    site_templates: HashMap<String, String>,
    #[serde(default)]
    type_templates: HashMap<String, String>,
    #[serde(default = "default_name_conflict")]
    name_conflict: String,
    #[serde(default)]
    classification_rules: Vec<serde_json::Value>,
    #[serde(default)]
    site_rules: Vec<serde_json::Value>,
    #[serde(default)]
    extension_rules: Vec<serde_json::Value>,
    // networking v0.5
    #[serde(default)]
    speed_limit: String,
    #[serde(default)]
    job_speed_limit: String,
    #[serde(default = "default_proxy_mode")]
    proxy_mode: String,
    #[serde(default)]
    proxy_url: String,
    #[serde(default)]
    proxy_username: String,
    #[serde(default)]
    user_agent: String,
    // curl_cffi browser impersonation: opt-in / off by default
    #[serde(default)]
    curl_cffi_impersonate: bool,
    #[serde(default = "default_impersonate_target")]
    curl_cffi_impersonate_target: String,
    #[serde(default = "default_request_handler")]
    request_handler: String,
    #[serde(default)]
    aria2_enabled: bool,
    #[serde(default = "default_aria2_rpc_url")]
    aria2_rpc_url: String,
    #[serde(default)]
    aria2_rpc_secret: String,
    // multi-connection segmented (v0.9-A) + AIMD adaptive
    #[serde(default = "default_connections")]
    connections: u32,
    #[serde(default = "default_connections")]
    per_host_connections: u32,
    #[serde(default = "default_global_max_connections")]
    global_max_connections: u32,
    #[serde(default = "default_true")]
    adaptive_concurrency: bool,
    #[serde(default = "default_true")]
    segmented_enabled: bool,
    #[serde(default)]
    segmented_for_sites: bool,
    // fragment backend (v0.10): native | aria2c | ffmpeg
    #[serde(default = "default_external_downloader")]
    external_downloader: String,
    #[serde(default = "default_concurrent_fragments")]
    concurrent_fragments: u32,
    // bilibili CDN / Host (v0.7-B networking)
    #[serde(default)]
    cdn_hosts: String,
    #[serde(default)]
    prefer_cdn: bool,
    #[serde(default)]
    custom_host: String,
    // MEGA built-in (default) or external megatools/MEGAcmd fallback
    #[serde(default = "default_mega_backend")]
    mega_backend: String,
    #[serde(default)]
    mega_tool_path: String,
    // gallery-dl external CLI (GPL-2.0-only subprocess; mere aggregation)
    #[serde(default = "default_true")]
    gallerydl_enabled: bool,
    #[serde(default)]
    gallerydl_tool_path: String,
    #[serde(default)]
    gallerydl_cookies_path: String,
    #[serde(default)]
    gallerydl_options: String,
    #[serde(default)]
    gallerydl_use_archive: bool,
    // yt-dlp external CLI (Unlicense subprocess; mere aggregation)
    #[serde(default = "default_true")]
    ytdlp_enabled: bool,
    #[serde(default)]
    ytdlp_tool_path: String,
    #[serde(default)]
    ytdlp_cookies_path: String,
    #[serde(default)]
    ytdlp_format: String,
    #[serde(default)]
    ytdlp_audio_only: bool,
    #[serde(default)]
    ytdlp_audio_format: String,
    // shell / UX (v0.8)
    #[serde(default)]
    clipboard_watcher: bool,
    // clipboard global hotkeys (off by default; rebindable)
    #[serde(default)]
    hotkey_download_enabled: bool,
    #[serde(default = "hotkey::default_download_binding")]
    hotkey_download_binding: String,
    #[serde(default)]
    hotkey_audio_enabled: bool,
    #[serde(default = "hotkey::default_audio_binding")]
    hotkey_audio_binding: String,
    #[serde(default = "default_true")]
    notifications_enabled: bool,
    #[serde(default)]
    minimize_to_tray: bool,
    #[serde(default = "default_theme_mode")]
    theme_mode: String,
    // Iwara subscription auto sync: minutes between two syncs, 0 = off
    #[serde(default)]
    iwara_auto_sync_minutes: u32,
    // MCP stdio server for AI clients (off by default)
    #[serde(default)]
    mcp_enabled: bool,
    // v0.9-D checksum / post-download hook
    #[serde(default = "default_checksum_auto")]
    checksum_auto: bool,
    #[serde(default)]
    av_hook_enabled: bool,
    #[serde(default)]
    av_hook_preset: String,
    #[serde(default)]
    av_hook_command: String,
    #[serde(default = "default_av_hook_timeout")]
    av_hook_timeout: u32,
    // auto-extract ZIP after download (default off)
    #[serde(default)]
    auto_extract_zip: bool,
    #[serde(default = "default_extract_to")]
    extract_to: String,
    #[serde(default)]
    extract_delete_zip: bool,
    #[serde(default = "default_extract_max_uncompressed")]
    extract_max_uncompressed: u64,
    #[serde(default = "default_extract_max_ratio")]
    extract_max_ratio: f64,
    #[serde(default = "default_true")]
    extract_promote_password: bool,
    // v0.10 ordered postprocessor chain
    #[serde(default = "default_pp_order")]
    pp_order: Vec<String>,
    #[serde(default)]
    move_template: String,
    #[serde(default)]
    exec_enabled: bool,
    #[serde(default)]
    exec_cmd: String,
    #[serde(default = "default_av_hook_timeout")]
    exec_timeout: u32,
    #[serde(default)]
    outtmpl_na_placeholder: String,
}

fn default_true() -> bool {
    true
}

fn default_theme_mode() -> String {
    "system".into()
}

fn default_checksum_auto() -> bool {
    true
}

fn default_av_hook_timeout() -> u32 {
    120
}

fn default_extract_to() -> String {
    "subfolder".into()
}

fn default_extract_max_uncompressed() -> u64 {
    4 * 1024 * 1024 * 1024
}

fn default_extract_max_ratio() -> f64 {
    100.0
}

fn default_pp_order() -> Vec<String> {
    vec![
        "checksum".into(),
        "av".into(),
        "extract".into(),
        "nfo".into(),
        "cover".into(),
        "move".into(),
        "exec".into(),
    ]
}

fn default_on_duplicate() -> String {
    "skip".into()
}

fn default_cover_naming() -> String {
    "poster".into()
}

fn default_name_conflict() -> String {
    "rename".into()
}

fn default_proxy_mode() -> String {
    "none".into()
}

fn default_impersonate_target() -> String {
    "chrome".into()
}

fn default_request_handler() -> String {
    "auto".into()
}

fn default_external_downloader() -> String {
    "native".into()
}

fn default_concurrent_fragments() -> u32 {
    1
}

fn default_aria2_rpc_url() -> String {
    "http://127.0.0.1:6800/jsonrpc".into()
}

fn default_mega_backend() -> String {
    "builtin".into()
}

fn default_connections() -> u32 {
    8
}

fn default_global_max_connections() -> u32 {
    24
}

fn default_site_flags() -> HashMap<String, bool> {
    let mut map = HashMap::new();
    for site in [
        "gofile",
        "bunkr",
        "filester",
        "iwara",
        "bilibili",
        "mega",
        "gallerydl",
        "ytdlp",
        "direct",
    ] {
        map.insert(site.into(), true);
    }
    map
}

fn sites_cli_list(flags: &HashMap<String, bool>) -> String {
    let sites = [
        "gofile",
        "bunkr",
        "filester",
        "iwara",
        "bilibili",
        "mega",
        "gallerydl",
        "ytdlp",
        "direct",
    ];
    let enabled: Vec<&str> = sites
        .iter()
        .copied()
        .filter(|s| *flags.get(*s).unwrap_or(&true))
        .collect();
    let disabled: Vec<&str> = sites
        .iter()
        .copied()
        .filter(|s| !*flags.get(*s).unwrap_or(&true))
        .collect();
    if enabled.len() == sites.len() {
        return "all".into();
    }
    if enabled.is_empty() {
        return "none".into();
    }
    if disabled.len() <= enabled.len() {
        let mut parts = vec!["all".to_string()];
        for site in disabled {
            parts.push(format!("-{site}"));
        }
        return parts.join(",");
    }
    enabled.join(",")
}

impl Default for AppSettings {
    fn default() -> Self {
        Self {
            download_dir: String::new(),
            site_dirs: HashMap::new(),
            max_concurrent: 2,
            workers: 3,
            ffmpeg_path: String::new(),
            iwara_quality: "Source".into(),
            iwara_cloudflare_bypass: false,
            bilibili_quality: String::new(),
            bilibili_part: "all".into(),
            on_duplicate: default_on_duplicate(),
            write_nfo: false,
            write_cover: false,
            embed_cover: false,
            cover_naming: default_cover_naming(),
            nfo_sites: default_site_flags(),
            cover_sites: default_site_flags(),
            name_template: String::new(),
            site_templates: HashMap::new(),
            type_templates: HashMap::new(),
            name_conflict: default_name_conflict(),
            classification_rules: Vec::new(),
            site_rules: Vec::new(),
            extension_rules: Vec::new(),
            speed_limit: String::new(),
            job_speed_limit: String::new(),
            proxy_mode: default_proxy_mode(),
            proxy_url: String::new(),
            proxy_username: String::new(),
            user_agent: String::new(),
            curl_cffi_impersonate: false,
            curl_cffi_impersonate_target: default_impersonate_target(),
            request_handler: default_request_handler(),
            aria2_enabled: false,
            aria2_rpc_url: default_aria2_rpc_url(),
            aria2_rpc_secret: String::new(),
            connections: default_connections(),
            per_host_connections: default_connections(),
            global_max_connections: default_global_max_connections(),
            adaptive_concurrency: true,
            segmented_enabled: true,
            segmented_for_sites: false,
            external_downloader: default_external_downloader(),
            concurrent_fragments: default_concurrent_fragments(),
            cdn_hosts: String::new(),
            prefer_cdn: false,
            custom_host: String::new(),
            mega_backend: default_mega_backend(),
            mega_tool_path: String::new(),
            gallerydl_enabled: true,
            gallerydl_tool_path: String::new(),
            gallerydl_cookies_path: String::new(),
            gallerydl_options: String::new(),
            gallerydl_use_archive: false,
            ytdlp_enabled: true,
            ytdlp_tool_path: String::new(),
            ytdlp_cookies_path: String::new(),
            ytdlp_format: String::new(),
            ytdlp_audio_only: false,
            ytdlp_audio_format: String::new(),
            clipboard_watcher: false,
            hotkey_download_enabled: false,
            hotkey_download_binding: hotkey::default_download_binding(),
            hotkey_audio_enabled: false,
            hotkey_audio_binding: hotkey::default_audio_binding(),
            notifications_enabled: true,
            minimize_to_tray: false,
            theme_mode: default_theme_mode(),
            iwara_auto_sync_minutes: 0,
            mcp_enabled: false,
            checksum_auto: default_checksum_auto(),
            av_hook_enabled: false,
            av_hook_preset: String::new(),
            av_hook_command: String::new(),
            av_hook_timeout: default_av_hook_timeout(),
            auto_extract_zip: false,
            extract_to: default_extract_to(),
            extract_delete_zip: false,
            extract_max_uncompressed: default_extract_max_uncompressed(),
            extract_max_ratio: default_extract_max_ratio(),
            extract_promote_password: true,
            pp_order: default_pp_order(),
            move_template: String::new(),
            exec_enabled: false,
            exec_cmd: String::new(),
            exec_timeout: default_av_hook_timeout(),
            outtmpl_na_placeholder: String::new(),
        }
    }
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct FfmpegStatus {
    found: bool,
    path: Option<String>,
    source: Option<String>,
    platform: String,
    provision_supported: bool,
    message: String,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct YtdlpStatus {
    found: bool,
    path: Option<String>,
    source: Option<String>,
    version: Option<String>,
    platform: String,
    provision_supported: bool,
    message: String,
    latest_version: Option<String>,
    update_available: Option<bool>,
}

fn core_dir(app: &AppHandle) -> PathBuf {
    // repo layout: app/src-tauri -> ../../core
    if let Ok(cwd) = std::env::current_dir() {
        let candidate = cwd.join("../core");
        if candidate.join("udl").is_dir() {
            return candidate;
        }
        let candidate = cwd.join("../../core");
        if candidate.join("udl").is_dir() {
            return candidate;
        }
    }
    if let Ok(res) = app.path().resource_dir() {
        return res;
    }
    PathBuf::from(".")
}

fn app_data_dir(app: &AppHandle) -> Result<PathBuf, String> {
    app.path()
        .app_data_dir()
        .map_err(|e| format!("app data dir: {e}"))
}

fn settings_path(app: &AppHandle) -> Result<PathBuf, String> {
    Ok(app_data_dir(app)?.join("settings.json"))
}

fn ffmpeg_install_dir(app: &AppHandle) -> Result<PathBuf, String> {
    Ok(app_data_dir(app)?.join("ffmpeg"))
}

fn ytdlp_install_dir(app: &AppHandle) -> Result<PathBuf, String> {
    Ok(app_data_dir(app)?.join("yt-dlp"))
}

fn load_settings_file(app: &AppHandle) -> AppSettings {
    let Ok(path) = settings_path(app) else {
        return AppSettings::default();
    };
    let Ok(raw) = fs::read_to_string(path) else {
        return AppSettings::default();
    };
    serde_json::from_str(&raw).unwrap_or_default()
}

fn use_sidecar_binary() -> bool {
    // Prefer packaged sidecar unless UDL_DEV=1
    std::env::var("UDL_DEV").ok().as_deref() != Some("1")
        && std::env::var("UDL_FORCE_SIDECAR").ok().as_deref() != Some("0")
}

fn append_proxy_ua_args(args: &mut Vec<String>, settings: &AppSettings) {
    let mode = settings.proxy_mode.trim().to_lowercase();
    let mode = match mode.as_str() {
        "system" | "custom" => mode,
        _ => "none".into(),
    };
    args.push("--proxy-mode".into());
    args.push(mode.clone());
    if mode == "custom" {
        let proxy = settings.proxy_url.trim();
        if !proxy.is_empty() {
            args.push("--proxy".into());
            args.push(proxy.to_string());
        }
        let user = settings.proxy_username.trim();
        if !user.is_empty() {
            args.push("--proxy-user".into());
            args.push(user.to_string());
        }
    }
    let ua = settings.user_agent.trim();
    if !ua.is_empty() {
        args.push("--user-agent".into());
        args.push(ua.to_string());
    }
    let handler = settings.request_handler.trim().to_lowercase();
    let handler = match handler.as_str() {
        "requests" | "urllib" | "curl_cffi" => handler,
        _ => "auto".into(),
    };
    if handler != "auto" {
        args.push("--request-handler".into());
        args.push(handler);
    }
    if settings.curl_cffi_impersonate {
        args.push("--impersonate".into());
        let target = settings.curl_cffi_impersonate_target.trim();
        if !target.is_empty() {
            args.push(target.to_string());
        }
    }
}

fn append_gallerydl_args(args: &mut Vec<String>, settings: &AppSettings) {
    if !settings.gallerydl_enabled {
        args.push("--no-gallerydl".into());
    }
    let tool = settings.gallerydl_tool_path.trim();
    if !tool.is_empty() {
        args.push("--gallerydl-tool".into());
        args.push(tool.to_string());
    }
    let cookies = settings.gallerydl_cookies_path.trim();
    if !cookies.is_empty() {
        args.push("--gallerydl-cookies".into());
        args.push(cookies.to_string());
    }
    for line in settings.gallerydl_options.split('\n') {
        let opt = line.trim();
        if opt.is_empty() {
            continue;
        }
        args.push("--gallerydl-option".into());
        args.push(opt.to_string());
    }
    if settings.gallerydl_use_archive {
        args.push("--gallerydl-archive".into());
    }
}

fn append_ytdlp_args(args: &mut Vec<String>, settings: &AppSettings) {
    if !settings.ytdlp_enabled {
        args.push("--no-ytdlp".into());
    }
    let tool = settings.ytdlp_tool_path.trim();
    if !tool.is_empty() {
        args.push("--ytdlp-tool".into());
        args.push(tool.to_string());
    }
    let cookies = settings.ytdlp_cookies_path.trim();
    if !cookies.is_empty() {
        args.push("--ytdlp-cookies".into());
        args.push(cookies.to_string());
    }
    let format = settings.ytdlp_format.trim();
    if !format.is_empty() {
        args.push("--ytdlp-format".into());
        args.push(format.to_string());
    }
    if settings.ytdlp_audio_only {
        args.push("--ytdlp-audio-only".into());
    }
    let audio_format = settings.ytdlp_audio_format.trim();
    if !audio_format.is_empty() {
        args.push("--ytdlp-audio-format".into());
        args.push(audio_format.to_string());
    }
}

fn append_network_args(
    args: &mut Vec<String>,
    settings: &AppSettings,
    speed_limit_override: Option<&str>,
) {
    append_proxy_ua_args(args, settings);
    let override_speed = speed_limit_override
        .map(str::trim)
        .filter(|s| !s.is_empty());
    let speed = override_speed.unwrap_or_else(|| settings.speed_limit.trim());
    if !speed.is_empty() {
        args.push("--speed-limit".into());
        args.push(speed.to_string());
    }
    let job_speed = settings.job_speed_limit.trim();
    if !job_speed.is_empty() {
        args.push("--job-speed-limit".into());
        args.push(job_speed.to_string());
    }
    if settings.aria2_enabled {
        args.push("--aria2".into());
        let rpc = settings.aria2_rpc_url.trim();
        if !rpc.is_empty() {
            args.push("--aria2-rpc".into());
            args.push(rpc.to_string());
        }
        let secret = settings.aria2_rpc_secret.trim();
        if !secret.is_empty() {
            args.push("--aria2-secret".into());
            args.push(secret.to_string());
        }
    }
    let conns = settings.connections.max(1).min(32);
    args.push("--connections".into());
    args.push(conns.to_string());
    let per_host = settings.per_host_connections.max(1).min(32);
    args.push("--per-host-connections".into());
    args.push(per_host.to_string());
    let global_max = settings.global_max_connections.max(1).min(128);
    args.push("--global-max-connections".into());
    args.push(global_max.to_string());
    if settings.adaptive_concurrency {
        args.push("--adaptive-concurrency".into());
    } else {
        args.push("--no-adaptive-concurrency".into());
    }
    if !settings.segmented_enabled {
        args.push("--no-segmented".into());
    }
    if settings.segmented_for_sites {
        args.push("--segmented-for-sites".into());
    }
    let ext = settings.external_downloader.trim().to_ascii_lowercase();
    if matches!(ext.as_str(), "aria2c" | "ffmpeg" | "native") {
        args.push("--external-downloader".into());
        args.push(ext);
    }
    let frags = settings.concurrent_fragments.max(1).min(32);
    args.push("--concurrent-fragments".into());
    args.push(frags.to_string());
    let cdn = settings.cdn_hosts.trim();
    if !cdn.is_empty() {
        args.push("--cdn-hosts".into());
        args.push(cdn.to_string());
    }
    if settings.prefer_cdn {
        args.push("--prefer-cdn".into());
    }
    let host = settings.custom_host.trim();
    if !host.is_empty() {
        args.push("--custom-host".into());
        args.push(host.to_string());
    }
}

fn bundled_gallerydl_path(app: &AppHandle) -> Option<PathBuf> {
    // Tauri externalBin sibling of udl sidecar (mere aggregation)
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            for name in ["gallery-dl", "gallery-dl.exe"] {
                let candidate = dir.join(name);
                if candidate.is_file() {
                    return Some(candidate);
                }
            }
            if let Ok(entries) = fs::read_dir(dir) {
                for entry in entries.flatten() {
                    let path = entry.path();
                    let fname = path
                        .file_name()
                        .and_then(|s| s.to_str())
                        .unwrap_or_default();
                    if fname.starts_with("gallery-dl-") && path.is_file() {
                        return Some(path);
                    }
                }
            }
        }
    }
    if let Ok(res) = app.path().resource_dir() {
        for name in ["gallery-dl", "gallery-dl.exe"] {
            let candidate = res.join(name);
            if candidate.is_file() {
                return Some(candidate);
            }
        }
        let nested = res.join("gallery-dl").join(if cfg!(target_os = "windows") {
            "gallery-dl.exe"
        } else {
            "gallery-dl"
        });
        if nested.is_file() {
            return Some(nested);
        }
    }
    None
}

fn spawn_udl(
    app: &AppHandle,
    args: Vec<String>,
) -> Result<(tauri::async_runtime::Receiver<CommandEvent>, CommandChild), String> {
    // FFmpeg path is passed via --ffmpeg from start_download / ffmpeg_status
    // Managed install dir matches tauri app_data_dir/ffmpeg (Python app_data_name)
    let shell = app.shell();
    let settings = load_settings_file(app);
    let mut env_pairs: Vec<(String, String)> = Vec::new();
    // the core checks which proxy the stored password belongs to
    if let Ok(path) = settings_path(app) {
        env_pairs.push((
            "UDL_APP_SETTINGS".into(),
            path.to_string_lossy().into_owned(),
        ));
    }
    let tool_setting = settings.gallerydl_tool_path.trim();
    if !tool_setting.is_empty() {
        env_pairs.push(("UDL_GALLERY_DL".into(), tool_setting.to_string()));
    } else if let Some(bundled) = bundled_gallerydl_path(app) {
        env_pairs.push((
            "UDL_GALLERY_DL".into(),
            bundled.to_string_lossy().into_owned(),
        ));
    }
    if !settings.gallerydl_enabled {
        env_pairs.push(("UDL_GALLERY_DL_ENABLED".into(), "0".into()));
    }
    let ytdlp_tool = settings.ytdlp_tool_path.trim();
    if !ytdlp_tool.is_empty() {
        env_pairs.push(("UDL_YTDLP".into(), ytdlp_tool.to_string()));
    }
    if !settings.ytdlp_enabled {
        env_pairs.push(("UDL_YTDLP_ENABLED".into(), "0".into()));
    }
    if let Ok(dir) = ytdlp_install_dir(app) {
        env_pairs.push((
            "UDL_YTDLP_DIR".into(),
            dir.to_string_lossy().into_owned(),
        ));
    }

    if use_sidecar_binary() {
        match shell.sidecar("udl") {
            Ok(cmd) => {
                // the sidecar is a PyInstaller onefile: the real process is a
                // child of the bootloader, so kill must reach the whole group
                let mut cmd = cmd.args(args).set_process_group(true);
                for (k, v) in &env_pairs {
                    cmd = cmd.env(k, v);
                }
                return cmd
                    .spawn()
                    .map_err(|e| format!("spawn sidecar udl: {e}"));
            }
            Err(e) => {
                // Fall through to uv in development when binaries/ are missing
                eprintln!("sidecar unavailable ({e}); falling back to uv run");
            }
        }
    }

    let core = core_dir(app);
    let mut full_args = vec![
        "run".into(),
        "--directory".into(),
        core.to_string_lossy().into_owned(),
        "udl".into(),
    ];
    full_args.extend(args);
    let mut cmd = shell
        .command("uv")
        .args(full_args)
        .set_process_group(true);
    for (k, v) in &env_pairs {
        cmd = cmd.env(k, v);
    }
    cmd.spawn()
        .map_err(|e| format!("spawn uv udl: {e}"))
}

async fn collect_stdout_json(
    rx: &mut tauri::async_runtime::Receiver<CommandEvent>,
) -> Result<(String, String, Option<i32>), String> {
    let mut stdout = String::new();
    let mut stderr = String::new();
    let mut code = None;
    while let Some(event) = rx.recv().await {
        match event {
            CommandEvent::Stdout(line) => {
                stdout.push_str(&String::from_utf8_lossy(&line));
            }
            CommandEvent::Stderr(line) => {
                stderr.push_str(&String::from_utf8_lossy(&line));
            }
            CommandEvent::Error(err) => return Err(err),
            CommandEvent::Terminated(payload) => {
                code = payload.code;
                break;
            }
            _ => {}
        }
    }
    Ok((stdout, stderr, code))
}

#[tauri::command]
fn get_settings(app: AppHandle) -> Result<AppSettings, String> {
    Ok(load_settings_file(&app))
}

fn naming_config_path(app: &AppHandle) -> Result<PathBuf, String> {
    Ok(app_data_dir(app)?.join("udl.config.json"))
}

fn settings_to_udl_config(settings: &AppSettings) -> serde_json::Value {
    serde_json::json!({
        "name_template": settings.name_template,
        "site_templates": settings.site_templates,
        "type_templates": settings.type_templates,
        "name_conflict": settings.name_conflict,
        "outtmpl_na_placeholder": settings.outtmpl_na_placeholder,
        "rules": settings.classification_rules,
        "site_rules": settings.site_rules,
        "extension_rules": settings.extension_rules,
        "checksum_auto": settings.checksum_auto,
        "post_cmd_enabled": settings.av_hook_enabled,
        "post_cmd": settings.av_hook_command,
        "post_cmd_preset": settings.av_hook_preset,
        "post_cmd_timeout": settings.av_hook_timeout,
        "auto_extract_zip": settings.auto_extract_zip,
        "extract_to": settings.extract_to,
        "extract_delete_zip": settings.extract_delete_zip,
        "extract_max_uncompressed": settings.extract_max_uncompressed,
        "extract_max_ratio": settings.extract_max_ratio,
        "extract_promote_password": settings.extract_promote_password,
        "pp_order": settings.pp_order,
        "move_template": settings.move_template,
        "exec_enabled": settings.exec_enabled,
        "exec_cmd": settings.exec_cmd,
        "exec_timeout": settings.exec_timeout,
    })
}

#[tauri::command]
fn save_settings(app: AppHandle, settings: AppSettings) -> Result<AppSettings, String> {
    let mut settings = settings;
    if settings.max_concurrent == 0 {
        settings.max_concurrent = 1;
    }
    if settings.max_concurrent > 8 {
        settings.max_concurrent = 8;
    }
    if settings.workers == 0 {
        settings.workers = 1;
    }
    if settings.workers > 16 {
        settings.workers = 16;
    }
    if settings.connections == 0 {
        settings.connections = 1;
    }
    if settings.connections > 32 {
        settings.connections = 32;
    }
    if settings.per_host_connections == 0 {
        settings.per_host_connections = settings.connections;
    }
    if settings.per_host_connections > 32 {
        settings.per_host_connections = 32;
    }
    if settings.global_max_connections == 0 {
        settings.global_max_connections = 1;
    }
    if settings.global_max_connections > 128 {
        settings.global_max_connections = 128;
    }
    let conflict = settings.name_conflict.trim();
    settings.name_conflict = match conflict {
        "overwrite" | "error" | "rename" => conflict.to_string(),
        _ => default_name_conflict(),
    };
    let mode = settings.proxy_mode.trim().to_lowercase();
    settings.proxy_mode = match mode.as_str() {
        "system" | "custom" => mode,
        _ => "none".into(),
    };
    let theme = settings.theme_mode.trim().to_lowercase();
    settings.theme_mode = match theme.as_str() {
        "light" | "dark" | "system" => theme,
        _ => default_theme_mode(),
    };
    if settings.aria2_rpc_url.trim().is_empty() {
        settings.aria2_rpc_url = default_aria2_rpc_url();
    }
    let ext = settings.external_downloader.trim().to_ascii_lowercase();
    settings.external_downloader = match ext.as_str() {
        "aria2c" | "ffmpeg" | "native" => ext,
        _ => default_external_downloader(),
    };
    if settings.concurrent_fragments == 0 {
        settings.concurrent_fragments = 1;
    }
    if settings.concurrent_fragments > 32 {
        settings.concurrent_fragments = 32;
    }
    settings.hotkey_download_binding = hotkey::normalize_binding(
        &settings.hotkey_download_binding,
        &hotkey::default_download_binding(),
    );
    settings.hotkey_audio_binding = hotkey::normalize_binding(
        &settings.hotkey_audio_binding,
        &hotkey::default_audio_binding(),
    );
    let path = settings_path(&app)?;
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(|e| e.to_string())?;
    }
    let raw = serde_json::to_string_pretty(&settings).map_err(|e| e.to_string())?;
    fs::write(&path, raw).map_err(|e| e.to_string())?;
    // mirror naming/rules into core config for CLI parity
    let cfg_path = naming_config_path(&app)?;
    let cfg_raw =
        serde_json::to_string_pretty(&settings_to_udl_config(&settings)).map_err(|e| e.to_string())?;
    fs::write(&cfg_path, cfg_raw).map_err(|e| e.to_string())?;
    // rebind global clipboard hotkeys after settings persist
    let _ = hotkey::reregister(&app);
    Ok(settings)
}

#[tauri::command]
async fn set_proxy_password(app: AppHandle, password: String) -> Result<(), String> {
    // store via udl secrets so Python keyring backend stays the single source
    let args = vec![
        "secrets".into(),
        "set".into(),
        "proxy.custom".into(),
        password,
    ];
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (_stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 {
        return Err(format!("store proxy password failed: {stderr}"));
    }
    Ok(())
}

#[tauri::command]
async fn clear_proxy_password(app: AppHandle) -> Result<(), String> {
    let args = vec!["secrets".into(), "delete".into(), "proxy.custom".into()];
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (_stdout, _stderr, _code) = collect_stdout_json(&mut rx).await?;
    Ok(())
}

#[tauri::command]
async fn set_zip_password(
    app: AppHandle,
    password: String,
    label: Option<String>,
) -> Result<serde_json::Value, String> {
    // append to ordered password table in udl.secrets; never logged
    let mut args = vec![
        "zip-passwords".into(),
        "add".into(),
        "--json".into(),
        password,
    ];
    if let Some(lbl) = label.filter(|s| !s.trim().is_empty()) {
        args.push("--label".into());
        args.push(lbl);
    }
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 {
        return Err(format!("store zip password failed: {stderr}"));
    }
    serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse zip-passwords add: {e}; raw={stdout}"))
}

#[tauri::command]
async fn clear_zip_password(app: AppHandle) -> Result<serde_json::Value, String> {
    let args = vec!["zip-passwords".into(), "clear".into(), "--json".into()];
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 {
        return Err(format!("clear zip passwords failed: {stderr}"));
    }
    serde_json::from_str(stdout.trim()).or_else(|_| Ok(serde_json::json!({"ok": true})))
}

#[tauri::command]
async fn zip_passwords_list(app: AppHandle) -> Result<serde_json::Value, String> {
    let args = vec!["zip-passwords".into(), "list".into(), "--json".into()];
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 {
        return Err(format!("zip-passwords list failed: {stderr}"));
    }
    serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse zip-passwords list: {e}; raw={stdout}"))
}

#[tauri::command]
async fn zip_passwords_add(
    app: AppHandle,
    password: String,
    label: Option<String>,
) -> Result<serde_json::Value, String> {
    set_zip_password(app, password, label).await
}

#[tauri::command]
async fn zip_passwords_update(
    app: AppHandle,
    id: String,
    password: Option<String>,
    label: Option<String>,
) -> Result<serde_json::Value, String> {
    let mut args = vec![
        "zip-passwords".into(),
        "set".into(),
        id,
        "--json".into(),
    ];
    if let Some(pw) = password.filter(|s| !s.is_empty()) {
        args.push("--password".into());
        args.push(pw);
    }
    if let Some(lbl) = label {
        args.push("--label".into());
        args.push(lbl);
    }
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 {
        return Err(format!("zip-passwords set failed: {stderr}"));
    }
    serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse zip-passwords set: {e}; raw={stdout}"))
}

#[tauri::command]
async fn zip_passwords_remove(app: AppHandle, id: String) -> Result<serde_json::Value, String> {
    let args = vec![
        "zip-passwords".into(),
        "remove".into(),
        id,
        "--json".into(),
    ];
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 {
        return Err(format!("zip-passwords remove failed: {stderr}"));
    }
    serde_json::from_str(stdout.trim()).or_else(|_| Ok(serde_json::json!({"ok": true})))
}

#[tauri::command]
async fn zip_passwords_reorder(
    app: AppHandle,
    ids: Vec<String>,
) -> Result<serde_json::Value, String> {
    let joined = ids
        .into_iter()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join(",");
    let args = vec![
        "zip-passwords".into(),
        "reorder".into(),
        joined,
        "--json".into(),
    ];
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 {
        return Err(format!("zip-passwords reorder failed: {stderr}"));
    }
    serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse zip-passwords reorder: {e}; raw={stdout}"))
}

async fn run_bili_login_json(
    app: &AppHandle,
    mut extra: Vec<String>,
) -> Result<serde_json::Value, String> {
    let mut args = vec!["bili".into(), "login".into()];
    args.append(&mut extra);
    args.push("--json".into());
    let settings = load_settings_file(app);
    append_proxy_ua_args(&mut args, &settings);
    let (mut rx, _child) = spawn_udl(app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 && stdout.trim().is_empty() {
        return Err(format!("udl bili login exited {:?}: {stderr}", code));
    }
    let value: serde_json::Value = serde_json::from_str(stdout.trim()).map_err(|e| {
        format!("parse bili login JSON: {e}; raw={stdout}; err={stderr}")
    })?;
    if let Some(err) = value.get("error").and_then(|v| v.as_str()) {
        return Err(err.to_string());
    }
    Ok(value)
}

#[tauri::command]
async fn bili_login_status(app: AppHandle) -> Result<serde_json::Value, String> {
    // status exit 1 when logged out is OK — still return JSON profile
    let mut args = vec![
        "bili".into(),
        "login".into(),
        "status".into(),
        "--json".into(),
    ];
    let settings = load_settings_file(&app);
    append_proxy_ua_args(&mut args, &settings);
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, _code) = collect_stdout_json(&mut rx).await?;
    serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse login status: {e}; raw={stdout}; err={stderr}"))
}

#[tauri::command]
async fn bili_login_qr(app: AppHandle) -> Result<serde_json::Value, String> {
    run_bili_login_json(&app, vec!["qr".into()]).await
}

#[tauri::command]
async fn bili_login_qr_poll(app: AppHandle, key: String) -> Result<serde_json::Value, String> {
    run_bili_login_json(
        &app,
        vec!["qr-poll".into(), "--key".into(), key],
    )
    .await
}

#[tauri::command]
async fn bili_login_cookie(app: AppHandle, text: String) -> Result<serde_json::Value, String> {
    run_bili_login_json(
        &app,
        vec!["cookie".into(), "--text".into(), text],
    )
    .await
}

#[tauri::command]
async fn bili_login_refresh(app: AppHandle) -> Result<serde_json::Value, String> {
    run_bili_login_json(&app, vec!["refresh".into()]).await
}

#[tauri::command]
async fn bili_login_logout(app: AppHandle) -> Result<serde_json::Value, String> {
    run_bili_login_json(&app, vec!["logout".into()]).await
}

#[tauri::command]
async fn bili_login_sms_captcha(app: AppHandle) -> Result<serde_json::Value, String> {
    run_bili_login_json(&app, vec!["sms-captcha".into()]).await
}

#[tauri::command]
async fn bili_login_sms_send(
    app: AppHandle,
    tel: String,
    cid: Option<String>,
    token: String,
    challenge: String,
    validate: String,
    seccode: String,
) -> Result<serde_json::Value, String> {
    run_bili_login_json(
        &app,
        vec![
            "sms-send".into(),
            "--tel".into(),
            tel,
            "--cid".into(),
            cid.unwrap_or_else(|| "86".into()),
            "--token".into(),
            token,
            "--challenge".into(),
            challenge,
            "--validate".into(),
            validate,
            "--seccode".into(),
            seccode,
        ],
    )
    .await
}

#[tauri::command]
async fn bili_login_sms(
    app: AppHandle,
    tel: String,
    code: String,
    captcha_key: String,
    cid: Option<String>,
) -> Result<serde_json::Value, String> {
    run_bili_login_json(
        &app,
        vec![
            "sms".into(),
            "--tel".into(),
            tel,
            "--cid".into(),
            cid.unwrap_or_else(|| "86".into()),
            "--code".into(),
            code,
            "--captcha-key".into(),
            captcha_key,
        ],
    )
    .await
}

#[tauri::command]
async fn open_geetest_window(
    app: AppHandle,
    gt: String,
    challenge: String,
    token: String,
) -> Result<(), String> {
    let gt = gt.trim().to_string();
    let challenge = challenge.trim().to_string();
    let token = token.trim().to_string();
    if gt.is_empty() || challenge.is_empty() {
        return Err("gt and challenge required".into());
    }
    // close previous geetest window if any
    if let Some(existing) = app.get_webview_window("geetest") {
        let _ = existing.close();
    }
    let query = format!(
        "gt={}&challenge={}&token={}",
        urlencoding_encode(&gt),
        urlencoding_encode(&challenge),
        urlencoding_encode(&token)
    );
    let path = format!("geetest.html?{query}");
    WebviewWindowBuilder::new(&app, "geetest", WebviewUrl::App(path.into()))
        .title("Bilibili GeeTest")
        .inner_size(440.0, 520.0)
        .resizable(true)
        .build()
        .map_err(|e| format!("open geetest window: {e}"))?;
    Ok(())
}

#[tauri::command]
fn close_geetest_window(app: AppHandle) -> Result<(), String> {
    if let Some(existing) = app.get_webview_window("geetest") {
        existing.close().map_err(|e| format!("close geetest: {e}"))?;
    }
    Ok(())
}

fn urlencoding_encode(value: &str) -> String {
    let mut out = String::with_capacity(value.len() * 3);
    for b in value.as_bytes() {
        match *b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(*b as char);
            }
            _ => out.push_str(&format!("%{b:02X}")),
        }
    }
    out
}

#[tauri::command]
fn get_app_paths(app: AppHandle) -> Result<serde_json::Value, String> {
    Ok(serde_json::json!({
        "appData": app_data_dir(&app)?.to_string_lossy(),
        "ffmpegDir": ffmpeg_install_dir(&app)?.to_string_lossy(),
        "ytdlpDir": ytdlp_install_dir(&app)?.to_string_lossy(),
        "settings": settings_path(&app)?.to_string_lossy(),
    }))
}

/// Resolve how AI clients should launch `udl mcp` (stdio only).
fn udl_mcp_launch(app: &AppHandle) -> (String, Vec<String>) {
    if !use_sidecar_binary() {
        let core = core_dir(app);
        return (
            "uv".into(),
            vec![
                "run".into(),
                "--directory".into(),
                core.to_string_lossy().into_owned(),
                "udl".into(),
                "mcp".into(),
            ],
        );
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            for name in [
                "udl",
                "udl.exe",
                "udl-x86_64-pc-windows-msvc.exe",
                "udl-aarch64-apple-darwin",
                "udl-x86_64-apple-darwin",
                "udl-x86_64-unknown-linux-gnu",
                "udl-aarch64-unknown-linux-gnu",
            ] {
                let candidate = dir.join(name);
                if candidate.is_file() {
                    return (
                        candidate.to_string_lossy().into_owned(),
                        vec!["mcp".into()],
                    );
                }
            }
            // Tauri externalBin often lives beside the app binary as udl-<triple>
            if let Ok(entries) = fs::read_dir(dir) {
                for entry in entries.flatten() {
                    let path = entry.path();
                    let fname = path
                        .file_name()
                        .and_then(|s| s.to_str())
                        .unwrap_or("")
                        .to_ascii_lowercase();
                    if fname.starts_with("udl")
                        && (fname == "udl"
                            || fname == "udl.exe"
                            || fname.contains("apple-darwin")
                            || fname.contains("windows-msvc")
                            || fname.contains("unknown-linux"))
                        && path.is_file()
                    {
                        return (path.to_string_lossy().into_owned(), vec!["mcp".into()]);
                    }
                }
            }
        }
    }
    ("udl".into(), vec!["mcp".into()])
}

#[tauri::command]
fn get_mcp_client_config(app: AppHandle) -> Result<serde_json::Value, String> {
    let settings = load_settings_file(&app);
    let (command, args) = udl_mcp_launch(&app);
    let server = serde_json::json!({
        "command": command,
        "args": args,
    });
    let claude = serde_json::json!({
        "mcpServers": {
            "unified-downloader": server,
        }
    });
    let cursor = serde_json::json!({
        "mcpServers": {
            "unified-downloader": server,
        }
    });
    Ok(serde_json::json!({
        "enabled": settings.mcp_enabled,
        "transport": "stdio",
        "claudeDesktop": claude,
        "cursor": cursor,
        "snippet": serde_json::to_string_pretty(&claude).unwrap_or_default(),
        "note": "stdio only; enable MCP in settings before connecting. Never exposes credentials.",
    }))
}

#[tauri::command]
async fn page_scan(
    app: AppHandle,
    url: String,
    ext: Option<String>,
    types: Option<String>,
    size_min: Option<String>,
    size_max: Option<String>,
    regex: Option<String>,
    glob: Option<String>,
    same_domain: Option<bool>,
    include_images: Option<bool>,
    no_head: Option<bool>,
) -> Result<serde_json::Value, String> {
    let settings = load_settings_file(&app);
    let mut args = vec!["page".into(), url, "--json".into()];
    if let Some(v) = ext.filter(|s| !s.trim().is_empty()) {
        args.push("--ext".into());
        args.push(v);
    }
    if let Some(v) = types.filter(|s| !s.trim().is_empty()) {
        args.push("--type".into());
        args.push(v);
    }
    if let Some(v) = size_min.filter(|s| !s.trim().is_empty()) {
        args.push("--size-min".into());
        args.push(v);
    }
    if let Some(v) = size_max.filter(|s| !s.trim().is_empty()) {
        args.push("--size-max".into());
        args.push(v);
    }
    if let Some(v) = regex.filter(|s| !s.trim().is_empty()) {
        args.push("--regex".into());
        args.push(v);
    }
    if let Some(v) = glob.filter(|s| !s.trim().is_empty()) {
        args.push("--glob".into());
        args.push(v);
    }
    if same_domain.unwrap_or(false) {
        args.push("--same-domain".into());
    }
    if include_images.unwrap_or(false) {
        args.push("--images".into());
    }
    if no_head.unwrap_or(false) {
        args.push("--no-head".into());
    }
    append_proxy_ua_args(&mut args, &settings);
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 && stdout.trim().is_empty() {
        return Err(format!("udl page exited {:?}: {stderr}", code));
    }
    // page --json may emit JSON-lines; take last non-empty line
    let line = stdout
        .lines()
        .map(str::trim)
        .filter(|l| !l.is_empty())
        .last()
        .unwrap_or("");
    serde_json::from_str(line)
        .map_err(|e| format!("parse page JSON: {e}; raw={stdout}; err={stderr}"))
}

#[tauri::command]
async fn resolve_url(app: AppHandle, url: String) -> Result<ResolveResult, String> {
    let settings = load_settings_file(&app);
    let mut args = vec!["resolve".into(), url.clone()];
    append_proxy_ua_args(&mut args, &settings);
    append_gallerydl_args(&mut args, &settings);
    append_ytdlp_args(&mut args, &settings);
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) > 2 {
        return Err(format!("udl resolve exited {:?}: {stderr}", code));
    }
    let value: serde_json::Value = serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse resolve JSON: {e}; raw={stdout}; err={stderr}"))?;
    Ok(ResolveResult {
        site: value
            .get("site")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        label: value
            .get("label")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        kind: value
            .get("kind")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        url: value
            .get("url")
            .and_then(|v| v.as_str())
            .unwrap_or(&url)
            .to_string(),
        supported: value
            .get("supported")
            .and_then(|v| v.as_bool())
            .unwrap_or(false),
        status: value
            .get("status")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        message: value.get("message").and_then(|v| {
            if v.is_null() {
                None
            } else {
                v.as_str().map(str::to_string)
            }
        }),
    })
}

#[tauri::command]
async fn probe_url(app: AppHandle, url: String) -> Result<ProbeResult, String> {
    let settings = load_settings_file(&app);
    let mut args = vec!["probe".into(), url.clone()];
    append_proxy_ua_args(&mut args, &settings);
    append_gallerydl_args(&mut args, &settings);
    append_ytdlp_args(&mut args, &settings);
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 {
        return Err(format!("udl probe exited {:?}: {stderr}", code));
    }
    let value: serde_json::Value = serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse probe JSON: {e}; raw={stdout}; err={stderr}"))?;
    Ok(probe_result_from_value(value, &url))
}

fn probe_result_from_value(value: serde_json::Value, fallback_url: &str) -> ProbeResult {
    ProbeResult {
        site: value
            .get("site")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        kind: value
            .get("kind")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        title: value
            .get("title")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        url: value
            .get("url")
            .and_then(|v| v.as_str())
            .unwrap_or(fallback_url)
            .to_string(),
        parts: value
            .get("parts")
            .and_then(|v| v.as_array())
            .cloned()
            .unwrap_or_default(),
        qualities: value
            .get("qualities")
            .and_then(|v| v.as_array())
            .cloned()
            .unwrap_or_default(),
        codecs: value
            .get("codecs")
            .and_then(|v| v.as_array())
            .cloned()
            .unwrap_or_default(),
        audio_qualities: value
            .get("audio_qualities")
            .and_then(|v| v.as_array())
            .cloned()
            .unwrap_or_default(),
        subtitle_tracks: value
            .get("subtitle_tracks")
            .and_then(|v| v.as_array())
            .cloned()
            .unwrap_or_default(),
        default_part: value.get("default_part").and_then(|v| v.as_i64()),
        default_quality: value.get("default_quality").and_then(|v| v.as_i64()),
        message: value.get("message").and_then(|v| {
            if v.is_null() {
                None
            } else {
                v.as_str().map(str::to_string)
            }
        }),
        pagination: value.get("pagination").cloned().filter(|v| !v.is_null()),
        naming_template: value
            .get("naming_template")
            .and_then(|v| v.as_str())
            .map(str::to_string),
    }
}

#[tauri::command]
async fn probe_bilibili(
    app: AppHandle,
    urls: Vec<String>,
    page: Option<u32>,
    keyword: Option<String>,
    expand_all: Option<bool>,
    filter_title: Option<String>,
    filter_duration_min: Option<f64>,
    filter_duration_max: Option<f64>,
    part_range: Option<String>,
) -> Result<serde_json::Value, String> {
    let expand = expand_all.unwrap_or(false);
    let mut args = vec!["probe".into()];
    for u in &urls {
        let trimmed = u.trim();
        if !trimmed.is_empty() {
            args.push(trimmed.to_string());
        }
    }
    if args.len() == 1 {
        return Err("no urls".into());
    }
    if expand {
        // JSON-lines so expand progress events can stream to the GUI
        args.push("--json".into());
        args.push("--expand-all".into());
    }
    if let Some(p) = page {
        args.push("--page".into());
        args.push(p.max(1).to_string());
    }
    if let Some(kw) = keyword {
        let kw = kw.trim();
        if !kw.is_empty() {
            args.push("--keyword".into());
            args.push(kw.to_string());
        }
    }
    if let Some(ft) = filter_title {
        let ft = ft.trim();
        if !ft.is_empty() {
            args.push("--filter-title".into());
            args.push(ft.to_string());
        }
    }
    if let Some(dmin) = filter_duration_min {
        args.push("--filter-duration-min".into());
        args.push(dmin.to_string());
    }
    if let Some(dmax) = filter_duration_max {
        args.push("--filter-duration-max".into());
        args.push(dmax.to_string());
    }
    if let Some(pr) = part_range {
        let pr = pr.trim();
        if !pr.is_empty() {
            args.push("--part-range".into());
            args.push(pr.to_string());
        }
    }

    if !expand {
        let (mut rx, _child) = spawn_udl(&app, args)?;
        let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
        if code.unwrap_or(1) != 0 {
            return Err(format!("udl probe exited {:?}: {stderr}", code));
        }
        return serde_json::from_str(stdout.trim())
            .map_err(|e| format!("parse probe JSON: {e}; raw={stdout}; err={stderr}"));
    }

    let (mut rx, _child) = spawn_udl(&app, args)?;
    let mut probe_payload: Option<serde_json::Value> = None;
    let mut stderr = String::new();
    let mut code: Option<i32> = None;
    while let Some(event) = rx.recv().await {
        match event {
            CommandEvent::Stdout(line_bytes) => {
                let text = String::from_utf8_lossy(&line_bytes);
                for raw in text.split('\n') {
                    let raw = raw.trim();
                    if raw.is_empty() {
                        continue;
                    }
                    if let Ok(value) = serde_json::from_str::<serde_json::Value>(raw) {
                        let ev = value.get("ev").and_then(|v| v.as_str()).unwrap_or("");
                        if ev == "expand" {
                            let _ = app.emit("bili-expand", value);
                        } else if ev == "probe" {
                            let mut cleaned = value;
                            if let Some(obj) = cleaned.as_object_mut() {
                                obj.remove("ev");
                            }
                            probe_payload = Some(cleaned);
                        } else if ev == "error" {
                            let msg = value
                                .get("message")
                                .and_then(|v| v.as_str())
                                .unwrap_or("probe failed");
                            return Err(msg.to_string());
                        }
                    }
                }
            }
            CommandEvent::Stderr(line_bytes) => {
                stderr.push_str(&String::from_utf8_lossy(&line_bytes));
            }
            CommandEvent::Terminated(payload) => {
                code = payload.code;
                break;
            }
            CommandEvent::Error(err) => return Err(err),
            _ => {}
        }
    }
    if code.unwrap_or(1) != 0 {
        return Err(format!("udl probe exited {:?}: {stderr}", code));
    }
    probe_payload.ok_or_else(|| format!("probe expand missing payload; err={stderr}"))
}

#[tauri::command]
async fn gallerydl_status(app: AppHandle) -> Result<serde_json::Value, String> {
    let settings = load_settings_file(&app);
    let mut args = vec!["gallerydl".into(), "status".into(), "--json".into()];
    let tool = settings.gallerydl_tool_path.trim();
    if !tool.is_empty() {
        args.push("--gallerydl-tool".into());
        args.push(tool.to_string());
    }
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn gallerydl_sites(
    app: AppHandle,
    extractors: Option<bool>,
) -> Result<serde_json::Value, String> {
    let settings = load_settings_file(&app);
    let mut args = vec!["gallerydl".into(), "sites".into(), "--json".into()];
    if extractors.unwrap_or(false) {
        args.push("--extractors".into());
    }
    let tool = settings.gallerydl_tool_path.trim();
    if !tool.is_empty() {
        args.push("--gallerydl-tool".into());
        args.push(tool.to_string());
    }
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn ffmpeg_status(app: AppHandle) -> Result<FfmpegStatus, String> {
    let settings = load_settings_file(&app);
    let mut args = vec!["ffmpeg".into(), "status".into(), "--json".into()];
    if !settings.ffmpeg_path.trim().is_empty() {
        args.push("--ffmpeg".into());
        args.push(settings.ffmpeg_path.trim().to_string());
    }
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, _code) = collect_stdout_json(&mut rx).await?;
    let value: serde_json::Value = serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse ffmpeg status: {e}; raw={stdout}; err={stderr}"))?;
    Ok(FfmpegStatus {
        found: value
            .get("found")
            .and_then(|v| v.as_bool())
            .unwrap_or(false),
        path: value
            .get("path")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        source: value
            .get("source")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        platform: value
            .get("platform")
            .and_then(|v| v.as_str())
            .unwrap_or("unknown")
            .to_string(),
        provision_supported: value
            .get("provision_supported")
            .and_then(|v| v.as_bool())
            .unwrap_or(false),
        message: value
            .get("message")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
    })
}

#[tauri::command]
async fn install_ffmpeg(app: AppHandle) -> Result<FfmpegStatus, String> {
    let dir = ffmpeg_install_dir(&app)?;
    fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    let args = vec![
        "ffmpeg".into(),
        "install".into(),
        "--json".into(),
        "--dir".into(),
        dir.to_string_lossy().into_owned(),
    ];
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    let value: serde_json::Value = serde_json::from_str(stdout.trim()).map_err(|e| {
        format!("parse ffmpeg install: {e}; raw={stdout}; err={stderr}; code={code:?}")
    })?;
    if !value.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
        return Err(value
            .get("message")
            .and_then(|v| v.as_str())
            .unwrap_or("FFmpeg 安裝失敗")
            .to_string());
    }
    // persist discovered path into settings when empty
    let mut settings = load_settings_file(&app);
    if settings.ffmpeg_path.trim().is_empty() {
        if let Some(path) = value.get("path").and_then(|v| v.as_str()) {
            settings.ffmpeg_path = path.to_string();
            let _ = save_settings(app.clone(), settings);
        }
    }
    ffmpeg_status(app).await
}

#[tauri::command]
async fn ytdlp_status(app: AppHandle) -> Result<YtdlpStatus, String> {
    let settings = load_settings_file(&app);
    let mut args = vec!["ytdlp".into(), "status".into(), "--json".into()];
    let tool = settings.ytdlp_tool_path.trim();
    if !tool.is_empty() {
        args.push("--ytdlp-tool".into());
        args.push(tool.to_string());
    }
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, _code) = collect_stdout_json(&mut rx).await?;
    let value: serde_json::Value = serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse ytdlp status: {e}; raw={stdout}; err={stderr}"))?;
    Ok(YtdlpStatus {
        found: value
            .get("found")
            .and_then(|v| v.as_bool())
            .unwrap_or(false),
        path: value
            .get("path")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        source: value
            .get("source")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        version: value
            .get("version")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        platform: value
            .get("platform")
            .and_then(|v| v.as_str())
            .unwrap_or("unknown")
            .to_string(),
        provision_supported: value
            .get("provision_supported")
            .and_then(|v| v.as_bool())
            .unwrap_or(false),
        message: value
            .get("message")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        latest_version: None,
        update_available: None,
    })
}

#[tauri::command]
async fn install_ytdlp(app: AppHandle) -> Result<YtdlpStatus, String> {
    let dir = ytdlp_install_dir(&app)?;
    fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    let args = vec![
        "ytdlp".into(),
        "install".into(),
        "--json".into(),
        "--dir".into(),
        dir.to_string_lossy().into_owned(),
    ];
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    let value: serde_json::Value = serde_json::from_str(stdout.trim()).map_err(|e| {
        format!("parse ytdlp install: {e}; raw={stdout}; err={stderr}; code={code:?}")
    })?;
    if !value.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
        return Err(value
            .get("message")
            .and_then(|v| v.as_str())
            .unwrap_or("yt-dlp 安裝失敗")
            .to_string());
    }
    let mut settings = load_settings_file(&app);
    if settings.ytdlp_tool_path.trim().is_empty() {
        if let Some(path) = value.get("path").and_then(|v| v.as_str()) {
            settings.ytdlp_tool_path = path.to_string();
            let _ = save_settings(app.clone(), settings);
        }
    }
    ytdlp_status(app).await
}

#[tauri::command]
async fn ytdlp_update_check(app: AppHandle) -> Result<YtdlpStatus, String> {
    let settings = load_settings_file(&app);
    let mut args = vec!["ytdlp".into(), "update-check".into(), "--json".into()];
    let tool = settings.ytdlp_tool_path.trim();
    if !tool.is_empty() {
        args.push("--ytdlp-tool".into());
        args.push(tool.to_string());
    }
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, _code) = collect_stdout_json(&mut rx).await?;
    let value: serde_json::Value = serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse ytdlp update-check: {e}; raw={stdout}; err={stderr}"))?;
    Ok(YtdlpStatus {
        found: value
            .get("found")
            .and_then(|v| v.as_bool())
            .unwrap_or(false),
        path: value
            .get("path")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        source: value
            .get("source")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        version: value
            .get("version")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        platform: value
            .get("platform")
            .and_then(|v| v.as_str())
            .unwrap_or("unknown")
            .to_string(),
        provision_supported: value
            .get("provision_supported")
            .and_then(|v| v.as_bool())
            .unwrap_or(false),
        message: value
            .get("message")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        latest_version: value
            .get("latest_version")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        update_available: value.get("update_available").and_then(|v| v.as_bool()),
    })
}

/// the exact parts / list entries ticked on the Bilibili page
fn append_bilibili_selection(
    args: &mut Vec<String>,
    checked_pages: Option<String>,
    checked_items: Option<String>,
    list_page: Option<u32>,
) {
    for (flag, value) in [
        ("--pages", checked_pages),
        ("--items", checked_items),
        ("--page", list_page.map(|p| p.to_string())),
    ] {
        if let Some(value) = value.filter(|v| !v.is_empty()) {
            args.push(flag.into());
            args.push(value);
        }
    }
}

#[tauri::command]
async fn start_download(
    app: AppHandle,
    state: State<'_, JobState>,
    url: String,
    output: String,
    quality: Option<String>,
    part: Option<String>,
    cloudflare_bypass: Option<bool>,
    workers: Option<u32>,
    ffmpeg: Option<String>,
    on_duplicate: Option<String>,
    job_id: Option<String>,
    codec: Option<String>,
    audio_quality: Option<String>,
    container: Option<String>,
    danmaku: Option<String>,
    subtitle: Option<String>,
    subtitle_lang: Option<String>,
    embed_danmaku: Option<bool>,
    embed_subtitle: Option<bool>,
    filter_title: Option<String>,
    part_range: Option<String>,
    checked_pages: Option<String>,
    checked_items: Option<String>,
    list_page: Option<u32>,
    expand_all: Option<bool>,
    node_names: Option<String>,
    mega_select: Option<String>,
    speed_limit: Option<String>,
    auto_extract_override: Option<String>,
    extract_password: Option<String>,
    extract_password_mode: Option<String>,
    audio_only: Option<bool>,
) -> Result<String, String> {
    let settings = load_settings_file(&app);
    let job_id = job_id
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| Uuid::new_v4().to_string());
    // a reloaded page starts its jobs again; the events of the first process reach it
    if job_is_running(&app, &job_id) {
        return Ok(job_id);
    }
    let mut args = vec![
        "get".into(),
        url,
        "-o".into(),
        output,
        "--json".into(),
        "--job-id".into(),
        job_id.clone(),
        "--workers".into(),
        workers.unwrap_or(settings.workers).max(1).to_string(),
    ];
    let dup = on_duplicate
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(settings.on_duplicate.trim());
    let dup = match dup {
        "overwrite" | "rename" | "skip" => dup,
        _ => "skip",
    };
    args.push("--on-duplicate".into());
    args.push(dup.to_string());
    if let Some(q) = quality {
        let q = q.trim();
        if !q.is_empty() {
            args.push("--quality".into());
            args.push(q.to_string());
        }
    }
    if let Some(p) = part {
        let p = p.trim();
        if !p.is_empty() {
            args.push("--part".into());
            args.push(p.to_string());
        }
    }
    if let Some(c) = codec {
        let c = c.trim();
        if !c.is_empty() {
            args.push("--codec".into());
            args.push(c.to_string());
        }
    }
    if let Some(aq) = audio_quality {
        let aq = aq.trim();
        if !aq.is_empty() {
            args.push("--audio-quality".into());
            args.push(aq.to_string());
        }
    }
    if audio_only.unwrap_or(false) {
        args.push("--audio-only".into());
    }
    if let Some(cont) = container {
        let cont = cont.trim();
        if cont == "mp4" || cont == "mkv" {
            args.push("--container".into());
            args.push(cont.to_string());
        }
    }
    if let Some(d) = danmaku {
        let d = d.trim();
        if !d.is_empty() {
            args.push("--danmaku".into());
            args.push(d.to_string());
        }
    }
    if let Some(s) = subtitle {
        let s = s.trim();
        if !s.is_empty() {
            args.push("--subtitle".into());
            args.push(s.to_string());
        }
    }
    if let Some(sl) = subtitle_lang {
        let sl = sl.trim();
        if !sl.is_empty() {
            args.push("--subtitle-lang".into());
            args.push(sl.to_string());
        }
    }
    if embed_danmaku.unwrap_or(false) {
        args.push("--embed-danmaku".into());
    }
    if embed_subtitle.unwrap_or(false) {
        args.push("--embed-subtitle".into());
    }
    if let Some(ft) = filter_title {
        let ft = ft.trim();
        if !ft.is_empty() {
            args.push("--filter-title".into());
            args.push(ft.to_string());
        }
    }
    if let Some(pr) = part_range {
        let pr = pr.trim();
        if !pr.is_empty() {
            args.push("--part-range".into());
            args.push(pr.to_string());
        }
    }
    append_bilibili_selection(&mut args, checked_pages, checked_items, list_page);
    if expand_all.unwrap_or(false) {
        args.push("--expand-all".into());
    }
    if let Some(nn) = node_names {
        let nn = nn.trim();
        if !nn.is_empty() {
            args.push("--node-names".into());
            args.push(nn.to_string());
        }
    }
    if cloudflare_bypass.unwrap_or(false) {
        args.push("--cloudflare-bypass".into());
    }
    let mega_backend = settings.mega_backend.trim();
    if mega_backend == "external" || mega_backend == "builtin" {
        args.push("--mega-backend".into());
        args.push(mega_backend.to_string());
    }
    let mega_tool = settings.mega_tool_path.trim();
    if !mega_tool.is_empty() {
        args.push("--mega-tool".into());
        args.push(mega_tool.to_string());
    }
    if let Some(sel) = mega_select {
        let sel = sel.trim();
        if !sel.is_empty() {
            args.push("--mega-select".into());
            args.push(sel.to_string());
        }
    }
    append_gallerydl_args(&mut args, &settings);
    append_ytdlp_args(&mut args, &settings);
    let ffmpeg_path = ffmpeg
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .or_else(|| {
            let trimmed = settings.ffmpeg_path.trim();
            if trimmed.is_empty() {
                None
            } else {
                Some(trimmed)
            }
        });
    if let Some(path) = ffmpeg_path {
        args.push("--ffmpeg".into());
        args.push(path.to_string());
    }
    if settings.write_nfo {
        args.push("--write-nfo".into());
        args.push("--nfo-sites".into());
        args.push(sites_cli_list(&settings.nfo_sites));
    }
    let write_cover = settings.write_cover || settings.embed_cover;
    if write_cover {
        args.push("--write-cover".into());
        args.push("--cover-sites".into());
        args.push(sites_cli_list(&settings.cover_sites));
        let naming = match settings.cover_naming.trim() {
            "folder" => "folder",
            _ => "poster",
        };
        args.push("--cover-name".into());
        args.push(naming.into());
    }
    if settings.embed_cover {
        args.push("--embed-cover".into());
    }
    let name_tpl = settings.name_template.trim();
    if !name_tpl.is_empty() {
        args.push("--name-template".into());
        args.push(name_tpl.to_string());
    }
    if !settings.pp_order.is_empty() {
        args.push("--pp-order".into());
        args.push(settings.pp_order.join(","));
    }
    let move_tpl = settings.move_template.trim();
    if !move_tpl.is_empty() {
        args.push("--move-template".into());
        args.push(move_tpl.to_string());
    }
    let na = settings.outtmpl_na_placeholder.trim();
    if !na.is_empty() {
        args.push("--outtmpl-na".into());
        args.push(na.to_string());
    }
    if settings.exec_enabled {
        let cmd = settings.exec_cmd.trim();
        if !cmd.is_empty() {
            args.push("--exec-cmd".into());
            args.push(cmd.to_string());
        }
        if settings.exec_timeout > 0 {
            args.push("--exec-timeout".into());
            args.push(settings.exec_timeout.to_string());
        }
    }
    if !settings.checksum_auto {
        args.push("--no-checksum-auto".into());
    }
    if settings.av_hook_enabled {
        let preset = settings.av_hook_preset.trim().to_lowercase();
        if preset == "defender" || preset == "clamav" || preset == "windows_defender" || preset == "clamscan"
        {
            args.push("--post-cmd-preset".into());
            args.push(preset);
        }
        let cmd = settings.av_hook_command.trim();
        if !cmd.is_empty() {
            args.push("--post-cmd".into());
            args.push(cmd.to_string());
        }
        if settings.av_hook_timeout > 0 {
            args.push("--post-cmd-timeout".into());
            args.push(settings.av_hook_timeout.to_string());
        }
    }
    let extract_override = auto_extract_override
        .as_deref()
        .map(str::trim)
        .unwrap_or("inherit");
    let extract_on = match extract_override {
        "on" => true,
        "off" => false,
        _ => settings.auto_extract_zip,
    };
    if extract_on {
        args.push("--auto-extract".into());
    } else {
        args.push("--no-auto-extract".into());
    }
    let extract_to = settings.extract_to.trim();
    if extract_to == "same_folder" || extract_to == "subfolder" {
        args.push("--extract-to".into());
        args.push(extract_to.to_string());
    }
    if settings.extract_delete_zip {
        args.push("--extract-delete-zip".into());
    }
    if settings.extract_max_uncompressed > 0 {
        args.push("--extract-max-uncompressed".into());
        args.push(settings.extract_max_uncompressed.to_string());
    }
    if settings.extract_max_ratio > 0.0 {
        args.push("--extract-max-ratio".into());
        args.push(settings.extract_max_ratio.to_string());
    }
    if !settings.extract_promote_password {
        args.push("--no-extract-promote-password".into());
    }
    let pw_mode = extract_password_mode
        .as_deref()
        .map(str::trim)
        .unwrap_or("list");
    let pw_mode = match pw_mode {
        "single" | "one" => "single",
        "off" | "none" => "off",
        _ => "list",
    };
    args.push("--extract-password-mode".into());
    args.push(pw_mode.into());
    if let Some(pw) = extract_password {
        let pw = pw.trim();
        if !pw.is_empty() {
            args.push("--extract-password".into());
            args.push(pw.to_string());
        }
    }
    if let Ok(cfg_path) = naming_config_path(&app) {
        if cfg_path.is_file() {
            args.push("--config".into());
            args.push(cfg_path.to_string_lossy().into_owned());
        }
    }
    append_network_args(&mut args, &settings, speed_limit.as_deref());
    let mega = settings.mega_tool_path.trim();
    if !mega.is_empty() {
        args.push("--mega-tool".into());
        args.push(mega.to_string());
    }
    let (mut rx, child) = spawn_udl(&app, args)?;

    state
        .children
        .lock()
        .map_err(|e| e.to_string())?
        .insert(job_id.clone(), child);

    let app_handle = app.clone();
    let jid = job_id.clone();
    tauri::async_runtime::spawn(async move {
        while let Some(event) = rx.recv().await {
            match event {
                CommandEvent::Stdout(line_bytes) => {
                    let text = String::from_utf8_lossy(&line_bytes);
                    for raw in text.split('\n') {
                        let raw = raw.trim();
                        if raw.is_empty() {
                            continue;
                        }
                        if let Ok(value) = serde_json::from_str::<serde_json::Value>(raw) {
                            let _ = app_handle.emit(
                                "udl-event",
                                UdlEventPayload {
                                    job_id: jid.clone(),
                                    line: value,
                                },
                            );
                        }
                    }
                }
                CommandEvent::Stderr(line_bytes) => {
                    let text = String::from_utf8_lossy(&line_bytes);
                    let _ = app_handle.emit(
                        "udl-stderr",
                        serde_json::json!({ "job_id": jid, "message": text }),
                    );
                }
                CommandEvent::Terminated(payload) => {
                    // first, so a retry on this event does not find it still running
                    if let Some(jobs) = app_handle.try_state::<JobState>() {
                        if let Ok(mut map) = jobs.children.lock() {
                            map.remove(&jid);
                        }
                    }
                    let _ = app_handle.emit(
                        "udl-exit",
                        serde_json::json!({
                            "job_id": jid,
                            "code": payload.code,
                        }),
                    );
                    break;
                }
                CommandEvent::Error(err) => {
                    let _ = app_handle.emit(
                        "udl-stderr",
                        serde_json::json!({ "job_id": jid, "message": err }),
                    );
                }
                _ => {}
            }
        }
    });

    Ok(job_id)
}

/// Time for a job to stop by itself; external tools get up to 5s inside the core.
const STOP_GRACE: Duration = Duration::from_secs(10);
const EXIT_GRACE: Duration = Duration::from_secs(6);
const STREAM_JOB_PREFIX: &str = "mega-stream-";

fn job_is_running(app: &AppHandle, job_id: &str) -> bool {
    app.state::<JobState>()
        .children
        .lock()
        .map(|map| map.contains_key(job_id))
        .unwrap_or(false)
}

/// The jobs whose process this app has: a reloaded page shows them as running.
#[tauri::command]
fn running_jobs(state: State<'_, JobState>) -> Result<Vec<String>, String> {
    let map = state.children.lock().map_err(|e| e.to_string())?;
    Ok(map
        .keys()
        .filter(|id| !id.starts_with(STREAM_JOB_PREFIX))
        .cloned()
        .collect())
}

/// Wait up to STOP_GRACE; true when every job has exited.
async fn wait_for_jobs(app: &AppHandle, job_ids: &[String]) -> bool {
    let deadline = Instant::now() + STOP_GRACE;
    while job_ids.iter().any(|id| job_is_running(app, id)) {
        if Instant::now() >= deadline {
            return false;
        }
        let _ = tauri::async_runtime::spawn_blocking(|| {
            std::thread::sleep(Duration::from_millis(100))
        })
        .await;
    }
    true
}

/// One command per 200 jobs: Windows limits a command line to 32,767 characters.
fn set_status_commands(job_ids: &[String], status: &str) -> Vec<Vec<String>> {
    job_ids
        .chunks(200)
        .map(|ids| {
            vec![
                "queue".into(),
                "set-status".into(),
                ids.join(","),
                status.into(),
                "--json".into(),
            ]
        })
        .collect()
}

async fn set_queue_status(app: &AppHandle, job_ids: &[String], status: &str) -> Result<(), String> {
    for args in set_status_commands(job_ids, status) {
        run_udl_json(app, args).await?;
    }
    Ok(())
}

/// A failed status update does not mean the jobs still run, so report both.
#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct StopOutcome {
    still_running: Vec<String>,
    error: Option<String>,
}

/// Pause or cancel jobs: the core sees the queue status and stops itself, so
/// partial files and external tools are cleaned up. Kill only what hangs.
#[tauri::command]
async fn stop_downloads(
    app: AppHandle,
    job_ids: Vec<String>,
    status: String,
) -> Result<StopOutcome, String> {
    if status != "paused" && status != "cancelled" {
        return Err(format!("invalid stop status: {status}"));
    }
    let requested = set_queue_status(&app, &job_ids, &status).await;
    if requested.is_ok() {
        wait_for_jobs(&app, &job_ids).await;
    }
    let mut killed = Vec::new();
    let mut still_running = Vec::new();
    let mut error = None;
    for id in &job_ids {
        let child = app
            .state::<JobState>()
            .children
            .lock()
            .map_err(|e| e.to_string())?
            .remove(id);
        if let Some(child) = child {
            match child.kill() {
                Ok(()) => killed.push(id.clone()),
                Err(e) => {
                    error = Some(format!("kill job: {e}"));
                    still_running.push(id.clone());
                }
            }
        }
    }
    // a killed job may have written "running" after our first update; if that
    // update failed, nothing holds the database any more, so try all of them
    let pending: Vec<String> = if requested.is_ok() {
        killed
    } else {
        job_ids
            .into_iter()
            .filter(|id| !still_running.contains(id))
            .collect()
    };
    if let Err(e) = set_queue_status(&app, &pending, &status).await {
        error = Some(e);
    }
    Ok(StopOutcome {
        still_running,
        error,
    })
}

#[tauri::command]
async fn queue_set_status(
    app: AppHandle,
    job_ids: Vec<String>,
    status: String,
) -> Result<(), String> {
    // an old process that is still stopping would overwrite "queued"
    if status == "queued" && !wait_for_jobs(&app, &job_ids).await {
        return Err("任務仍在停止中，請稍後再試".into());
    }
    set_queue_status(&app, &job_ids, &status).await
}

#[tauri::command]
async fn queue_add(app: AppHandle, jobs: Vec<serde_json::Value>) -> Result<(), String> {
    let mut line = serde_json::to_vec(&jobs).map_err(|e| e.to_string())?;
    line.push(b'\n');
    let (mut rx, mut child) =
        spawn_udl(&app, vec!["queue".into(), "add".into(), "--json".into()])?;
    child.write(&line).map_err(|e| format!("send queue jobs: {e}"))?;
    let (_, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code != Some(0) {
        return Err(format!("udl queue add exited {code:?}: {stderr}"));
    }
    Ok(())
}

#[cfg(unix)]
fn terminate_group(pid: u32) {
    let _ = std::process::Command::new("/bin/kill")
        .args(["-TERM", "--", &format!("-{pid}")])
        .status();
}

/// Only one MEGA preview is on screen, so the servers of earlier ones can go.
/// SIGTERM lets the packaged core delete the files it has unpacked.
fn stop_streams(app: &AppHandle) {
    let mut streams = Vec::new();
    if let Ok(mut map) = app.state::<JobState>().children.lock() {
        let ids: Vec<String> = map
            .keys()
            .filter(|id| id.starts_with(STREAM_JOB_PREFIX))
            .cloned()
            .collect();
        streams.extend(ids.iter().filter_map(|id| map.remove(id)));
    }
    for child in streams {
        #[cfg(unix)]
        terminate_group(child.pid());
        #[cfg(not(unix))]
        let _ = child.kill();
    }
}

/// On quit: SIGTERM lets the core stop external tools and requeue the job for
/// the next start. Windows has no SIGTERM; its job object kills the whole tree.
fn stop_children_on_exit(app: &AppHandle) {
    let state = app.state::<JobState>();
    #[cfg(unix)]
    {
        let groups: Vec<u32> = match state.children.lock() {
            Ok(map) => map.values().map(|child| child.pid()).collect(),
            Err(_) => return,
        };
        for pid in groups {
            terminate_group(pid);
        }
        let deadline = Instant::now() + EXIT_GRACE;
        while Instant::now() < deadline {
            let busy = state
                .children
                .lock()
                .map(|map| map.keys().any(|id| !id.starts_with(STREAM_JOB_PREFIX)))
                .unwrap_or(false);
            if !busy {
                break;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
    }
    if let Ok(mut map) = state.children.lock() {
        for (_, child) in map.drain() {
            let _ = child.kill();
        }
    };
}

#[tauri::command]
fn open_path(app: AppHandle, path: String) -> Result<(), String> {
    tauri_plugin_opener::OpenerExt::opener(&app)
        .open_path(path, None::<&str>)
        .map_err(|e| e.to_string())
}

fn encode_base64(data: &[u8]) -> String {
    const table: &[u8] =
        b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity((data.len() + 2) / 3 * 4);
    let mut i = 0;
    while i + 3 <= data.len() {
        let n = ((data[i] as u32) << 16) | ((data[i + 1] as u32) << 8) | (data[i + 2] as u32);
        out.push(table[((n >> 18) & 63) as usize] as char);
        out.push(table[((n >> 12) & 63) as usize] as char);
        out.push(table[((n >> 6) & 63) as usize] as char);
        out.push(table[(n & 63) as usize] as char);
        i += 3;
    }
    let rem = data.len() - i;
    if rem == 1 {
        let n = (data[i] as u32) << 16;
        out.push(table[((n >> 18) & 63) as usize] as char);
        out.push(table[((n >> 12) & 63) as usize] as char);
        out.push('=');
        out.push('=');
    } else if rem == 2 {
        let n = ((data[i] as u32) << 16) | ((data[i + 1] as u32) << 8);
        out.push(table[((n >> 18) & 63) as usize] as char);
        out.push(table[((n >> 12) & 63) as usize] as char);
        out.push(table[((n >> 6) & 63) as usize] as char);
        out.push('=');
    }
    out
}

#[tauri::command]
fn read_local_image(path: String) -> Result<String, String> {
    let path_buf = PathBuf::from(&path);
    let ext = path_buf
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    let mime = match ext.as_str() {
        "jpg" | "jpeg" => "image/jpeg",
        "png" => "image/png",
        "webp" => "image/webp",
        "gif" => "image/gif",
        "bmp" => "image/bmp",
        _ => return Err(format!("unsupported image type: {ext}")),
    };
    if !path_buf.is_file() {
        return Err(format!("image not found: {path}"));
    }
    let meta = fs::metadata(&path_buf).map_err(|e| e.to_string())?;
    if meta.len() > 8 * 1024 * 1024 {
        return Err("image too large (>8MB)".into());
    }
    let buf = fs::read(&path_buf).map_err(|e| e.to_string())?;
    Ok(format!("data:{mime};base64,{}", encode_base64(&buf)))
}

#[tauri::command]
async fn host_limits_list(app: AppHandle) -> Result<serde_json::Value, String> {
    let args = vec![
        "host-limits".into(),
        "list".into(),
        "--json".into(),
    ];
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn host_limits_reset(
    app: AppHandle,
    host: Option<String>,
) -> Result<serde_json::Value, String> {
    let mut args = vec![
        "host-limits".into(),
        "reset".into(),
        "--json".into(),
    ];
    if let Some(v) = host.filter(|s| !s.trim().is_empty()) {
        args.push("--host".into());
        args.push(v);
    }
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn history_list(
    app: AppHandle,
    site: Option<String>,
    status: Option<String>,
    tag: Option<String>,
    query: Option<String>,
    date_from: Option<String>,
    date_to: Option<String>,
    sort: Option<String>,
    order: Option<String>,
    limit: Option<u32>,
) -> Result<serde_json::Value, String> {
    let mut args = vec!["history".into(), "list".into(), "--json".into()];
    if let Some(v) = site.filter(|s| !s.trim().is_empty()) {
        args.push("--site".into());
        args.push(v);
    }
    if let Some(v) = status.filter(|s| !s.trim().is_empty()) {
        args.push("--status".into());
        args.push(v);
    }
    if let Some(v) = tag.filter(|s| !s.trim().is_empty()) {
        args.push("--tag".into());
        args.push(v);
    }
    if let Some(v) = query.filter(|s| !s.trim().is_empty()) {
        args.push("--query".into());
        args.push(v);
    }
    if let Some(v) = date_from.filter(|s| !s.trim().is_empty()) {
        args.push("--from".into());
        args.push(v);
    }
    if let Some(v) = date_to.filter(|s| !s.trim().is_empty()) {
        args.push("--to".into());
        args.push(v);
    }
    if let Some(v) = sort.filter(|s| !s.trim().is_empty()) {
        args.push("--sort".into());
        args.push(v);
    }
    if let Some(v) = order.filter(|s| !s.trim().is_empty()) {
        args.push("--order".into());
        args.push(v);
    }
    args.push("--limit".into());
    args.push(limit.unwrap_or(100).to_string());
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 {
        return Err(format!("udl history list exited {:?}: {stderr}", code));
    }
    serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse history JSON: {e}; raw={stdout}; err={stderr}"))
}

#[tauri::command]
async fn history_delete(
    app: AppHandle,
    ids: Vec<String>,
    delete_files: Option<bool>,
) -> Result<serde_json::Value, String> {
    if ids.is_empty() {
        return Ok(serde_json::json!({"removed_entries": 0, "removed_files": [], "missing_files": []}));
    }
    let mut args = vec!["history".into(), "delete".into(), "--json".into()];
    if delete_files.unwrap_or(false) {
        args.push("--delete-files".into());
    }
    args.extend(ids);
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 {
        return Err(format!("udl history delete exited {:?}: {stderr}", code));
    }
    serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse history delete JSON: {e}; raw={stdout}; err={stderr}"))
}

#[tauri::command]
async fn queue_list(
    app: AppHandle,
    unfinished: Option<bool>,
    status: Option<String>,
    queue_name: Option<String>,
) -> Result<serde_json::Value, String> {
    let mut args = vec!["queue".into(), "list".into(), "--json".into(), "--limit".into(), "1000".into()];
    if unfinished.unwrap_or(false) {
        args.push("--unfinished".into());
    }
    if let Some(v) = status.filter(|s| !s.trim().is_empty()) {
        args.push("--status".into());
        args.push(v);
    }
    if let Some(v) = queue_name.filter(|s| !s.trim().is_empty()) {
        args.push("--queue".into());
        args.push(v);
    }
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 {
        return Err(format!("udl queue list exited {:?}: {stderr}", code));
    }
    serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse queue JSON: {e}; raw={stdout}; err={stderr}"))
}

/// Same location rules as core/udl/paths.py.
fn queue_db_path(
    env: impl Fn(&str) -> Option<OsString>,
    default_dir: Option<PathBuf>,
) -> Option<PathBuf> {
    if let Some(db) = env("UDL_DB") {
        return Some(db.into());
    }
    let dir = env("UDL_DATA_DIR").map(PathBuf::from).or(default_dir)?;
    Some(dir.join("udl.sqlite3"))
}

/// Size and time of the queue database: unchanged means no process wrote to it.
fn queue_file_stamp(db: &Path) -> Option<String> {
    // the core opens the resolved path, so -wal is next to the real file
    let db = fs::canonicalize(db).ok()?;
    // while the database is open, new writes only go to its -wal file
    let mut wal = db.clone().into_os_string();
    wal.push("-wal");
    let stat = |path: PathBuf| {
        let meta = fs::metadata(path).ok()?;
        Some((meta.len(), meta.modified().ok()?))
    };
    Some(format!("{:?} {:?}", stat(db)?, stat(wal.into())))
}

#[tauri::command]
async fn queue_stamp(app: AppHandle) -> Option<String> {
    let db = queue_db_path(|key| std::env::var_os(key), app_data_dir(&app).ok())?;
    queue_file_stamp(&db)
}

#[tauri::command]
async fn schedule_status(
    app: AppHandle,
    speed_limit: Option<String>,
) -> Result<serde_json::Value, String> {
    let mut args = vec![
        "queue".into(),
        "schedule".into(),
        "status".into(),
        "--json".into(),
        "--jobs".into(),
    ];
    if let Some(v) = speed_limit.filter(|s| !s.trim().is_empty()) {
        args.push("--speed-limit".into());
        args.push(v);
    }
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn schedule_list(app: AppHandle) -> Result<serde_json::Value, String> {
    run_udl_json(
        &app,
        vec![
            "queue".into(),
            "schedule".into(),
            "list".into(),
            "--json".into(),
        ],
    )
    .await
}

#[tauri::command]
async fn schedule_set(
    app: AppHandle,
    name: String,
    enabled: Option<bool>,
    max_concurrent: Option<u32>,
    days: Option<String>,
    start: Option<String>,
    end: Option<String>,
    always: Option<bool>,
    repeat_mode: Option<String>,
    after: Option<String>,
    speed_profile: Option<String>,
) -> Result<serde_json::Value, String> {
    let mut args = vec![
        "queue".into(),
        "schedule".into(),
        "set".into(),
        name,
        "--json".into(),
    ];
    if let Some(v) = enabled {
        args.push(if v {
            "--enabled".into()
        } else {
            "--no-enabled".into()
        });
    }
    if let Some(v) = max_concurrent {
        args.push("--max-concurrent".into());
        args.push(v.max(1).to_string());
    }
    if let Some(v) = days.filter(|s| !s.trim().is_empty()) {
        args.push("--days".into());
        args.push(v);
    }
    if always.unwrap_or(false) {
        args.push("--always".into());
    } else {
        if let Some(v) = start {
            args.push("--start".into());
            args.push(v);
        }
        if let Some(v) = end {
            args.push("--end".into());
            args.push(v);
        }
    }
    match repeat_mode.as_deref().map(str::trim) {
        Some("once") => args.push("--once".into()),
        Some("repeat") => args.push("--repeat".into()),
        _ => {}
    }
    if let Some(v) = after.filter(|s| !s.trim().is_empty()) {
        args.push("--after".into());
        args.push(v);
    }
    if let Some(v) = speed_profile {
        args.push("--speed-profile".into());
        args.push(v);
    }
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn schedule_delete(app: AppHandle, name: String) -> Result<serde_json::Value, String> {
    run_udl_json(
        &app,
        vec![
            "queue".into(),
            "schedule".into(),
            "delete".into(),
            name,
            "--json".into(),
        ],
    )
    .await
}

#[tauri::command]
async fn schedule_reset_once(app: AppHandle, name: String) -> Result<serde_json::Value, String> {
    run_udl_json(
        &app,
        vec![
            "queue".into(),
            "schedule".into(),
            "reset-once".into(),
            name,
            "--json".into(),
        ],
    )
    .await
}

#[tauri::command]
async fn schedule_complete_once(app: AppHandle, name: String) -> Result<serde_json::Value, String> {
    run_udl_json(
        &app,
        vec![
            "queue".into(),
            "schedule".into(),
            "complete-once".into(),
            name,
            "--json".into(),
        ],
    )
    .await
}

#[tauri::command]
async fn schedule_profile_list(app: AppHandle) -> Result<serde_json::Value, String> {
    run_udl_json(
        &app,
        vec![
            "queue".into(),
            "schedule".into(),
            "profile".into(),
            "list".into(),
            "--json".into(),
        ],
    )
    .await
}

#[tauri::command]
async fn schedule_profile_set(
    app: AppHandle,
    name: String,
    default_limit: Option<String>,
    windows: Option<Vec<String>>,
    clear_windows: Option<bool>,
) -> Result<serde_json::Value, String> {
    let mut args = vec![
        "queue".into(),
        "schedule".into(),
        "profile".into(),
        "set".into(),
        name,
        "--json".into(),
    ];
    if let Some(v) = default_limit {
        args.push("--default-limit".into());
        args.push(v);
    }
    if clear_windows.unwrap_or(false) {
        args.push("--clear-windows".into());
    }
    for window in windows.unwrap_or_default() {
        let w = window.trim();
        if w.is_empty() {
            continue;
        }
        args.push("--window".into());
        args.push(w.to_string());
    }
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn schedule_profile_delete(
    app: AppHandle,
    name: String,
) -> Result<serde_json::Value, String> {
    run_udl_json(
        &app,
        vec![
            "queue".into(),
            "schedule".into(),
            "profile".into(),
            "delete".into(),
            name,
            "--json".into(),
        ],
    )
    .await
}

#[tauri::command]
async fn schedule_quota(
    app: AppHandle,
    enable: Option<bool>,
    hour_mb: Option<f64>,
    day_mb: Option<f64>,
    clear_pause: Option<bool>,
) -> Result<serde_json::Value, String> {
    let mut args = vec![
        "queue".into(),
        "schedule".into(),
        "quota".into(),
        "--json".into(),
    ];
    if let Some(v) = enable {
        args.push(if v {
            "--enable".into()
        } else {
            "--no-enable".into()
        });
    }
    if let Some(v) = hour_mb {
        args.push("--hour-mb".into());
        args.push(v.to_string());
    }
    if let Some(v) = day_mb {
        args.push("--day-mb".into());
        args.push(v.to_string());
    }
    if clear_pause.unwrap_or(false) {
        args.push("--clear-pause".into());
    }
    run_udl_json(&app, args).await
}

#[tauri::command]
fn system_power_action(app: AppHandle, action: String) -> Result<serde_json::Value, String> {
    // macOS + Windows primary; Linux best-effort for local/dev
    let action = action.trim().to_lowercase();
    let os = std::env::consts::OS;
    match action.as_str() {
        "notify" => Ok(serde_json::json!({
            "ok": true,
            "action": "notify",
            "message": "排程佇列已完成"
        })),
        // closing the window would only hide it while minimize-to-tray is on
        "quit" => {
            app.exit(0);
            Ok(serde_json::json!({ "ok": true, "action": "quit" }))
        }
        "sleep" => {
            let status = match os {
                "macos" => std::process::Command::new("pmset")
                    .arg("sleepnow")
                    .status(),
                "windows" => std::process::Command::new("powershell")
                    .args([
                        "-NoProfile",
                        "-Command",
                        "Add-Type -AssemblyName System.Windows.Forms; \
                         [System.Windows.Forms.Application]::SetSuspendState(\
                         'Suspend',$false,$false)",
                    ])
                    .status(),
                _ => std::process::Command::new("systemctl")
                    .args(["suspend"])
                    .status(),
            }
            .map_err(|e| format!("sleep failed: {e}"))?;
            if !status.success() {
                return Err(format!("sleep exited with {status}"));
            }
            Ok(serde_json::json!({"ok": true, "action": "sleep"}))
        }
        "shutdown" => {
            let status = match os {
                "macos" => std::process::Command::new("osascript")
                    .args(["-e", "tell application \"System Events\" to shut down"])
                    .status(),
                "windows" => std::process::Command::new("shutdown")
                    .args(["/s", "/t", "0"])
                    .status(),
                _ => std::process::Command::new("systemctl")
                    .args(["poweroff"])
                    .status(),
            }
            .map_err(|e| format!("shutdown failed: {e}"))?;
            if !status.success() {
                return Err(format!("shutdown exited with {status}"));
            }
            Ok(serde_json::json!({"ok": true, "action": "shutdown"}))
        }
        other => Err(format!("unsupported action: {other}")),
    }
}

#[tauri::command]
async fn naming_preview(
    app: AppHandle,
    template: String,
    metadata: Option<serde_json::Value>,
    name: Option<String>,
) -> Result<serde_json::Value, String> {
    let meta = metadata.unwrap_or_else(|| {
        serde_json::json!({
            "site": "iwara",
            "author": "作者",
            "title": "範例標題",
            "item_id": "abc123",
            "upload_date": "2026-03-15",
            "tags": ["demo", "tag"]
        })
    });
    let mut args = vec![
        "naming".into(),
        "preview".into(),
        "--json".into(),
        "--template".into(),
        template,
        "--metadata".into(),
        meta.to_string(),
    ];
    if let Some(n) = name.filter(|s| !s.trim().is_empty()) {
        args.push("--name".into());
        args.push(n);
    }
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 {
        return Err(format!("udl naming preview exited {:?}: {stderr}", code));
    }
    serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse naming preview: {e}; raw={stdout}; err={stderr}"))
}

#[tauri::command]
async fn rules_test(
    app: AppHandle,
    url: Option<String>,
    metadata: Option<serde_json::Value>,
) -> Result<serde_json::Value, String> {
    let cfg = naming_config_path(&app)?;
    let mut args = vec!["rules".into(), "test".into(), "--json".into()];
    if cfg.is_file() {
        args.push("--config".into());
        args.push(cfg.to_string_lossy().into_owned());
    }
    if let Some(u) = url.filter(|s| !s.trim().is_empty()) {
        args.push(u);
    } else if let Some(meta) = metadata {
        args.push("--metadata".into());
        args.push(meta.to_string());
    } else {
        return Err("請提供 URL 或 metadata".into());
    }
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 {
        return Err(format!("udl rules test exited {:?}: {stderr}", code));
    }
    serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse rules test: {e}; raw={stdout}; err={stderr}"))
}

#[tauri::command]
async fn repair_scan(
    app: AppHandle,
    verify_hash: Option<bool>,
    no_orphans: Option<bool>,
    dirs: Option<Vec<String>>,
) -> Result<serde_json::Value, String> {
    let mut args = vec!["repair".into(), "scan".into(), "--json".into()];
    if verify_hash.unwrap_or(false) {
        args.push("--verify-hash".into());
    }
    if no_orphans.unwrap_or(false) {
        args.push("--no-orphans".into());
    }
    if let Some(list) = dirs {
        for d in list {
            if !d.trim().is_empty() {
                args.push("--dir".into());
                args.push(d);
            }
        }
    }
    let (mut rx, _child) = spawn_udl(&app, args)?;
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 {
        return Err(format!("udl repair scan exited {:?}: {stderr}", code));
    }
    serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse repair scan: {e}; raw={stdout}; err={stderr}"))
}

/// What to repair: arguments, and a line for stdin. A list of issues goes to
/// stdin (Windows limits the command line) and already carries the ids.
fn repair_selection(
    job_ids: Vec<String>,
    file_row_ids: Vec<i64>,
    issues: Option<serde_json::Value>,
) -> (Vec<String>, Option<String>) {
    if let Some(issues) = issues {
        return (vec!["--issues".into(), "-".into()], Some(format!("{issues}\n")));
    }
    let jobs = job_ids.into_iter().flat_map(|id| ["--job-id".into(), id]);
    let files = file_row_ids
        .into_iter()
        .flat_map(|id| ["--file-row-id".into(), id.to_string()]);
    (jobs.chain(files).collect(), None)
}

#[tauri::command]
async fn repair_fix(
    app: AppHandle,
    action: String,
    job_ids: Option<Vec<String>>,
    file_row_ids: Option<Vec<i64>>,
    relink_path: Option<String>,
    output: Option<String>,
    issues: Option<serde_json::Value>,
    extract_password: Option<String>,
    add_password_to_list: Option<bool>,
    password_label: Option<String>,
) -> Result<serde_json::Value, String> {
    let mut args = vec![
        "repair".into(),
        "fix".into(),
        action,
        "--json".into(),
    ];
    let (selection, input) = repair_selection(
        job_ids.unwrap_or_default(),
        file_row_ids.unwrap_or_default(),
        issues,
    );
    args.extend(selection);
    if let Some(path) = relink_path.filter(|s| !s.trim().is_empty()) {
        args.push("--relink-path".into());
        args.push(path);
    }
    if let Some(out) = output.filter(|s| !s.trim().is_empty()) {
        args.push("--output".into());
        args.push(out);
    }
    if let Some(pw) = extract_password.filter(|s| !s.trim().is_empty()) {
        args.push("--extract-password".into());
        args.push(pw);
    }
    if add_password_to_list.unwrap_or(false) {
        args.push("--add-password-to-list".into());
    }
    if let Some(label) = password_label.filter(|s| !s.trim().is_empty()) {
        args.push("--password-label".into());
        args.push(label);
    }
    let (mut rx, mut child) = spawn_udl(&app, args)?;
    if let Some(input) = input {
        child
            .write(input.as_bytes())
            .map_err(|e| format!("send repair issues: {e}"))?;
    }
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    if code.unwrap_or(1) != 0 {
        return Err(format!("udl repair fix exited {:?}: {stderr}", code));
    }
    serde_json::from_str(stdout.trim())
        .map_err(|e| format!("parse repair fix: {e}; raw={stdout}; err={stderr}"))
}

async fn run_udl_json(app: &AppHandle, args: Vec<String>) -> Result<serde_json::Value, String> {
    run_udl_json_with_input(app, args, None).await
}

/// `input` goes to the core's stdin: other programs can read its arguments.
async fn run_udl_json_with_input(
    app: &AppHandle,
    mut args: Vec<String>,
    input: Option<&str>,
) -> Result<serde_json::Value, String> {
    let iwara = args.first().is_some_and(|a| a == "iwara");
    if iwara {
        append_proxy_ua_args(&mut args, &load_settings_file(app));
    }
    let (mut rx, mut child) = spawn_udl(app, args)?;
    if let Some(input) = input {
        child
            .write(format!("{input}\n").as_bytes())
            .map_err(|e| format!("send input: {e}"))?;
    }
    let (stdout, stderr, code) = collect_stdout_json(&mut rx).await?;
    // the core has cleared the login; tell the account section on screen
    if iwara && stdout.contains("iwara_login_expired") {
        let _ = app.emit("iwara-login-expired", ());
    }
    // browse commands may return exit 1 with JSON error payload (e.g. CF 403)
    let trimmed = stdout.trim();
    if trimmed.is_empty() {
        return Err(format!("udl exited {:?}: {stderr}", code));
    }
    serde_json::from_str(trimmed).map_err(|e| {
        format!("parse udl JSON: {e}; raw={stdout}; err={stderr}; code={code:?}")
    })
}

fn push_opt(args: &mut Vec<String>, flag: &str, value: Option<String>) {
    if let Some(v) = value.filter(|s| !s.trim().is_empty()) {
        args.push(flag.into());
        args.push(v);
    }
}

/// The user's accent colour. WebKit reports blue to pages whatever is chosen,
/// so read the preference; a missing value is the "multicolour" default (blue).
#[tauri::command]
async fn system_accent() -> Option<[u8; 3]> {
    #[cfg(target_os = "macos")]
    {
        let output = std::process::Command::new("/usr/bin/defaults")
            .args(["read", "-g", "AppleAccentColor"])
            .output()
            .ok()?;
        let color = match String::from_utf8_lossy(&output.stdout).trim() {
            "-1" => [140, 140, 140],
            "0" => [255, 82, 87],
            "1" => [247, 130, 27],
            "2" => [255, 198, 0],
            "3" => [98, 186, 70],
            "5" => [165, 80, 167],
            "6" => [247, 79, 158],
            _ => [0, 122, 255],
        };
        Some(color)
    }
    #[cfg(not(target_os = "macos"))]
    None
}

#[tauri::command]
async fn iwara_browse(
    app: AppHandle,
    action: String,
    query: Option<String>,
    page: Option<u32>,
    limit: Option<u32>,
    sort: Option<String>,
    rating: Option<String>,
    cloudflare_bypass: Option<bool>,
    min_likes: Option<i64>,
    min_views: Option<i64>,
    exclude_tags: Option<String>,
    title: Option<String>,
    date: Option<String>,
) -> Result<serde_json::Value, String> {
    let action = action.trim().to_lowercase();
    let q = query.unwrap_or_default();
    let mut args = vec!["iwara".into(), action.clone(), "--json".into()];
    match action.as_str() {
        "home" => {}
        "search" | "tag" | "author" | "playlist" => {
            if q.trim().is_empty() && action != "home" {
                return Err("query required".into());
            }
            args.push(q);
        }
        _ => return Err(format!("unsupported iwara browse action: {action}")),
    }
    args.push("--page".into());
    args.push(page.unwrap_or(0).to_string());
    args.push("--limit".into());
    args.push(limit.unwrap_or(32).to_string());
    push_opt(&mut args, "--sort", sort);
    push_opt(&mut args, "--rating", rating);
    push_opt(&mut args, "--exclude-tags", exclude_tags);
    push_opt(&mut args, "--title", title);
    push_opt(&mut args, "--date", date);
    if let Some(v) = min_likes {
        args.push("--min-likes".into());
        args.push(v.to_string());
    }
    if let Some(v) = min_views {
        args.push("--min-views".into());
        args.push(v.to_string());
    }
    if cloudflare_bypass.unwrap_or(false) {
        args.push("--cloudflare-bypass".into());
    }
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn iwara_preview(
    app: AppHandle,
    video_id: String,
    cloudflare_bypass: Option<bool>,
) -> Result<serde_json::Value, String> {
    let mut args = vec![
        "iwara".into(),
        "preview".into(),
        video_id,
        "--json".into(),
    ];
    if cloudflare_bypass.unwrap_or(false) {
        args.push("--cloudflare-bypass".into());
    }
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn iwara_enqueue(
    app: AppHandle,
    video_ids: Vec<String>,
    output: String,
    cloudflare_bypass: Option<bool>,
    quality: Option<String>,
) -> Result<serde_json::Value, String> {
    if video_ids.is_empty() {
        return Ok(serde_json::json!({"enqueued": 0, "skipped": 0, "jobs": []}));
    }
    let settings = load_settings_file(&app);
    let mut args = vec![
        "iwara".into(),
        "enqueue".into(),
        "--json".into(),
        "-o".into(),
        output,
    ];
    let q = quality
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| settings.iwara_quality.clone());
    if !q.trim().is_empty() {
        args.push("--quality".into());
        args.push(q);
    }
    if cloudflare_bypass.unwrap_or(settings.iwara_cloudflare_bypass) {
        args.push("--cloudflare-bypass".into());
    }
    args.extend(video_ids);
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn iwara_subscribe(
    app: AppHandle,
    target: String,
    kind: Option<String>,
    title: Option<String>,
) -> Result<serde_json::Value, String> {
    let mut args = vec![
        "iwara".into(),
        "subscribe".into(),
        target,
        "--json".into(),
    ];
    push_opt(&mut args, "--kind", kind);
    push_opt(&mut args, "--title", title);
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn iwara_unsubscribe(app: AppHandle, id: i64) -> Result<serde_json::Value, String> {
    run_udl_json(
        &app,
        vec![
            "iwara".into(),
            "unsubscribe".into(),
            id.to_string(),
            "--json".into(),
        ],
    )
    .await
}

#[tauri::command]
async fn iwara_subscriptions(app: AppHandle) -> Result<serde_json::Value, String> {
    run_udl_json(
        &app,
        vec!["iwara".into(), "subscriptions".into(), "--json".into()],
    )
    .await
}

/// Last subscription sync, kept between starts so the interval goes on.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
struct IwaraSyncState {
    /// the next automatic sync is one interval after this (ms, clock time)
    timer_from: Option<u64>,
    finished_at: Option<u64>,
    auto: bool,
    subscriptions: usize,
    new_total: u64,
    enqueued_total: u64,
    /// subscriptions that failed
    failed: Vec<String>,
    /// subscriptions without a turn, as the sync stopped before them
    skipped: Vec<String>,
    /// first error
    error: Option<String>,
    /// subscriptions with more new videos than one sync reads
    incomplete: Vec<String>,
}

#[derive(Default)]
struct IwaraSyncStore(Mutex<Option<IwaraSyncState>>);

impl IwaraSyncStore {
    fn get(&self, file: &Path) -> IwaraSyncState {
        let mut kept = self.0.lock().unwrap_or_else(|e| e.into_inner());
        kept.get_or_insert_with(|| {
            fs::read_to_string(file)
                .ok()
                .and_then(|raw| serde_json::from_str(&raw).ok())
                .unwrap_or_default()
        })
        .clone()
    }

    /// Kept in memory too: a disk that cannot be written must not cause a sync on every check.
    fn set(&self, file: &Path, state: &IwaraSyncState) {
        *self.0.lock().unwrap_or_else(|e| e.into_inner()) = Some(state.clone());
        let raw = serde_json::to_string_pretty(state).unwrap_or_default();
        if let Err(e) = fs::write(file, raw) {
            eprintln!("save iwara sync state: {e}");
        }
    }
}

fn iwara_sync_outcome(
    previous: &IwaraSyncState,
    result: &Result<serde_json::Value, String>,
    auto: bool,
    now: u64,
) -> IwaraSyncState {
    let last_line = |text: &str| text.trim().lines().last().unwrap_or_default().to_string();
    let mut state = IwaraSyncState {
        timer_from: Some(now),
        finished_at: Some(now),
        auto,
        ..Default::default()
    };
    let rows = match result {
        Ok(payload) => match payload["results"].as_array() {
            Some(rows) => {
                state.new_total = payload["new_total"].as_u64().unwrap_or(0);
                state.enqueued_total = payload["enqueued_total"].as_u64().unwrap_or(0);
                rows.as_slice()
            }
            None => {
                let error = payload["error"].as_str().unwrap_or("unexpected sync result");
                state.error = Some(last_line(error));
                &[]
            }
        },
        Err(error) => {
            state.error = Some(last_line(error));
            &[]
        }
    };
    for row in rows {
        let key = row["key"].as_str().unwrap_or("?");
        if row["skipped"] == true {
            state.skipped.push(key.into());
            continue;
        }
        state.subscriptions += 1;
        if row["incomplete"] == true {
            state.incomplete.push(key.into());
        }
        if let Some(error) = row["error"].as_str() {
            state.failed.push(key.into());
            state.error.get_or_insert_with(|| last_line(error));
        }
    }
    // a manual sync restarts the interval only when it got something done; a
    // failed automatic one always does, or it would run again at once
    if !auto && state.error.is_some() && state.failed.len() == state.subscriptions {
        state.timer_from = previous.timer_from;
    }
    state
}

fn save_iwara_sync(
    app: &AppHandle,
    result: &Result<serde_json::Value, String>,
    auto: bool,
) -> Result<IwaraSyncState, String> {
    let file = iwara_sync_path(app)?;
    let store = app.state::<IwaraSyncStore>();
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |passed| passed.as_millis() as u64);
    let state = iwara_sync_outcome(&store.get(&file), result, auto, now);
    store.set(&file, &state);
    Ok(state)
}

fn iwara_sync_path(app: &AppHandle) -> Result<PathBuf, String> {
    Ok(app_data_dir(app)?.join("iwara-sync.json"))
}

/// Asked on every check, so it must not start the core.
#[tauri::command]
async fn iwara_sync_state(app: AppHandle) -> Result<IwaraSyncState, String> {
    Ok(app.state::<IwaraSyncStore>().get(&iwara_sync_path(&app)?))
}

/// A failed sync is part of the returned state, not an error.
#[tauri::command]
async fn iwara_sync(
    app: AppHandle,
    auto: bool,
    output: String,
    cloudflare_bypass: Option<bool>,
    max_pages: Option<u32>,
    quality: Option<String>,
) -> Result<IwaraSyncState, String> {
    let settings = load_settings_file(&app);
    let mut args = vec![
        "iwara".into(),
        "sync".into(),
        "--json".into(),
        "-o".into(),
        output,
        "--max-pages".into(),
        max_pages.unwrap_or(5).to_string(),
    ];
    let q = quality
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| settings.iwara_quality.clone());
    if !q.trim().is_empty() {
        args.push("--quality".into());
        args.push(q);
    }
    if cloudflare_bypass.unwrap_or(settings.iwara_cloudflare_bypass) {
        args.push("--cloudflare-bypass".into());
    }
    let result = run_udl_json(&app, args).await;
    save_iwara_sync(&app, &result, auto)
}

#[tauri::command]
async fn iwara_new_items(
    app: AppHandle,
    source_id: Option<i64>,
    limit: Option<u32>,
) -> Result<serde_json::Value, String> {
    let mut args = vec![
        "iwara".into(),
        "new".into(),
        "--json".into(),
        "--limit".into(),
        limit.unwrap_or(100).to_string(),
    ];
    if let Some(id) = source_id {
        args.push("--source-id".into());
        args.push(id.to_string());
    }
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn iwara_mark_seen(
    app: AppHandle,
    source_id: Option<i64>,
) -> Result<serde_json::Value, String> {
    let mut args = vec!["iwara".into(), "new".into(), "--json".into(), "--mark-seen".into()];
    if let Some(id) = source_id {
        args.push("--source-id".into());
        args.push(id.to_string());
    }
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn iwara_sections(app: AppHandle) -> Result<serde_json::Value, String> {
    run_udl_json(&app, vec!["iwara".into(), "sections".into(), "--json".into()]).await
}

#[tauri::command]
async fn iwara_section_add(
    app: AppHandle,
    name: String,
    kind: String,
    value: Option<String>,
    sort: Option<String>,
    rating: Option<String>,
) -> Result<serde_json::Value, String> {
    let mut args = vec![
        "iwara".into(),
        "section-add".into(),
        name,
        "--kind".into(),
        kind,
        "--json".into(),
    ];
    push_opt(&mut args, "--value", value);
    push_opt(&mut args, "--sort", sort);
    push_opt(&mut args, "--rating", rating);
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn iwara_section_remove(app: AppHandle, id: i64) -> Result<serde_json::Value, String> {
    run_udl_json(
        &app,
        vec![
            "iwara".into(),
            "section-remove".into(),
            id.to_string(),
            "--json".into(),
        ],
    )
    .await
}

#[tauri::command]
async fn iwara_section_fetch(
    app: AppHandle,
    id: i64,
    page: Option<u32>,
    limit: Option<u32>,
    cloudflare_bypass: Option<bool>,
) -> Result<serde_json::Value, String> {
    let mut args = vec![
        "iwara".into(),
        "section-fetch".into(),
        id.to_string(),
        "--json".into(),
        "--page".into(),
        page.unwrap_or(0).to_string(),
        "--limit".into(),
        limit.unwrap_or(32).to_string(),
    ];
    if cloudflare_bypass.unwrap_or(false) {
        args.push("--cloudflare-bypass".into());
    }
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn mega_browse(app: AppHandle, url: Option<String>) -> Result<serde_json::Value, String> {
    let settings = load_settings_file(&app);
    let mut args = vec!["mega".into(), "browse".into(), "--json".into()];
    if let Some(u) = url {
        let u = u.trim();
        if !u.is_empty() {
            args.push(u.to_string());
        }
    }
    append_network_args(&mut args, &settings, None);
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn mega_login(
    app: AppHandle,
    email: String,
    password: String,
) -> Result<serde_json::Value, String> {
    run_udl_json(
        &app,
        vec![
            "mega".into(),
            "login".into(),
            "--json".into(),
            "--email".into(),
            email,
            "--password".into(),
            password,
        ],
    )
    .await
}

#[tauri::command]
async fn mega_logout(app: AppHandle) -> Result<serde_json::Value, String> {
    run_udl_json(
        &app,
        vec!["mega".into(), "logout".into(), "--json".into()],
    )
    .await
}

#[tauri::command]
async fn mega_whoami(app: AppHandle) -> Result<serde_json::Value, String> {
    run_udl_json(
        &app,
        vec!["mega".into(), "whoami".into(), "--json".into()],
    )
    .await
}

const STREAM_START_TIMEOUT: Duration = Duration::from_secs(60);

/// What `udl mega stream --json` said in this output, if it said anything yet.
fn parse_stream_reply(output: &[u8]) -> Option<Result<serde_json::Value, String>> {
    let text = String::from_utf8_lossy(output);
    let reply = text
        .lines()
        .filter_map(|line| serde_json::from_str::<serde_json::Value>(line.trim()).ok())
        .find(|value| value.is_object())?;
    Some(match reply.get("error") {
        Some(error) => Err(error.as_str().map_or_else(|| error.to_string(), str::to_string)),
        None => Ok(reply),
    })
}

fn kill_child(app: &AppHandle, id: &str) {
    let child = app
        .state::<JobState>()
        .children
        .lock()
        .ok()
        .and_then(|mut map| map.remove(id));
    if let Some(child) = child {
        let _ = child.kill();
    }
}

#[tauri::command]
async fn mega_stream(
    app: AppHandle,
    state: State<'_, JobState>,
    url: String,
) -> Result<serde_json::Value, String> {
    stop_streams(&app);
    // keep sidecar alive after returning URL so localhost decrypt stream stays up
    let mut args = vec![
        "mega".into(),
        "stream".into(),
        url,
        "--json".into(),
        "--wait".into(),
    ];
    append_network_args(&mut args, &load_settings_file(&app), None);
    let (mut rx, child) = spawn_udl(&app, args)?;
    let stream_job = format!("{STREAM_JOB_PREFIX}{}", Uuid::new_v4());
    // registered before the first output, so quitting the app always stops it
    state
        .children
        .lock()
        .map_err(|e| e.to_string())?
        .insert(stream_job.clone(), child);

    // killing the process ends the wait below
    let answered = Arc::new(AtomicBool::new(false));
    let timed_out = Arc::new(AtomicBool::new(false));
    {
        let (app, job) = (app.clone(), stream_job.clone());
        let (answered, timed_out) = (answered.clone(), timed_out.clone());
        std::thread::spawn(move || {
            let deadline = Instant::now() + STREAM_START_TIMEOUT;
            while Instant::now() < deadline {
                if answered.load(Ordering::SeqCst) {
                    return;
                }
                std::thread::sleep(Duration::from_millis(200));
            }
            if !answered.load(Ordering::SeqCst) {
                timed_out.store(true, Ordering::SeqCst);
                kill_child(&app, &job);
            }
        });
    }

    let mut reply = None;
    while let Some(event) = rx.recv().await {
        match event {
            CommandEvent::Stdout(output) => {
                reply = parse_stream_reply(&output);
                if reply.is_some() {
                    break;
                }
            }
            CommandEvent::Terminated(_) => break,
            _ => {}
        }
    }
    answered.store(true, Ordering::SeqCst);
    let result = if timed_out.load(Ordering::SeqCst) {
        Err("MEGA stream did not start in time".into())
    } else {
        reply.unwrap_or_else(|| Err("MEGA stream process exited early".into()))
    };
    match result {
        Ok(mut out) => {
            out["job_id"] = serde_json::json!(stream_job);
            Ok(out)
        }
        Err(error) => {
            kill_child(&app, &stream_job);
            Err(error)
        }
    }
}

#[tauri::command]
async fn iwara_login(
    app: AppHandle,
    email: String,
    password: String,
    cloudflare_bypass: Option<bool>,
) -> Result<serde_json::Value, String> {
    let mut args = vec![
        "iwara".into(),
        "login".into(),
        "--json".into(),
        "--email".into(),
        email,
        "--password".into(),
        password,
    ];
    if cloudflare_bypass.unwrap_or(false) {
        args.push("--cloudflare-bypass".into());
    }
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn iwara_login_token(
    app: AppHandle,
    token: String,
    cloudflare_bypass: Option<bool>,
) -> Result<serde_json::Value, String> {
    let mut args = vec![
        "iwara".into(),
        "login".into(),
        "--json".into(),
        "--token-stdin".into(),
    ];
    if cloudflare_bypass.unwrap_or(false) {
        args.push("--cloudflare-bypass".into());
    }
    run_udl_json_with_input(&app, args, Some(token.trim())).await
}

#[tauri::command]
async fn iwara_logout(app: AppHandle) -> Result<serde_json::Value, String> {
    run_udl_json(
        &app,
        vec!["iwara".into(), "logout".into(), "--json".into()],
    )
    .await
}

#[tauri::command]
async fn iwara_whoami(
    app: AppHandle,
    cloudflare_bypass: Option<bool>,
) -> Result<serde_json::Value, String> {
    let mut args = vec!["iwara".into(), "whoami".into(), "--json".into()];
    if cloudflare_bypass.unwrap_or(false) {
        args.push("--cloudflare-bypass".into());
    }
    run_udl_json(&app, args).await
}

#[tauri::command]
async fn iwara_import_following(
    app: AppHandle,
    cloudflare_bypass: Option<bool>,
    max_pages: Option<u32>,
    sync: Option<bool>,
    output: Option<String>,
) -> Result<serde_json::Value, String> {
    let settings = load_settings_file(&app);
    let mut args = vec![
        "iwara".into(),
        "import-following".into(),
        "--json".into(),
        "--max-pages".into(),
        max_pages.unwrap_or(100).to_string(),
    ];
    if cloudflare_bypass.unwrap_or(settings.iwara_cloudflare_bypass) {
        args.push("--cloudflare-bypass".into());
    }
    if sync.unwrap_or(false) {
        args.push("--sync".into());
        let out = output
            .filter(|s| !s.trim().is_empty())
            .or_else(|| {
                settings
                    .site_dirs
                    .get("iwara")
                    .filter(|s| !s.trim().is_empty())
                    .cloned()
            })
            .unwrap_or_else(|| settings.download_dir.clone());
        if out.trim().is_empty() {
            return Err("請先設定下載目錄再同步".into());
        }
        args.push("-o".into());
        args.push(out);
    }
    let payload = run_udl_json(&app, args).await?;
    if payload["sync"].is_object() {
        save_iwara_sync(&app, &Ok(payload["sync"].clone()), false)?;
    }
    Ok(payload)
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct UpdaterInfo {
    enabled: bool,
    reason: String,
    pubkey_present: bool,
}

fn updater_pubkey() -> String {
    std::env::var("TAURI_UPDATER_PUBKEY")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .or_else(|| {
            // optional baked key from tauri.conf.json plugins.updater.pubkey
            None
        })
        .unwrap_or_default()
}

#[tauri::command]
fn updater_status() -> UpdaterInfo {
    let key = updater_pubkey();
    let baked = option_env!("UDL_UPDATER_PUBKEY").unwrap_or("").trim();
    let pubkey_present = !key.is_empty() || !baked.is_empty();
    if pubkey_present {
        UpdaterInfo {
            enabled: true,
            reason: "已設定簽章公鑰，可檢查 GitHub Releases 更新".into(),
            pubkey_present: true,
        }
    } else {
        UpdaterInfo {
            enabled: false,
            reason: "未設定更新簽章公鑰（TAURI_UPDATER_PUBKEY／UDL_UPDATER_PUBKEY），自動更新已停用；請從 GitHub Releases 手動安裝。詳見 docs/updater.md".into(),
            pubkey_present: false,
        }
    }
}

#[tauri::command]
fn show_main_window(app: AppHandle) -> Result<(), String> {
    if let Some(win) = app.get_webview_window("main") {
        win.show().map_err(|e| e.to_string())?;
        win.set_focus().map_err(|e| e.to_string())?;
    }
    Ok(())
}

#[tauri::command]
fn set_tray_tooltip(app: AppHandle, text: String) -> Result<(), String> {
    if let Some(tray) = app.tray_by_id("main") {
        tray.set_tooltip(Some(text)).map_err(|e| e.to_string())?;
    }
    Ok(())
}

fn setup_tray(app: &AppHandle) -> Result<(), Box<dyn std::error::Error>> {
    let show_i = MenuItem::with_id(app, "show", "顯示視窗", true, None::<&str>)?;
    let quit_i = MenuItem::with_id(app, "quit", "結束", true, None::<&str>)?;
    let sep = PredefinedMenuItem::separator(app)?;
    let menu = Menu::with_items(app, &[&show_i, &sep, &quit_i])?;

    let _tray = TrayIconBuilder::with_id("main")
        .tooltip("整合下載器")
        .icon(app.default_window_icon().cloned().ok_or("no default icon")?)
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id.as_ref() {
            "show" => {
                let _ = show_main_window(app.clone());
            }
            "quit" => {
                app.exit(0);
            }
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                let app = tray.app_handle();
                let _ = show_main_window(app.clone());
            }
        })
        .build(app)?;
    Ok(())
}

/// The GeeTest window runs third-party scripts, so app commands answer to our own page only.
fn main_window_only(
    commands: impl Fn(tauri::ipc::Invoke) -> bool + Send + Sync + 'static,
) -> impl Fn(tauri::ipc::Invoke) -> bool + Send + Sync + 'static {
    move |invoke| {
        if invoke.message.webview_ref().label() != "main" {
            invoke.resolver.reject("command not allowed from this window");
            return true;
        }
        commands(invoke)
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let updater_enabled = {
        let env_key = updater_pubkey();
        let baked = option_env!("UDL_UPDATER_PUBKEY").unwrap_or("").trim();
        !env_key.is_empty() || !baked.is_empty()
    };

    let mut builder = tauri::Builder::default()
        // must stay first: a second start hands over here and exits before it does anything
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            if let Some(win) = app.get_webview_window("main") {
                let _ = win.unminimize();
            }
            let _ = show_main_window(app.clone());
        }))
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_clipboard_manager::init())
        .plugin(hotkey::init_plugin().build())
        .manage(JobState {
            children: Mutex::new(HashMap::new()),
        })
        .manage(IwaraSyncStore::default());

    if updater_enabled {
        builder = builder.plugin(tauri_plugin_updater::Builder::new().build());
    }

    builder
        .setup(|app| {
            if let Err(e) = setup_tray(app.handle()) {
                eprintln!("tray setup skipped: {e}");
            }
            let result = hotkey::reregister(app.handle());
            if !result.ok {
                for msg in result.conflicts.iter().chain(result.errors.iter()) {
                    eprintln!("[hotkey] {msg}");
                }
            }
            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                let settings = load_settings_file(window.app_handle());
                // hiding the GeeTest window would keep its label taken and block reopening it
                if settings.minimize_to_tray && window.label() == "main" {
                    api.prevent_close();
                    let _ = window.hide();
                }
            }
            // left alone it keeps the app running without a main window, and a
            // new start only hands over to this process
            if matches!(event, WindowEvent::Destroyed) && window.label() == "main" {
                let _ = close_geetest_window(window.app_handle().clone());
            }
        })
        .invoke_handler(main_window_only(tauri::generate_handler![
            get_settings,
            save_settings,
            hotkey::register_clipboard_hotkeys,
            hotkey::check_hotkey_binding,
            get_mcp_client_config,
            set_proxy_password,
            clear_proxy_password,
            set_zip_password,
            clear_zip_password,
            zip_passwords_list,
            zip_passwords_add,
            zip_passwords_update,
            zip_passwords_remove,
            zip_passwords_reorder,
            get_app_paths,
            resolve_url,
            page_scan,
            probe_url,
            probe_bilibili,
            bili_login_status,
            bili_login_qr,
            bili_login_qr_poll,
            bili_login_cookie,
            bili_login_refresh,
            bili_login_logout,
            bili_login_sms_captcha,
            bili_login_sms_send,
            bili_login_sms,
            open_geetest_window,
            close_geetest_window,
            ffmpeg_status,
            install_ffmpeg,
            ytdlp_status,
            install_ytdlp,
            ytdlp_update_check,
            gallerydl_status,
            gallerydl_sites,
            start_download,
            stop_downloads,
            running_jobs,
            queue_set_status,
            queue_add,
            open_path,
            read_local_image,
            history_list,
            history_delete,
            host_limits_list,
            host_limits_reset,
            queue_list,
            queue_stamp,
            schedule_status,
            schedule_list,
            schedule_set,
            schedule_delete,
            schedule_reset_once,
            schedule_complete_once,
            schedule_profile_list,
            schedule_profile_set,
            schedule_profile_delete,
            schedule_quota,
            system_power_action,
            naming_preview,
            rules_test,
            repair_scan,
            repair_fix,
            system_accent,
            iwara_browse,
            iwara_preview,
            iwara_enqueue,
            iwara_subscribe,
            iwara_unsubscribe,
            iwara_subscriptions,
            iwara_sync,
            iwara_sync_state,
            iwara_new_items,
            iwara_mark_seen,
            iwara_sections,
            iwara_section_add,
            iwara_section_remove,
            iwara_section_fetch,
            iwara_login,
            iwara_login_token,
            iwara_logout,
            iwara_whoami,
            iwara_import_following,
            mega_browse,
            mega_login,
            mega_logout,
            mega_whoami,
            mega_stream,
            updater_status,
            show_main_window,
            set_tray_tooltip
        ]))
        .build(tauri::generate_context!())
        .expect("error while running tauri application")
        .run(|app, event| {
            if let RunEvent::Exit = event {
                stop_children_on_exit(app);
            }
        });
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir() -> PathBuf {
        let dir = std::env::temp_dir().join(format!("udl-test-{}", Uuid::new_v4()));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn stream_reply_is_the_first_json_object() {
        assert_eq!(parse_stream_reply(b"\n"), None);
        assert_eq!(parse_stream_reply(b"{\n"), None);
        let ok = parse_stream_reply(b"note\n{\"url\":\"http://127.0.0.1:1/t\"}\n");
        assert_eq!(ok.unwrap().unwrap()["url"], "http://127.0.0.1:1/t");
        let failed = parse_stream_reply(b"{\"ok\":false,\"error\":\"ENOENT\"}");
        assert_eq!(failed, Some(Err("ENOENT".into())));
    }

    #[test]
    fn bilibili_selection_reaches_the_core() {
        let mut args = Vec::new();
        append_bilibili_selection(&mut args, None, Some(String::new()), None);
        assert!(args.is_empty());
        append_bilibili_selection(&mut args, Some("2,9".into()), Some("BV1".into()), Some(3));
        assert_eq!(args, ["--pages", "2,9", "--items", "BV1", "--page", "3"]);
    }

    #[test]
    fn queue_db_path_follows_the_core_rules() {
        let path = |vars: &[(&str, &str)]| {
            queue_db_path(
                |key| vars.iter().find(|(k, _)| *k == key).map(|(_, v)| v.into()),
                Some("app".into()),
            )
        };
        assert_eq!(path(&[]), Some(Path::new("app").join("udl.sqlite3")));
        let data = ("UDL_DATA_DIR", "data");
        assert_eq!(path(&[data]), Some(Path::new("data").join("udl.sqlite3")));
        assert_eq!(path(&[data, ("UDL_DB", "q.db")]), Some("q.db".into()));
    }

    #[test]
    fn queue_file_stamp_changes_with_either_file() {
        let dir = temp_dir();
        let db = dir.join("udl.sqlite3");
        assert_eq!(queue_file_stamp(&db), None);

        fs::write(&db, "a").unwrap();
        let mut seen = vec![queue_file_stamp(&db).unwrap()];
        assert_eq!(queue_file_stamp(&db).as_ref(), seen.last());

        fs::write(&db, "ab").unwrap();
        seen.push(queue_file_stamp(&db).unwrap());
        let wal = dir.join("udl.sqlite3-wal");
        fs::write(&wal, "a").unwrap();
        seen.push(queue_file_stamp(&db).unwrap());
        // a full -wal is overwritten from the start: same size, new time
        let file = fs::File::options().write(true).open(&wal).unwrap();
        file.set_modified(std::time::SystemTime::UNIX_EPOCH + Duration::from_secs(1_000_000_000))
            .unwrap();
        seen.push(queue_file_stamp(&db).unwrap());

        for pair in seen.windows(2) {
            assert_ne!(pair[0], pair[1]);
        }
        fs::remove_dir_all(dir).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn queue_file_stamp_finds_the_wal_of_a_linked_database() {
        let dir = temp_dir();
        let real = dir.join("real.sqlite3");
        let link = dir.join("udl.sqlite3");
        std::os::unix::fs::symlink(&real, &link).unwrap();
        // broken link: null, so the core is asked every time
        assert_eq!(queue_file_stamp(&link), None);

        fs::write(&real, "a").unwrap();
        let before = queue_file_stamp(&link).unwrap();
        fs::write(dir.join("real.sqlite3-wal"), "a").unwrap();
        assert_ne!(queue_file_stamp(&link).unwrap(), before);
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn iwara_sync_outcome_restarts_the_interval_only_when_it_should() {
        let before = IwaraSyncState {
            timer_from: Some(1),
            ..Default::default()
        };
        let ok = serde_json::json!({"key": "a", "error": null});
        let bad = serde_json::json!({"key": "b", "error": "Traceback\nHTTP 403"});
        let payload = |rows: &[&serde_json::Value]| {
            Ok(serde_json::json!({"new_total": 3, "enqueued_total": 2, "results": rows}))
        };
        let offline = Err("udl exited Some(1): boom\n".to_string());
        // result, automatic, interval restarts, failed subscriptions
        let cases = [
            (payload(&[&ok]), false, true, 0),
            (payload(&[]), false, true, 0),
            (payload(&[&ok, &bad]), false, true, 1),
            (payload(&[&bad]), false, false, 1),
            (payload(&[&bad]), true, true, 1),
            (offline.clone(), false, false, 0),
            (offline.clone(), true, true, 0),
        ];
        for (result, auto, restarts, failed) in cases {
            let state = iwara_sync_outcome(&before, &result, auto, 9);
            assert_eq!(state.timer_from, Some(if restarts { 9 } else { 1 }));
            assert_eq!(state.finished_at, Some(9));
            assert_eq!(state.failed.len(), failed);
        }

        let part = iwara_sync_outcome(&before, &payload(&[&ok, &bad]), true, 9);
        assert_eq!((part.subscriptions, part.new_total, part.enqueued_total), (2, 3, 2));
        assert_eq!(part.failed, ["b"]);
        assert_eq!(part.error.as_deref(), Some("HTTP 403"));
        let more = serde_json::json!({"key": "c", "error": null, "incomplete": true});
        let state = iwara_sync_outcome(&before, &payload(&[&ok, &more]), true, 9);
        assert_eq!((state.incomplete, state.error), (vec!["c".to_string()], None));
        let late = serde_json::json!({"key": "d", "error": "HTTP 403", "skipped": true});
        let state = iwara_sync_outcome(&before, &payload(&[&bad, &late]), false, 9);
        assert_eq!((state.subscriptions, state.timer_from), (1, Some(1)));
        assert_eq!((state.failed, state.skipped), (vec!["b".to_string()], vec!["d".to_string()]));
        let state = iwara_sync_outcome(&before, &offline, true, 9);
        assert_eq!(state.error.as_deref(), Some("udl exited Some(1): boom"));
        let odd = Ok(serde_json::json!({"ok": false, "error": "no"}));
        assert_eq!(iwara_sync_outcome(&before, &odd, true, 9).error.as_deref(), Some("no"));
    }

    #[test]
    fn iwara_sync_state_survives_a_restart_and_a_broken_disk() {
        let dir = temp_dir();
        let file = dir.join("iwara-sync.json");
        let state = IwaraSyncState {
            timer_from: Some(5),
            ..Default::default()
        };
        assert_eq!(IwaraSyncStore::default().get(&file), IwaraSyncState::default());
        IwaraSyncStore::default().set(&file, &state);
        assert_eq!(IwaraSyncStore::default().get(&file), state);
        fs::write(&file, "{").unwrap();
        assert_eq!(IwaraSyncStore::default().get(&file), IwaraSyncState::default());

        let store = IwaraSyncStore::default();
        let missing = dir.join("missing").join("iwara-sync.json");
        store.set(&missing, &state);
        assert_eq!(store.get(&missing), state);
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn many_jobs_are_split_into_short_commands() {
        let ids: Vec<String> = (0..1000).map(|_| Uuid::new_v4().to_string()).collect();
        let commands = set_status_commands(&ids, "cancelled");
        for args in &commands {
            assert!(args.join(" ").len() < 32_767 / 2);
        }
        let sent: Vec<&str> = commands.iter().flat_map(|args| args[2].split(',')).collect();
        assert_eq!(sent, ids);
        assert!(set_status_commands(&[], "cancelled").is_empty());
    }

    #[test]
    fn repair_issues_are_not_on_the_command_line() {
        let issue = serde_json::json!({"job_id": "a", "file_row_id": 1, "title": "x\ny"});
        let issues = serde_json::Value::Array(vec![issue; 500]);
        let (args, input) = repair_selection(vec!["a".into()], vec![1], Some(issues.clone()));
        assert_eq!(args, ["--issues", "-"]);
        let line = input.unwrap();
        // the core reads a single line
        assert_eq!(line.matches('\n').count(), 1);
        assert_eq!(serde_json::from_str::<serde_json::Value>(&line).unwrap(), issues);

        let (args, input) = repair_selection(vec!["a".into()], vec![1], None);
        assert_eq!(args, ["--job-id", "a", "--file-row-id", "1"]);
        assert_eq!(input, None);
    }

    #[test]
    fn iwara_auto_sync_is_off_by_default() {
        assert_eq!(AppSettings::default().iwara_auto_sync_minutes, 0);
        let old: AppSettings = serde_json::from_str(r#"{"downloadDir": "/d"}"#).unwrap();
        assert_eq!(old.iwara_auto_sync_minutes, 0);
    }
}
