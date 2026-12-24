//! The desktop platform API for umbrelOS. Function names mirror
//! `api_windows.rs` because the shared UI calls them by those names.

use anyhow::{bail, Context, Result};
use base64::Engine as _;

use crate::models::{
    DnsConnectOptions, DnsLiveSnapshot, DnsRuntimeStatus, DnsSettings, DnsWindowsGamingStatus,
    KillSwitchStatus, WindowsAppEntry, WindowsFirewallStatus, WindowsPlatformStatus,
    WindowsRecoveryStatus, WindowsWlanStatus,
};
use crate::{dns_shield, linux_dns, linux_net, runtime, supervisor};

const MAX_QR_IMAGE: usize = 12 * 1024 * 1024;

pub fn firewall_status() -> WindowsFirewallStatus {
    let rules = runtime::store()
        .and_then(|store| store.firewall_rules())
        .unwrap_or_default();
    let blocked: Vec<String> = rules
        .iter()
        .filter(|rule| !rule.allow_wifi || !rule.allow_mobile)
        .map(|rule| rule.id.clone())
        .collect();
    let (transport, adapter) = linux_net::active_transport();
    WindowsFirewallStatus {
        transport,
        adapter,
        elevated: crate::engine::is_elevated(),
        rule_count: blocked.len() as u32,
        message: if blocked.is_empty() {
            "All Umbrel apps can use the network".into()
        } else {
            "Rules are enforced on this Umbrel".into()
        },
        blocked,
    }
}

pub fn firewall_sync() -> Result<WindowsFirewallStatus> {
    linux_net::sync()?;
    Ok(firewall_status())
}

pub fn firewall_cleanup() -> Result<u32> {
    linux_net::sync()?;
    Ok(0)
}

pub fn platform_status() -> WindowsPlatformStatus {
    let preferences = runtime::store()
        .and_then(|store| store.preferences())
        .unwrap_or_default();
    WindowsPlatformStatus {
        elevated: crate::engine::is_elevated(),
        launch_at_startup: preferences.launch_at_startup,
        minimize_to_tray: false,
        kill_switch_active: linux_net::kill_switch_active(),
        wintun_present: std::path::Path::new("/dev/net/tun").exists(),
        engine_present: crate::engine::engine_binary_path()
            .map(|path| path.is_file())
            .unwrap_or(false),
        recovery_pending: false,
        recovery: WindowsRecoveryStatus::default(),
    }
}

pub fn relaunch_elevated(_start: Option<String>) -> Result<()> {
    Ok(())
}

/// "Launch at startup" means "connect when the Umbrel starts" here.
pub fn set_launch_at_startup(enabled: bool) -> Result<bool> {
    let store = runtime::store()?;
    let mut preferences = store.preferences()?;
    preferences.launch_at_startup = enabled;
    Ok(store.save_preferences(&preferences)?.launch_at_startup)
}

pub async fn pick_executable() -> Result<Option<String>> {
    Ok(None)
}

pub async fn pick_image() -> Result<Option<String>> {
    Ok(None)
}

/// The browser hands over the picked picture as a data URL.
pub async fn decode_qr_image(source: String) -> Result<String> {
    let encoded = source
        .strip_prefix("data:")
        .and_then(|rest| rest.split_once(";base64,"))
        .map(|(_, data)| data.to_string())
        .context("only pictures picked in the browser can be decoded")?;
    if encoded.len() > MAX_QR_IMAGE * 4 / 3 + 4 {
        bail!("the picture is larger than 12 MB");
    }
    tokio::task::spawn_blocking(move || {
        let bytes = base64::engine::general_purpose::STANDARD
            .decode(encoded)
            .context("decoding the picture")?;
        decode_qr_bytes(&bytes)
    })
    .await
    .context("joining the QR decoder")?
}

fn decode_qr_bytes(bytes: &[u8]) -> Result<String> {
    let mut reader = image::ImageReader::new(std::io::Cursor::new(bytes)).with_guessed_format()?;
    let mut limits = image::Limits::default();
    limits.max_image_width = Some(12_000);
    limits.max_image_height = Some(12_000);
    limits.max_alloc = Some(256 * 1024 * 1024);
    reader.limits(limits);
    let picture = reader.decode().context("reading the picture")?.to_luma8();
    let mut prepared = rqrr::PreparedImage::prepare(picture);
    for grid in prepared.detect_grids() {
        if let Ok((_, content)) = grid.decode() {
            if !content.trim().is_empty() {
                return Ok(content);
            }
        }
    }
    bail!("no QR code was detected in the selected image")
}

pub async fn import_qr_clipboard() -> Result<Option<String>> {
    Ok(None)
}

pub async fn installed_apps() -> Result<Vec<WindowsAppEntry>> {
    tokio::task::spawn_blocking(linux_net::installed_apps)
        .await
        .context("joining the app list")?
}

pub fn kill_switch_status() -> KillSwitchStatus {
    let active = linux_net::kill_switch_active();
    KillSwitchStatus {
        active,
        physical_adapters: linux_net::uplinks().len() as u32,
        filters: if active { 2 } else { 0 },
        message: if active {
            "Traffic that misses the tunnel is blocked".into()
        } else {
            "The kill switch is not engaged".into()
        },
    }
}

pub async fn dns_connect(options: DnsConnectOptions) -> Result<DnsRuntimeStatus> {
    crate::integrity::engine_guard("dns")?;
    let tunnel = supervisor::status().await;
    if tunnel.phase == "connected" {
        bail!("disconnect the VPN tunnel before switching to DNS Shield");
    }
    let saved = dns_shield::save_settings(DnsSettings {
        resolver_id: options.resolver_id.clone(),
        block_mode: options.block_mode.clone(),
    })?;
    let options = DnsConnectOptions {
        resolver_id: options.resolver_id,
        block_mode: saved.block_mode,
        blocked_packages: Vec::new(),
    };
    tokio::task::spawn_blocking(move || linux_dns::connect(options))
        .await
        .context("joining the DNS shield startup")?
}

pub async fn dns_disconnect() -> Result<DnsRuntimeStatus> {
    tokio::task::spawn_blocking(linux_dns::disconnect)
        .await
        .context("joining the DNS shield shutdown")??;
    Ok(linux_dns::status())
}

pub fn dns_status() -> DnsRuntimeStatus {
    linux_dns::status()
}

pub fn dns_live(since_seq: u64, limit: u32) -> DnsLiveSnapshot {
    linux_dns::live_snapshot(since_seq, limit)
}

pub async fn dns_toggle_gaming() -> Result<DnsWindowsGamingStatus> {
    crate::integrity::engine_guard("gaming")?;
    linux_dns::toggle_gaming().await
}

pub fn dns_set_screen(screen_on: bool) -> bool {
    linux_dns::set_gaming_screen(screen_on)
}

pub fn dns_reload_filter() -> Result<()> {
    linux_dns::reload_filter()
}

pub fn dns_apply_override(domain: String, allow: bool) -> Result<()> {
    linux_dns::apply_override(&domain, allow)
}

pub fn dns_clear_runtime_overrides() -> Result<()> {
    linux_dns::clear_runtime_overrides()
}

pub fn recovery_report() -> WindowsRecoveryStatus {
    WindowsRecoveryStatus::default()
}

pub fn wlan_status() -> WindowsWlanStatus {
    linux_net::wlan_status()
}

pub fn wlan_engage() -> Result<WindowsWlanStatus> {
    crate::integrity::engine_guard("gaming")?;
    linux_net::wlan_engage()
}

pub fn wlan_disengage() -> WindowsWlanStatus {
    linux_net::wlan_disengage()
}
