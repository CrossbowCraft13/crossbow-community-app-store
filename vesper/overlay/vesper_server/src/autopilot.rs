//! Keeps the connection the user asked for alive.
//!
//! On a desktop the app window does this job. Here the browser tab may be
//! closed, so the engine itself reconnects after a crash or a dropped network,
//! resumes after a reboot, and keeps the firewall in step with Docker.

use std::sync::{Arc, Mutex as StdMutex, OnceLock};
use std::time::{Duration, Instant};

use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use tokio::sync::{Mutex, Notify};
use vpn_core::manifest::{EndpointNode, LocationBucket};
use vpn_core::models::{
    DnsConnectOptions, DnsRuntimeStatus, Preferences, TunnelConnectOptions, TunnelMetrics,
    TunnelStatus,
};
use vpn_core::secrets::{open_secret_store, SecretStore};
use vpn_core::{api, linux_dns, linux_net, runtime, supervisor};

const TICK: Duration = Duration::from_secs(3);
const RETRY_MAX: Duration = Duration::from_secs(60);
const SESSION_KEY: &str = "umbrel-session";
const MAX_NODES: usize = 12;

#[derive(Clone, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Session {
    Vpn {
        options: TunnelConnectOptions,
        /// Set when the server came from the public directory. Private servers
        /// are never swapped for another one.
        country: Option<String>,
    },
    Dns(DnsConnectOptions),
}

#[derive(Clone, Default, Serialize, Deserialize)]
struct Wanted {
    active: bool,
    session: Option<Session>,
}

/// Held for the duration of every connect and disconnect.
static OPERATION: Mutex<()> = Mutex::const_new(());
static WANTED: StdMutex<Wanted> = StdMutex::new(Wanted {
    active: false,
    session: None,
});
/// The phase to report while OPERATION is held.
static ACTIVITY: StdMutex<Option<&'static str>> = StdMutex::new(None);
static INTERRUPT: Notify = Notify::const_new();
static SECRETS: OnceLock<Arc<dyn SecretStore>> = OnceLock::new();

fn lock<T>(mutex: &StdMutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

struct Activity;

impl Activity {
    fn begin(phase: &'static str) -> Self {
        *lock(&ACTIVITY) = Some(phase);
        Self
    }
}

impl Drop for Activity {
    fn drop(&mut self) {
        *lock(&ACTIVITY) = None;
    }
}

fn preferences() -> Preferences {
    runtime::store()
        .and_then(|store| store.preferences())
        .unwrap_or_default()
}

fn wants_kill_switch(options: &TunnelConnectOptions) -> bool {
    options.transport == "tun" && preferences().kill_switch
}

/// The session holds server credentials, so it goes into the encrypted store.
fn secrets() -> Result<&'static Arc<dyn SecretStore>> {
    if let Some(store) = SECRETS.get() {
        return Ok(store);
    }
    let directory = runtime::data_dir()?.join("session");
    std::fs::create_dir_all(&directory)?;
    let store = open_secret_store(&directory)?;
    Ok(SECRETS.get_or_init(|| store))
}

fn remember(update: impl FnOnce(&mut Wanted)) {
    let snapshot = {
        let mut wanted = lock(&WANTED);
        update(&mut wanted);
        wanted.clone()
    };
    let saved = serde_json::to_string(&snapshot)
        .context("encoding the session")
        .and_then(|text| secrets()?.set(SESSION_KEY, &text));
    if let Err(error) = saved {
        eprintln!("[vesper] could not save the session: {error:#}");
    }
}

fn recall() -> Wanted {
    secrets()
        .and_then(|store| store.get(SESSION_KEY))
        .ok()
        .flatten()
        .and_then(|text| serde_json::from_str(&text).ok())
        .unwrap_or_default()
}

pub async fn start() {
    let mut saved = recall();
    // The rules only survive if the engine died without being stopped.
    let crashed = saved.active && linux_net::table_present();
    saved.active = saved.session.is_some() && (crashed || preferences().launch_at_startup);
    let engage = saved.active
        && matches!(&saved.session, Some(Session::Vpn { options, .. }) if wants_kill_switch(options));
    linux_net::recover(engage);
    if engage {
        // Nothing may leave before the tunnel is up.
        if let Err(error) = linux_net::set_kill_switch(true) {
            eprintln!("[vesper] kill switch: {error:#}");
        }
    }
    if saved.active {
        println!("[vesper] resuming the last connection");
    }
    *lock(&WANTED) = saved;
    linux_net::warn_about_reverse_path_filter();
    tokio::spawn(watch());
}

pub async fn shutdown() {
    lock(&WANTED).active = false;
    INTERRUPT.notify_waiters();
    let _operation = OPERATION.lock().await;
    let _ = supervisor::disconnect().await;
    let _ = tokio::task::spawn_blocking(|| {
        let _ = linux_dns::disconnect();
        linux_net::shutdown();
    })
    .await;
}

async fn watch() {
    let mut failures = 0u32;
    let mut next_attempt = Instant::now();
    let mut last_error = String::new();
    loop {
        if let Ok(Err(error)) = tokio::task::spawn_blocking(linux_net::sync).await {
            let text = format!("{error:#}");
            if text != last_error {
                eprintln!("[vesper] network rules: {text}");
            }
            last_error = text;
        } else {
            last_error.clear();
        }
        let wanted = lock(&WANTED).clone();
        if !wanted.active {
            failures = 0;
            next_attempt = Instant::now();
        } else if Instant::now() >= next_attempt {
            if let Ok(_operation) = OPERATION.try_lock() {
                // The user may have changed their mind before the lock was taken.
                let wanted = lock(&WANTED).clone();
                if let Some(session) = wanted.session.filter(|_| wanted.active) {
                    tokio::select! {
                        healthy = keep_alive(session, failures) => {
                            if healthy {
                                failures = 0;
                            } else {
                                failures += 1;
                                let wait = TICK * 2u32.saturating_pow(failures.min(5));
                                next_attempt = Instant::now() + wait.min(RETRY_MAX);
                            }
                        }
                        _ = INTERRUPT.notified() => {}
                    }
                }
            }
        }
        tokio::time::sleep(TICK).await;
    }
}

async fn keep_alive(session: Session, failures: u32) -> bool {
    match session {
        Session::Dns(options) => {
            linux_dns::is_active() || api::windows_dns_connect(options).await.is_ok()
        }
        Session::Vpn {
            mut options,
            country,
        } => {
            let status = supervisor::status().await;
            if status.phase == "connected" {
                return true;
            }
            let _activity = Activity::begin("reconnecting");
            if let Some(message) = status.message {
                eprintln!("[vesper] tunnel is down: {message}");
            }
            if let Some(country) = country.filter(|_| failures >= 2) {
                // Public servers come and go; ask the directory for current ones.
                let nodes = replacements(&country).await;
                if !nodes.is_empty() {
                    options.nodes = nodes;
                }
            }
            let status = api::tunnel_connect(options).await;
            if status.phase == "connected" {
                println!("[vesper] reconnected via {}", status.location);
                return true;
            }
            eprintln!(
                "[vesper] reconnect failed: {}",
                status.message.unwrap_or_default()
            );
            false
        }
    }
}

async fn replacements(country: &str) -> Vec<EndpointNode> {
    let fresh = tokio::time::timeout(Duration::from_secs(20), api::load_directory(None)).await;
    let locations = match fresh {
        Ok(Ok(load)) => load.manifest.locations,
        _ => directory(),
    };
    pick_nodes(&locations, country, preferences().tunnel_mode == "fastest")
}

fn directory() -> Vec<LocationBucket> {
    api::load_cached_directory()
        .ok()
        .flatten()
        .map(|load| load.manifest.locations)
        .unwrap_or_default()
}

/// Best servers of the chosen country, followed by the rest of the world only
/// when the user asked for "fastest" rather than for a place.
fn pick_nodes(locations: &[LocationBucket], country: &str, anywhere: bool) -> Vec<EndpointNode> {
    let mut nodes: Vec<(bool, &EndpointNode)> = locations
        .iter()
        .filter(|bucket| anywhere || bucket.country_code == country)
        .flat_map(|bucket| {
            let elsewhere = bucket.country_code != country;
            bucket.nodes.iter().map(move |node| (elsewhere, node))
        })
        .collect();
    nodes.sort_by(|left, right| {
        left.0
            .cmp(&right.0)
            .then(right.1.quality_score.total_cmp(&left.1.quality_score))
    });
    nodes
        .into_iter()
        .take(MAX_NODES)
        .map(|(_, node)| node.clone())
        .collect()
}

fn country_of(options: &TunnelConnectOptions) -> Option<String> {
    let first = options.nodes.first()?;
    directory()
        .into_iter()
        .find(|bucket| bucket.nodes.iter().any(|node| node.id == first.id))
        .map(|bucket| bucket.country_code)
}

pub async fn connect_vpn(options: TunnelConnectOptions) -> TunnelStatus {
    INTERRUPT.notify_waiters();
    let _operation = OPERATION.lock().await;
    let _activity = Activity::begin("connecting");
    if linux_dns::is_active() {
        let _ = api::windows_dns_disconnect().await;
    }
    let protected = linux_net::kill_switch_active();
    let session = Session::Vpn {
        country: country_of(&options),
        options: options.clone(),
    };
    let status = api::tunnel_connect(options).await;
    let connected = status.phase == "connected";
    if !connected && !protected {
        let _ = supervisor::disconnect().await;
    }
    remember(|wanted| {
        // With an armed kill switch the Umbrel stays offline and keeps trying,
        // instead of quietly falling back to the normal connection.
        wanted.active = connected || protected;
        if wanted.active {
            wanted.session = Some(session);
        }
    });
    status
}

pub async fn disconnect_vpn() -> Result<TunnelStatus> {
    lock(&WANTED).active = false;
    INTERRUPT.notify_waiters();
    let _operation = OPERATION.lock().await;
    remember(|wanted| wanted.active = false);
    api::tunnel_disconnect().await
}

pub async fn vpn_status() -> TunnelStatus {
    let activity = *lock(&ACTIVITY);
    if let Some(phase) = activity {
        return pending(phase);
    }
    let status = supervisor::status().await;
    let wanted = lock(&WANTED).clone();
    let expected = wanted.active && matches!(wanted.session, Some(Session::Vpn { .. }));
    if status.phase != "connected" && expected {
        return pending("reconnecting");
    }
    status
}

fn pending(phase: &'static str) -> TunnelStatus {
    let reconnecting = phase == "reconnecting";
    TunnelStatus {
        phase: phase.into(),
        message: Some(
            match (reconnecting, linux_net::kill_switch_active()) {
                (true, true) => "Reconnecting. The kill switch is blocking other traffic.",
                (true, false) => "Reconnecting…",
                _ => "Starting tunnel…",
            }
            .into(),
        ),
        ..TunnelStatus::default()
    }
}

pub async fn metrics() -> TunnelMetrics {
    if lock(&ACTIVITY).is_some() {
        return TunnelMetrics {
            message: Some("The tunnel is starting".into()),
            ..TunnelMetrics::default()
        };
    }
    supervisor::metrics().await
}

pub async fn connect_dns(options: DnsConnectOptions) -> Result<DnsRuntimeStatus> {
    INTERRUPT.notify_waiters();
    let _operation = OPERATION.lock().await;
    let status = api::windows_dns_connect(options.clone()).await?;
    remember(|wanted| {
        wanted.active = true;
        wanted.session = Some(Session::Dns(options));
    });
    Ok(status)
}

pub async fn disconnect_dns() -> Result<DnsRuntimeStatus> {
    let _operation = OPERATION.lock().await;
    let is_dns = matches!(lock(&WANTED).session, Some(Session::Dns(_)));
    if is_dns {
        remember(|wanted| wanted.active = false);
    }
    api::windows_dns_disconnect().await
}

/// Called after preferences or firewall rules changed.
pub async fn apply_settings() -> Result<()> {
    let wanted = lock(&WANTED).clone();
    tokio::task::spawn_blocking(move || {
        if let Some(Session::Vpn { options, .. }) = wanted.session.filter(|_| wanted.active) {
            let engage = wants_kill_switch(&options);
            if engage != linux_net::kill_switch_active() {
                return linux_net::set_kill_switch(engage);
            }
        }
        linux_net::sync()
    })
    .await?
}

#[cfg(test)]
mod tests {
    use super::*;
    use vpn_core::manifest::{LocationTier, NodeConfig, ProtocolKind};

    fn node(id: &str, quality: f32) -> EndpointNode {
        serde_json::from_value(serde_json::json!({
            "id": id, "host": "203.0.113.1", "port": 443,
            "protocol": ProtocolKind::Trojan, "display_name": id,
            "credential_hash": "", "latency_ms": 1, "ci_latency_ms": 1,
            "median_rtt_ms": 1, "jitter_ms": 1, "uptime_ratio": 1.0,
            "packet_stability": 1.0, "quality_score": quality,
            "throughput_kbps": 1, "stealth_capable": false, "exit_ip": "",
            "verified_at": 0, "config": NodeConfig::default()
        }))
        .unwrap()
    }

    fn bucket(code: &str, nodes: Vec<EndpointNode>) -> LocationBucket {
        LocationBucket {
            country_code: code.into(),
            country_name: code.into(),
            city: String::new(),
            tier: LocationTier::Tier1,
            nodes,
        }
    }

    #[test]
    fn replacements_stay_in_the_chosen_country_unless_fastest() {
        let locations = [
            bucket("NL", vec![node("nl", 0.9)]),
            bucket("DE", vec![node("de-slow", 0.2), node("de-fast", 0.5)]),
        ];
        let ids = |anywhere| {
            pick_nodes(&locations, "DE", anywhere)
                .into_iter()
                .map(|node| node.id)
                .collect::<Vec<_>>()
        };
        assert_eq!(ids(false), ["de-fast", "de-slow"]);
        assert_eq!(ids(true), ["de-fast", "de-slow", "nl"]);
    }
}
