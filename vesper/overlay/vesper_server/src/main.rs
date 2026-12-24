//! Vesper on umbrelOS runs as two processes from one binary.
//!
//! `vesper engine` owns the VPN. It needs the host network and NET_ADMIN, so it
//! does not listen on the network at all, only on a unix socket.
//! `vesper web` is unprivileged. It serves the UI and forwards `/api` to that
//! socket. Umbrel's app proxy (and its login) sits in front of it.

mod autopilot;
mod dispatch;
mod engine;
mod rpc;
mod web;

use anyhow::{bail, Result};

fn setting(name: &str, fallback: &str) -> String {
    std::env::var(name)
        .ok()
        .filter(|value| !value.trim().is_empty())
        .unwrap_or_else(|| fallback.to_string())
}

fn main() -> Result<()> {
    let mode = std::env::args().nth(1).unwrap_or_default();
    if mode == "engine" {
        engine::take_group()?;
    }
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()?;
    runtime.block_on(async {
        match mode.as_str() {
            "engine" => engine::run().await,
            "web" => web::run().await,
            _ => bail!("usage: vesper <engine|web>"),
        }
    })
}

/// Resolves on SIGTERM (docker stop) or Ctrl-C.
async fn stopped() {
    use tokio::signal::unix::{signal, SignalKind};
    let mut term = signal(SignalKind::terminate()).expect("SIGTERM handler");
    tokio::select! {
        _ = term.recv() => {}
        _ = tokio::signal::ctrl_c() => {}
    }
}
