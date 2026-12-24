//! DNS Shield for umbrelOS: the filtering resolver runs in this process and
//! nftables sends it every port 53 query from the Umbrel and its apps.

use std::net::IpAddr;
use std::sync::{mpsc, Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use anyhow::{anyhow, bail, Context, Result};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream, UdpSocket};
use tokio::sync::watch;

use dns_core::{DnsEngine, NoopProtector};

use crate::models::{
    DnsConnectOptions, DnsLiveQuery, DnsLiveSnapshot, DnsRuntimeStatus, DnsWindowsGamingStatus,
};
use crate::linux_net;

struct RunningServer {
    stop: watch::Sender<bool>,
    join: Option<std::thread::JoinHandle<()>>,
    engine: Arc<DnsEngine>,
    runtime: tokio::runtime::Handle,
    bind_address: String,
    started_at: u64,
}

static SERVER: OnceLock<Mutex<Option<RunningServer>>> = OnceLock::new();
static GAMING_PIN: OnceLock<Mutex<Option<(Instant, dns_core::upstream::Target, f64)>>> =
    OnceLock::new();

fn server_cell() -> &'static Mutex<Option<RunningServer>> {
    SERVER.get_or_init(|| Mutex::new(None))
}

fn gaming_pin() -> &'static Mutex<Option<(Instant, dns_core::upstream::Target, f64)>> {
    GAMING_PIN.get_or_init(|| Mutex::new(None))
}

pub fn is_active() -> bool {
    server_cell()
        .lock()
        .map(|cell| cell.is_some())
        .unwrap_or(false)
}

pub fn connect(options: DnsConnectOptions) -> Result<DnsRuntimeStatus> {
    if is_active() {
        disconnect()?;
    }
    let (config, _, _) = crate::dns_shield::engine_config(&options)?;
    let engine = DnsEngine::new(config, Arc::new(NoopProtector))
        .context("building the DNS shield engine")?;
    if !crate::engine::is_elevated() {
        bail!("DNS Shield needs the Vesper engine container to run as root");
    }
    linux_net::add_dns_addresses().context("adding the DNS Shield address")?;
    let (stop, join, runtime_handle, bind_address) =
        spawn_engine(engine.clone(), linux_net::DNS_PORT)?;
    // Prove that the resolver answers before anything is pointed at it.
    if let Err(error) = verify_canary().and_then(|()| linux_net::set_dns_redirect(true)) {
        let _ = linux_net::set_dns_redirect(false);
        stop_engine(stop, Some(join));
        return Err(error);
    }
    let mut cell = server_cell()
        .lock()
        .map_err(|_| anyhow!("DNS shield lock poisoned"))?;
    *cell = Some(RunningServer {
        stop,
        join: Some(join),
        engine,
        runtime: runtime_handle,
        bind_address,
        started_at: crate::unix_now(),
    });
    drop(cell);
    Ok(status())
}

pub fn disconnect() -> Result<()> {
    let _ = linux_net::wlan_disengage();
    let redirect = linux_net::set_dns_redirect(false);
    if let Some(mut server) = take_server() {
        let _ = server.engine.disable_gaming();
        stop_engine(server.stop, server.join.take());
    }
    redirect
}

pub fn status() -> DnsRuntimeStatus {
    let Ok(cell) = server_cell().lock() else {
        return disconnected_status("DNS shield lock is unavailable", Some("lock_poisoned"));
    };
    let Some(server) = cell.as_ref() else {
        return disconnected_status("", None);
    };
    let snapshot = server.engine.telemetry().snapshot(u64::MAX, 1);
    let gaming = server.engine.gaming_status();
    let wlan = linux_net::wlan_status();
    DnsRuntimeStatus {
        phase: "connected".into(),
        message: "Filtering DNS for the Umbrel and its apps".into(),
        bind_address: server.bind_address.clone(),
        elevated: crate::engine::is_elevated(),
        system_dns: true,
        adapters: linux_net::uplinks().len() as u32,
        resolver_id: snapshot.resolver_id.clone(),
        resolver_label: snapshot.resolver_label.clone(),
        transport: snapshot.transport.clone(),
        upstream_name: snapshot.upstream_name.clone(),
        queries: snapshot.queries,
        blocked: snapshot.blocked,
        cache_hits: snapshot.cache_hits,
        cache_samples: snapshot.cached_samples,
        avg_cached_latency_us: snapshot.avg_cached_latency_us,
        gaming_enabled: gaming.enabled,
        gaming_resolver: gaming.pinned_resolver,
        gaming_jitter_ms: gaming.jitter_ms,
        gaming_prewarmed: gaming.prewarmed_domains,
        gaming_cache_hit_us: gaming.cache_hit_us,
        wifi_optimized: wlan.active
            && wlan.media_streaming == Some(true)
            && wlan.background_scan == Some(false),
        wifi_adapter: wlan.adapter,
        ethernet_direct: wlan.ethernet_only,
        wlan_message: Some(wlan.message),
        media_streaming: wlan.media_streaming,
        background_scan: wlan.background_scan,
        started_at: Some(server.started_at),
        ..DnsRuntimeStatus::default()
    }
}

pub fn live_snapshot(since_seq: u64, limit: u32) -> DnsLiveSnapshot {
    let Ok(cell) = server_cell().lock() else {
        return DnsLiveSnapshot::default();
    };
    let Some(server) = cell.as_ref() else {
        return DnsLiveSnapshot::default();
    };
    let snapshot = server
        .engine
        .telemetry()
        .snapshot(since_seq, limit.clamp(1, 500) as usize);
    let gaming = server.engine.gaming_status();
    DnsLiveSnapshot {
        seq: snapshot.seq,
        queries: snapshot.queries,
        blocked: snapshot.blocked,
        cache_hits: snapshot.cache_hits,
        cache_misses: snapshot.cache_misses,
        forwarded: snapshot.forwarded,
        errors: snapshot.errors,
        avg_cached_latency_us: snapshot.avg_cached_latency_us,
        gaming_enabled: gaming.enabled,
        gaming_resolver: gaming.pinned_resolver,
        gaming_jitter_ms: gaming.jitter_ms,
        gaming_prewarmed: gaming.prewarmed_domains,
        gaming_cache_hit_us: gaming.cache_hit_us,
        events: snapshot
            .events
            .into_iter()
            .map(|event| DnsLiveQuery {
                seq: event.seq,
                domain: event.domain,
                qtype: event.qtype,
                decision: event.decision,
                latency_us: event.latency_us,
                protocol: event.protocol,
                upstream_name: event.upstream_name,
                timestamp_ms: event.timestamp_ms,
            })
            .collect(),
    }
}

pub async fn toggle_gaming() -> Result<DnsWindowsGamingStatus> {
    let engine = {
        let cell = server_cell()
            .lock()
            .map_err(|_| anyhow!("DNS shield lock poisoned"))?;
        cell.as_ref()
            .map(|server| server.engine.clone())
            .context("DNS Shield is not running")?
    };
    if engine.gaming_status().enabled {
        let status = engine.disable_gaming()?;
        let _ = linux_net::wlan_disengage();
        return Ok(gaming_status(status));
    }
    let cached = gaming_pin()
        .lock()
        .ok()
        .and_then(|pin| pin.as_ref().cloned())
        .filter(|(at, _, _)| at.elapsed() < Duration::from_secs(300));
    let from_cache = cached.is_some();
    let (target, jitter_ms) = match cached {
        Some((_, target, jitter)) => (target, jitter),
        None => (
            dns_core::upstream::Target::from_id("google-ecs", None)
                .or_else(|| dns_core::upstream::Target::from_id("cloudflare-fast", None))
                .context("the default Gaming Mode resolver is unavailable")?,
            0.0,
        ),
    };
    engine
        .enable_gaming_fast(target, jitter_ms)
        .await
        .context("engaging Gaming Mode")?;
    let _ = linux_net::wlan_engage();
    let upgrade_engine = engine.clone();
    tokio::spawn(async move {
        let Ok((winner, winner_jitter)) = race_gaming_resolver().await else {
            return;
        };
        let current = upgrade_engine.gaming_status();
        if !current.enabled {
            return;
        }
        let improvement =
            !from_cache || winner_jitter + 1.5 < current.jitter_ms || current.jitter_ms == 0.0;
        if improvement && (current.pinned_resolver != winner.label || current.jitter_ms == 0.0) {
            let _ = upgrade_engine.retarget_gaming(winner.clone(), winner_jitter);
            if let Ok(mut pin) = gaming_pin().lock() {
                *pin = Some((Instant::now(), winner, winner_jitter));
            }
        }
    });
    Ok(gaming_status(engine.gaming_status()))
}

async fn race_gaming_resolver() -> Result<(dns_core::upstream::Target, f64)> {
    let ids: Vec<String> = dns_core::presets::GAMING_PRESET_IDS
        .iter()
        .map(|id| (*id).to_string())
        .collect();
    let results = dns_core::race(dns_core::RaceOptions {
        preset_ids: ids,
        direct_resolver: None,
        samples: 5,
    })
    .await
    .context("racing DNS resolvers for Gaming Mode")?;
    let candidates: Vec<dns_core::gaming::GamingCandidate> = results
        .iter()
        .map(|result| dns_core::gaming::GamingCandidate {
            ecs: dns_core::presets::is_ecs(&result.preset_id),
            rtt_ms: result.median_ms,
            jitter_ms: result.jitter_ms,
            loss_pct: if result.successes > 0 {
                result.loss_pct
            } else {
                100.0
            },
        })
        .collect();
    let best = dns_core::gaming::rank_gaming(&candidates)
        .and_then(|index| results.get(index))
        .context("no DNS resolver answered the Gaming Mode race")?;
    let target = dns_core::upstream::Target::from_id(&best.preset_id, None)
        .context("the winning DNS preset disappeared")?;
    Ok((target, best.jitter_ms))
}

pub fn set_gaming_screen(screen_on: bool) -> bool {
    let Ok(cell) = server_cell().lock() else {
        return false;
    };
    let Some(server) = cell.as_ref() else {
        return false;
    };
    let _guard = server.runtime.enter();
    server.engine.set_gaming_screen(screen_on);
    server.engine.gaming_status().enabled
}

pub fn reload_filter() -> Result<()> {
    let engine = {
        let cell = server_cell()
            .lock()
            .map_err(|_| anyhow!("DNS shield lock poisoned"))?;
        cell.as_ref().map(|server| server.engine.clone())
    };
    let Some(engine) = engine else {
        return Ok(());
    };
    let directory = crate::runtime::data_dir()?;
    let path = directory.join("filters").join("filter_active.vft");
    if path.is_file() {
        engine.reload_filter(&path)?;
    }
    Ok(())
}

pub fn apply_override(domain: &str, allow: bool) -> Result<()> {
    let engine = {
        let cell = server_cell()
            .lock()
            .map_err(|_| anyhow!("DNS shield lock poisoned"))?;
        cell.as_ref().map(|server| server.engine.clone())
    };
    if let Some(engine) = engine {
        engine.apply_override(domain, allow)?;
    }
    Ok(())
}

pub fn remove_override(domain: &str) -> Result<()> {
    let engine = {
        let cell = server_cell()
            .lock()
            .map_err(|_| anyhow!("DNS shield lock poisoned"))?;
        cell.as_ref().map(|server| server.engine.clone())
    };
    if let Some(engine) = engine {
        engine.remove_override(domain)?;
    }
    Ok(())
}

pub fn clear_runtime_overrides() -> Result<()> {
    let engine = {
        let cell = server_cell()
            .lock()
            .map_err(|_| anyhow!("DNS shield lock poisoned"))?;
        cell.as_ref().map(|server| server.engine.clone())
    };
    if let Some(engine) = engine {
        engine.clear_overrides()?;
    }
    Ok(())
}

fn verify_canary() -> Result<()> {
    let mut query = vec![0x56, 0x53, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0];
    for label in dns_core::HEALTHCHECK_DOMAIN.split('.') {
        query.push(label.len() as u8);
        query.extend(label.as_bytes());
    }
    query.extend([0, 0, 1, 0, 1]);
    let socket = std::net::UdpSocket::bind((linux_net::DNS_V4, 0))?;
    socket.set_read_timeout(Some(Duration::from_secs(2)))?;
    let mut answer = [0u8; 1500];
    for _ in 0..3 {
        socket.send_to(&query, (linux_net::DNS_V4, linux_net::DNS_PORT))?;
        if let Ok(size) = socket.recv(&mut answer) {
            // Same id, and at least one answer record.
            if size > 12 && answer[..2] == query[..2] && answer[7] > 0 {
                return Ok(());
            }
        }
    }
    bail!("the DNS Shield resolver did not answer its self-test")
}

fn gaming_status(status: dns_core::gaming::GamingStatus) -> DnsWindowsGamingStatus {
    let wlan = linux_net::wlan_status();
    DnsWindowsGamingStatus {
        enabled: status.enabled,
        pinned_resolver: status.pinned_resolver,
        jitter_ms: status.jitter_ms,
        prewarmed_domains: status.prewarmed_domains,
        cache_hit_us: status.cache_hit_us,
        wifi_optimized: wlan.active
            && wlan.media_streaming == Some(true)
            && wlan.background_scan == Some(false),
        wifi_adapter: wlan.adapter,
        ethernet_direct: wlan.ethernet_only,
        wlan_message: Some(wlan.message),
        media_streaming: wlan.media_streaming,
        background_scan: wlan.background_scan,
    }
}

fn take_server() -> Option<RunningServer> {
    server_cell().lock().ok().and_then(|mut cell| cell.take())
}

fn stop_engine(stop: watch::Sender<bool>, join: Option<std::thread::JoinHandle<()>>) {
    let _ = stop.send(true);
    if let Some(join) = join {
        let _ = join.join();
    }
}

fn disconnected_status(message: &str, error: Option<&str>) -> DnsRuntimeStatus {
    DnsRuntimeStatus {
        phase: "disconnected".into(),
        message: message.to_string(),
        elevated: crate::engine::is_elevated(),
        error_code: error.map(str::to_string),
        ..DnsRuntimeStatus::default()
    }
}

fn spawn_engine(
    engine: Arc<DnsEngine>,
    port: u16,
) -> Result<(
    watch::Sender<bool>,
    std::thread::JoinHandle<()>,
    tokio::runtime::Handle,
    String,
)> {
    let (ready_tx, ready_rx) =
        mpsc::channel::<Result<(tokio::runtime::Handle, String), String>>();
    let (stop_tx, stop_rx) = watch::channel(false);
    let join = std::thread::Builder::new()
        .name("vesper-dns".into())
        .spawn(move || {
            let runtime = match tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
            {
                Ok(runtime) => runtime,
                Err(error) => {
                    let _ = ready_tx.send(Err(format!("{error:#}")));
                    return;
                }
            };
            let handle = runtime.handle().clone();
            runtime.block_on(async move {
                match bind_listeners(port).await {
                    Ok(bound) => {
                        let label = bound.label.clone();
                        let _ = ready_tx.send(Ok((handle, label)));
                        serve(engine, bound, stop_rx).await;
                    }
                    Err(error) => {
                        let _ = ready_tx.send(Err(format!("{error:#}")));
                    }
                }
            });
        })
        .context("spawning the DNS shield thread")?;
    match ready_rx.recv_timeout(Duration::from_secs(10)) {
        Ok(Ok((handle, label))) => Ok((stop_tx, join, handle, label)),
        Ok(Err(error)) => {
            let _ = join.join();
            bail!("{error}");
        }
        Err(error) => {
            let _ = stop_tx.send(true);
            let _ = join.join();
            bail!("the DNS shield did not bind in time: {error}");
        }
    }
}

struct BoundSockets {
    label: String,
    v4_udp: UdpSocket,
    v4_tcp: TcpListener,
    v6_udp: Option<UdpSocket>,
    v6_tcp: Option<TcpListener>,
}

async fn bind_listeners(port: u16) -> Result<BoundSockets> {
    let (v4_udp, v4_tcp) = bind(linux_net::DNS_V4, port).await?;
    let (v6_udp, v6_tcp) = if linux_net::ipv6_enabled() {
        let (udp, tcp) = bind(linux_net::DNS_V6, port).await?;
        (Some(udp), Some(tcp))
    } else {
        (None, None)
    };
    Ok(BoundSockets {
        label: format!("{}:{port}", linux_net::DNS_V4),
        v4_udp,
        v4_tcp,
        v6_udp,
        v6_tcp,
    })
}

async fn bind(address: &str, port: u16) -> Result<(UdpSocket, TcpListener)> {
    let address: IpAddr = address.parse()?;
    let udp = UdpSocket::bind((address, port))
        .await
        .with_context(|| format!("binding UDP {address} port {port}"))?;
    let tcp = TcpListener::bind((address, port))
        .await
        .with_context(|| format!("binding TCP {address} port {port}"))?;
    Ok((udp, tcp))
}

async fn serve(engine: Arc<DnsEngine>, bound: BoundSockets, stop: watch::Receiver<bool>) {
    match (bound.v6_udp, bound.v6_tcp) {
        (Some(v6_udp), Some(v6_tcp)) => {
            tokio::join!(
                serve_pair(engine.clone(), bound.v4_udp, bound.v4_tcp, stop.clone()),
                serve_pair(engine, v6_udp, v6_tcp, stop),
            );
        }
        _ => {
            serve_pair(engine, bound.v4_udp, bound.v4_tcp, stop).await;
        }
    }
}

async fn serve_pair(
    engine: Arc<DnsEngine>,
    udp: UdpSocket,
    tcp: TcpListener,
    mut stop: watch::Receiver<bool>,
) {
    let udp = Arc::new(udp);
    let mut buffer = vec![0u8; 65_535];
    loop {
        tokio::select! {
            changed = stop.changed() => {
                if changed.is_err() || *stop.borrow() {
                    break;
                }
            }
            received = udp.recv_from(&mut buffer) => {
                match received {
                    Ok((size, peer)) => {
                        let query = buffer[..size].to_vec();
                        let engine = engine.clone();
                        let socket = udp.clone();
                        tokio::spawn(async move {
                            let answer = engine.handle_query(&query).await;
                            let _ = socket.send_to(&answer, peer).await;
                        });
                    }
                    Err(_) => {
                        if *stop.borrow() {
                            break;
                        }
                        tokio::time::sleep(Duration::from_millis(10)).await;
                    }
                }
            }
            accepted = tcp.accept() => {
                match accepted {
                    Ok((stream, _)) => {
                        let engine = engine.clone();
                        tokio::spawn(async move {
                            let _ = handle_tcp(stream, engine).await;
                        });
                    }
                    Err(_) => {
                        if *stop.borrow() {
                            break;
                        }
                        tokio::time::sleep(Duration::from_millis(20)).await;
                    }
                }
            }
        }
    }
}

async fn handle_tcp(mut stream: TcpStream, engine: Arc<DnsEngine>) -> Result<()> {
    let _ = stream.set_nodelay(true);
    loop {
        let mut length = [0u8; 2];
        if tokio::time::timeout(Duration::from_secs(10), stream.read_exact(&mut length))
            .await
            .is_err()
        {
            return Ok(());
        }
        let size = u16::from_be_bytes(length) as usize;
        if size == 0 {
            return Ok(());
        }
        let mut query = vec![0u8; size];
        tokio::time::timeout(Duration::from_secs(10), stream.read_exact(&mut query))
            .await
            .map_err(|_| anyhow!("DNS TCP read timed out"))??;
        let answer = engine.handle_query(&query).await;
        let send_len = answer.len().min(u16::MAX as usize);
        stream.write_all(&(send_len as u16).to_be_bytes()).await?;
        stream.write_all(&answer[..send_len]).await?;
        stream.flush().await?;
    }
}
