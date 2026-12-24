use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::time::{Duration, Instant};

use anyhow::{bail, Context, Result};
use axum::extract::{DefaultBodyLimit, Path};
use axum::http::{HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use serde_json::{json, Value};
use vpn_core::linux_net;

use crate::rpc::{arg, blocking, to_json, Args, RpcError};
use crate::{autopilot, dispatch};

/// Rule sets are uploaded as base64 and may be 8 MB each.
const BODY_LIMIT: usize = 24 * 1024 * 1024;
const UI_PREFIX: &str = "ui:";

pub fn socket_path() -> PathBuf {
    PathBuf::from(crate::setting("VESPER_SOCKET", "/run/vesper/engine.sock"))
}

/// The firewall recognises the core and sing-box by group id. Must happen
/// before any thread starts, because the id is per thread on Linux.
pub fn take_group() -> Result<()> {
    if unsafe { libc::setgid(linux_net::ENGINE_GID) } != 0 {
        bail!(
            "the engine must run as root: {}",
            std::io::Error::last_os_error()
        );
    }
    Ok(())
}

pub async fn run() -> Result<()> {
    linux_net::supported()?;
    let data = crate::setting("VESPER_DATA_DIR", "/data");
    vpn_core::api::init_core(Some(data)).context("starting the Vesper core")?;
    autopilot::start().await;

    let path = socket_path();
    if let Some(directory) = path.parent() {
        std::fs::create_dir_all(directory)?;
    }
    let _ = std::fs::remove_file(&path);
    let listener = tokio::net::UnixListener::bind(&path)
        .with_context(|| format!("listening on {}", path.display()))?;
    // The web process runs as an unprivileged user. Only the two Vesper
    // containers mount this directory.
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o666))?;
    println!("[vesper] engine ready on {}", path.display());

    let app = Router::new()
        .route("/api/health", get(|| async { "ok" }))
        .route("/api/rpc/{name}", post(call))
        .layer(DefaultBodyLimit::max(BODY_LIMIT));
    tokio::select! {
        served = async { axum::serve(listener, app).await } => served?,
        _ = crate::stopped() => {}
    }
    println!("[vesper] restoring the Umbrel's normal network");
    let _ = std::fs::remove_file(&path);
    autopilot::shutdown().await;
    Ok(())
}

async fn call(Path(name): Path<String>, headers: HeaderMap, body: String) -> Response {
    // Another website cannot set this header without a CORS preflight, which
    // is never granted, so it cannot steer the VPN through a logged-in browser.
    if !headers.contains_key("x-vesper") {
        return (StatusCode::FORBIDDEN, "missing x-vesper header").into_response();
    }
    // Detached, so that closing the tab does not abort a half-made tunnel.
    let result = tokio::spawn(async move {
        let args: Args = if body.trim().is_empty() {
            Args::new()
        } else {
            serde_json::from_str(&body).map_err(|error| RpcError::bad(error.to_string()))?
        };
        handle(&name, args).await
    })
    .await
    .unwrap_or_else(|error| Err(anyhow::Error::from(error).into()));
    match result {
        Ok(value) => Json(json!({ "result": value })).into_response(),
        Err(error) => (error.status, Json(json!({ "error": error.message }))).into_response(),
    }
}

async fn handle(name: &str, mut args: Args) -> Result<Value, RpcError> {
    match name {
        // Started once by this process, not by each browser tab.
        "init_core" => to_json(blocking(vpn_core::runtime::status).await??),
        "tunnel_connect" => to_json(autopilot::connect_vpn(arg(&mut args, "options")?).await),
        "tunnel_disconnect" => to_json(autopilot::disconnect_vpn().await?),
        "tunnel_status" => to_json(autopilot::vpn_status().await),
        "tunnel_metrics" => to_json(autopilot::metrics().await),
        "windows_dns_connect" => to_json(autopilot::connect_dns(arg(&mut args, "options")?).await?),
        "windows_dns_disconnect" => to_json(autopilot::disconnect_dns().await?),
        "save_preferences" | "firewall_save_rule" | "firewall_remove_rule" | "firewall_reset" => {
            let result = dispatch::dispatch(name, args).await?;
            autopilot::apply_settings().await?;
            Ok(result)
        }
        "ui_get" => {
            let key = ui_key(&mut args)?;
            to_json(blocking(move || vpn_core::runtime::store()?.kv_get(&key)).await??)
        }
        "ui_set" => {
            let key = ui_key(&mut args)?;
            let value: Option<String> = arg(&mut args, "value")?;
            to_json(
                blocking(move || {
                    let store = vpn_core::runtime::store()?;
                    match value {
                        Some(value) => store.kv_set(&key, &value),
                        None => store.kv_delete(&key),
                    }
                })
                .await??,
            )
        }
        "measure_speed" => to_json(measure_speed().await),
        _ => dispatch::dispatch(name, args).await,
    }
}

fn ui_key(args: &mut Args) -> Result<String, RpcError> {
    let key: String = arg(args, "key")?;
    if key.is_empty() || key.len() > 128 {
        return Err(RpcError::bad("invalid key"));
    }
    Ok(format!("{UI_PREFIX}{key}"))
}

/// Download speed through the active tunnel in Mbps, or null.
async fn measure_speed() -> Option<f64> {
    let status = autopilot::vpn_status().await;
    if status.phase != "connected" {
        return None;
    }
    let mut builder = reqwest::Client::builder()
        .connect_timeout(Duration::from_secs(10))
        .timeout(Duration::from_secs(30));
    if status.transport == "proxy" {
        let proxy = format!("socks5h://127.0.0.1:{}", status.mixed_port?);
        builder = builder.proxy(reqwest::Proxy::all(proxy).ok()?);
    }
    let client = builder.build().ok()?;
    for (url, range) in [
        ("https://speed.cloudflare.com/__down?bytes=2097152", None),
        (
            "https://proof.ovh.net/files/10Mb.dat",
            Some("bytes=0-2097151"),
        ),
    ] {
        let mut request = client.get(url);
        if let Some(range) = range {
            request = request.header("range", range);
        }
        let started = Instant::now();
        let Ok(response) = request.send().await.and_then(|r| r.error_for_status()) else {
            continue;
        };
        let Ok(body) = response.bytes().await else {
            continue;
        };
        if body.len() >= 262_144 {
            return Some(body.len() as f64 * 8.0 / 1e6 / started.elapsed().as_secs_f64());
        }
    }
    None
}
