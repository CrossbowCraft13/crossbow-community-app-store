//! Host networking for the umbrelOS build: policy routing exceptions, the kill
//! switch, the per-app firewall, app bypass and the DNS Shield redirect.
//!
//! sing-box owns the TUN device and its own routing rules (preference 9000 and
//! up). Everything here sits in front of those rules, so that
//!   * replies to connections that came in from the network keep leaving the way
//!     they came (dashboards, port-forwarded apps, SSH),
//!   * Docker networks stay reachable, and
//!   * bypassed apps use the normal network.
//! All packet filtering lives in one nftables table that is replaced atomically.

use std::collections::{BTreeMap, BTreeSet};
use std::io::{Read, Write};
use std::process::{Command, Stdio};
use std::sync::Mutex;
use std::time::Duration;

use anyhow::{anyhow, bail, Context, Result};
use serde_json::Value;

use crate::models::WindowsAppEntry;

pub const TUN_NAME: &str = "vesper0";
pub const TABLE: &str = "vesper";
/// Sockets opened by the core and by sing-box carry this group id.
pub const ENGINE_GID: u32 = 7373;
/// Bit used in both the packet mark and the conntrack mark for "use the normal
/// network". Outside Tailscale's 0xff0000 mask.
const MARK: &str = "0x1000000";
static MARK_BIT: libc::c_int = 0x1000000;
const RULE_MARK: u32 = 8900;
const RULE_DIRECT: u32 = 8901;
const ENGINE_RULES: std::ops::RangeInclusive<u32> = 9000..=9010;

pub const DNS_V4: &str = "198.18.53.53";
pub const DNS_V6: &str = "fd53:7665:7370::53";
pub const DNS_PORT: u16 = 15353;

const PRIVATE_V4: &str = "10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/4, 255.255.255.255/32";
const PRIVATE_V6: &str = "::1/128, fc00::/7, fe80::/10, ff00::/8";

#[derive(Default)]
struct State {
    tunnel: bool,
    kill_switch: bool,
    dns: bool,
    applied: String,
    routes: String,
}

static STATE: Mutex<State> = Mutex::new(State {
    tunnel: false,
    kill_switch: false,
    dns: false,
    applied: String::new(),
    routes: String::new(),
});

fn state() -> std::sync::MutexGuard<'static, State> {
    STATE
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct Snapshot {
    pub tunnel: bool,
    pub kill_switch: bool,
    pub dns: bool,
    pub lan_dns_direct: bool,
    pub ipv6: bool,
    pub uplinks: BTreeSet<String>,
    pub bridges: BTreeSet<String>,
    pub bridge_subnets: BTreeSet<String>,
    pub bypass: BTreeSet<String>,
    pub no_internet: BTreeSet<String>,
    pub no_lan: BTreeSet<String>,
}

impl Snapshot {
    fn idle(&self) -> bool {
        !self.tunnel
            && !self.kill_switch
            && !self.dns
            && self.no_internet.is_empty()
            && self.no_lan.is_empty()
    }
}

fn quoted(values: &BTreeSet<String>) -> String {
    values
        .iter()
        .map(|value| format!("\"{value}\""))
        .collect::<Vec<_>>()
        .join(", ")
}

fn plain(values: &BTreeSet<String>) -> String {
    values.iter().cloned().collect::<Vec<_>>().join(", ")
}

/// Renders the complete table. Pure, so it can be unit tested.
pub fn render(snapshot: &Snapshot) -> String {
    // "add" then "delete" makes the replacement work whether or not it exists.
    let mut out = format!("add table inet {TABLE}\ndelete table inet {TABLE}\n");
    if snapshot.idle() {
        return out;
    }
    let uplinks = quoted(&snapshot.uplinks);
    let bridges = quoted(&snapshot.bridges);
    let subnets = plain(&snapshot.bridge_subnets);
    let not_docker = if subnets.is_empty() {
        String::new()
    } else {
        format!("ip daddr != {{ {subnets} }} ")
    };
    out.push_str(&format!("table inet {TABLE} {{\n"));

    // Everything below relies on knowing which flows were opened from outside.
    out.push_str("  chain pre {\n    type filter hook prerouting priority -145; policy accept;\n");
    if !uplinks.is_empty() {
        out.push_str(&format!(
            "    iifname {{ {uplinks} }} ct direction original ct mark set ct mark or {MARK}\n"
        ));
    }
    out.push_str(&format!(
        "    iifname != \"{TUN_NAME}\" ct mark and {MARK} == {MARK} meta mark set meta mark or {MARK}\n"
    ));
    if !snapshot.bypass.is_empty() {
        out.push_str(&format!(
            "    ip saddr {{ {} }} meta mark set meta mark or {MARK}\n",
            plain(&snapshot.bypass)
        ));
    }
    out.push_str("  }\n");
    out.push_str(&format!(
        "  chain out {{\n    type route hook output priority -145; policy accept;\n    ct mark and {MARK} == {MARK} meta mark set meta mark or {MARK}\n  }}\n"
    ));

    if !snapshot.no_internet.is_empty() || !snapshot.no_lan.is_empty() {
        out.push_str("  chain apps {\n    type filter hook forward priority -5; policy accept;\n");
        out.push_str(&format!("    ct mark and {MARK} == {MARK} ct direction reply accept\n"));
        if !snapshot.no_internet.is_empty() {
            out.push_str(&format!(
                "    ip saddr {{ {} }} ip daddr != {{ {PRIVATE_V4} }} counter reject\n",
                plain(&snapshot.no_internet)
            ));
        }
        if !snapshot.no_lan.is_empty() {
            // The app still needs name lookups, so port 53 stays open.
            out.push_str(&format!(
                "    ip saddr {{ {} }} ip daddr {{ {PRIVATE_V4} }} {not_docker}meta l4proto {{ tcp, udp }} th dport != 53 counter reject\n",
                plain(&snapshot.no_lan)
            ));
        }
        out.push_str("  }\n");
    }

    if snapshot.kill_switch && !uplinks.is_empty() {
        out.push_str("  chain kill {\n");
        out.push_str(&format!("    ct mark and {MARK} == {MARK} accept\n"));
        out.push_str(&format!("    meta mark and {MARK} == {MARK} accept\n"));
        out.push_str(&format!("    meta skgid {ENGINE_GID} accept\n"));
        out.push_str("    udp dport { 67, 547 } accept\n");
        if !snapshot.lan_dns_direct {
            out.push_str("    meta l4proto { tcp, udp } th dport 53 counter reject\n");
        }
        out.push_str(&format!("    ip daddr {{ {PRIVATE_V4} }} accept\n"));
        out.push_str(&format!("    ip6 daddr {{ {PRIVATE_V6} }} accept\n"));
        out.push_str("    counter reject\n  }\n");
        for hook in ["output", "forward"] {
            out.push_str(&format!(
                "  chain kill_{hook} {{\n    type filter hook {hook} priority 5; policy accept;\n    oifname {{ {uplinks} }} jump kill\n  }}\n"
            ));
        }
    }

    if snapshot.dns {
        out.push_str("  chain dns_pre {\n    type nat hook prerouting priority -110; policy accept;\n");
        if !bridges.is_empty() {
            let not_bypassed = if snapshot.bypass.is_empty() {
                String::new()
            } else {
                format!("ip saddr != {{ {} }} ", plain(&snapshot.bypass))
            };
            out.push_str(&format!(
                "    iifname {{ {bridges} }} {not_bypassed}{not_docker}meta l4proto {{ tcp, udp }} th dport 53 dnat ip to {DNS_V4}:{DNS_PORT}\n"
            ));
        }
        out.push_str("  }\n");
        out.push_str("  chain dns_out {\n    type nat hook output priority -110; policy accept;\n");
        out.push_str(&format!("    meta skgid {ENGINE_GID} accept\n"));
        out.push_str(&format!(
            "    ip daddr != 127.0.0.0/8 {not_docker}meta l4proto {{ tcp, udp }} th dport 53 dnat ip to {DNS_V4}:{DNS_PORT}\n"
        ));
        if snapshot.ipv6 {
            out.push_str(&format!(
                "    ip6 daddr != ::1 meta l4proto {{ tcp, udp }} th dport 53 dnat ip6 to [{DNS_V6}]:{DNS_PORT}\n"
            ));
        }
        out.push_str("  }\n");
        if !uplinks.is_empty() {
            out.push_str(&format!(
                "  chain dns_in {{\n    type filter hook input priority 0; policy accept;\n    iifname {{ {uplinks} }} meta l4proto {{ tcp, udp }} th dport {DNS_PORT} drop\n  }}\n"
            ));
        }
    }
    out.push_str("}\n");
    out
}

/// (family flag, preference, selector) for every rule that must exist.
pub fn rules(snapshot: &Snapshot) -> Vec<(&'static str, u32, String)> {
    let mut rules = Vec::new();
    if !snapshot.tunnel {
        return rules;
    }
    rules.push(("-4", RULE_MARK, format!("fwmark {MARK}/{MARK}")));
    if snapshot.ipv6 {
        rules.push(("-6", RULE_MARK, format!("fwmark {MARK}/{MARK}")));
        rules.push(("-6", RULE_DIRECT, "to ff00::/8".into()));
    }
    rules.push(("-4", RULE_DIRECT, "to 224.0.0.0/4".into()));
    for subnet in &snapshot.bridge_subnets {
        rules.push(("-4", RULE_DIRECT, format!("to {subnet}")));
    }
    if snapshot.lan_dns_direct {
        for subnet in ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"] {
            rules.push(("-4", RULE_DIRECT, format!("to {subnet}")));
        }
    }
    rules
}

fn run(program: &str, args: &[&str]) -> Result<String> {
    let output = Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .output()
        .with_context(|| format!("running {program}"))?;
    if !output.status.success() {
        bail!(
            "{program} {}: {}",
            args.join(" "),
            String::from_utf8_lossy(&output.stderr).trim()
        );
    }
    Ok(String::from_utf8_lossy(&output.stdout).into_owned())
}

fn nft(script: &str) -> Result<()> {
    let mut child = Command::new("nft")
        .args(["-f", "-"])
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .context("running nft")?;
    child
        .stdin
        .take()
        .context("nft stdin")?
        .write_all(script.as_bytes())?;
    let output = child.wait_with_output()?;
    if !output.status.success() {
        bail!(
            "nftables rejected the Vesper rules: {}",
            String::from_utf8_lossy(&output.stderr).trim()
        );
    }
    Ok(())
}

fn delete_rules(preference: u32) {
    let preference = preference.to_string();
    for family in ["-4", "-6"] {
        for _ in 0..64 {
            if run("ip", &[family, "rule", "del", "pref", &preference]).is_err() {
                break;
            }
        }
    }
}

/// sing-box removes its rules when it exits cleanly. This covers a crash.
pub fn purge_engine_rules() {
    for preference in ENGINE_RULES {
        delete_rules(preference);
    }
}

fn apply_rules(wanted: &[(&'static str, u32, String)]) -> Result<()> {
    delete_rules(RULE_MARK);
    delete_rules(RULE_DIRECT);
    for (family, preference, selector) in wanted {
        let preference = preference.to_string();
        let mut args = vec![*family, "rule", "add", "pref", preference.as_str()];
        args.extend(selector.split(' '));
        args.extend(["lookup", "main"]);
        run("ip", &args)?;
    }
    Ok(())
}

fn rules_present() -> bool {
    run("ip", &["-4", "rule", "show", "pref", &RULE_MARK.to_string()])
        .map(|text| !text.trim().is_empty())
        .unwrap_or(false)
}

pub fn ipv6_enabled() -> bool {
    std::path::Path::new("/proc/net/if_inet6").exists()
        && std::fs::read_to_string("/proc/sys/net/ipv6/conf/all/disable_ipv6")
            .map(|value| value.trim() == "0")
            .unwrap_or(false)
}

fn is_bridge(name: &str) -> bool {
    name.starts_with("docker") || name.starts_with("br-")
}

/// Marks a socket so that its traffic uses the normal network. Without the
/// right to do so (in unit tests) the socket simply stays as it is.
pub fn skip_tunnel(socket: &impl std::os::fd::AsRawFd) {
    unsafe {
        libc::setsockopt(
            socket.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_MARK,
            (&raw const MARK_BIT).cast(),
            size_of::<libc::c_int>() as libc::socklen_t,
        );
    }
}

/// Interfaces that lead to the local network: every physical NIC plus whatever
/// carries a default route.
pub fn uplinks() -> BTreeSet<String> {
    let mut found = BTreeSet::new();
    if let Ok(entries) = std::fs::read_dir("/sys/class/net") {
        for entry in entries.flatten() {
            if entry.path().join("device").exists() {
                found.insert(entry.file_name().to_string_lossy().into_owned());
            }
        }
    }
    found.extend(default_route_interfaces());
    found.retain(|name| name != "lo" && name != TUN_NAME && !is_bridge(name));
    found
}

fn default_route_interfaces() -> Vec<String> {
    let Ok(text) = std::fs::read_to_string("/proc/net/route") else {
        return Vec::new();
    };
    let mut routes: Vec<(u32, String)> = text
        .lines()
        .skip(1)
        .filter_map(|line| {
            let fields: Vec<&str> = line.split_whitespace().collect();
            (fields.len() > 7 && fields[1] == "00000000" && fields[7] == "00000000")
                .then(|| (fields[6].parse().unwrap_or(0), fields[0].to_string()))
        })
        .filter(|(_, name)| name != TUN_NAME)
        .collect();
    routes.sort();
    routes.into_iter().map(|(_, name)| name).collect()
}

pub fn active_transport() -> (String, Option<String>) {
    match default_route_interfaces().into_iter().next() {
        Some(name) => {
            let wireless = std::path::Path::new("/sys/class/net")
                .join(&name)
                .join("wireless")
                .exists();
            (
                if wireless { "wifi" } else { "ethernet" }.into(),
                Some(name),
            )
        }
        None => ("unknown".into(), None),
    }
}

fn bridges() -> (BTreeSet<String>, BTreeSet<String>) {
    let mut names = BTreeSet::new();
    let mut subnets = BTreeSet::new();
    let parsed: Value = run("ip", &["-j", "-4", "addr", "show"])
        .ok()
        .and_then(|text| serde_json::from_str(&text).ok())
        .unwrap_or_default();
    for link in parsed.as_array().into_iter().flatten() {
        let name = link["ifname"].as_str().unwrap_or_default();
        if !is_bridge(name) {
            continue;
        }
        names.insert(name.to_string());
        for address in link["addr_info"].as_array().into_iter().flatten() {
            if let (Some(local), Some(prefix)) =
                (address["local"].as_str(), address["prefixlen"].as_u64())
            {
                if let Some(subnet) = network_of(local, prefix as u32) {
                    subnets.insert(subnet);
                }
            }
        }
    }
    (names, subnets)
}

fn network_of(address: &str, prefix: u32) -> Option<String> {
    let address: std::net::Ipv4Addr = address.parse().ok()?;
    if prefix == 0 || prefix > 32 {
        return None;
    }
    let mask = u32::MAX << (32 - prefix);
    Some(format!(
        "{}/{prefix}",
        std::net::Ipv4Addr::from(u32::from(address) & mask)
    ))
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct AppNetwork {
    pub addresses: BTreeSet<String>,
    pub host_network: bool,
}

fn docker_get(path: &str) -> Result<Value> {
    let socket = std::env::var("VESPER_DOCKER_SOCKET")
        .unwrap_or_else(|_| "/var/run/docker.sock".to_string());
    let mut stream = std::os::unix::net::UnixStream::connect(&socket)
        .with_context(|| format!("connecting to {socket}"))?;
    stream.set_read_timeout(Some(Duration::from_secs(5)))?;
    stream.set_write_timeout(Some(Duration::from_secs(5)))?;
    // HTTP/1.0 keeps the answer unchunked and closes the connection.
    stream.write_all(format!("GET {path} HTTP/1.0\r\nHost: docker\r\n\r\n").as_bytes())?;
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw)?;
    let split = raw
        .windows(4)
        .position(|window| window == b"\r\n\r\n")
        .ok_or_else(|| anyhow!("malformed Docker response"))?;
    let head = String::from_utf8_lossy(&raw[..split]);
    if head.split_whitespace().nth(1) != Some("200") {
        bail!("Docker answered {}", head.lines().next().unwrap_or_default());
    }
    Ok(serde_json::from_slice(&raw[split + 4..])?)
}

/// Umbrel apps, keyed by app id (the Compose project name).
pub fn parse_apps(containers: &Value) -> BTreeMap<String, AppNetwork> {
    let mut apps: BTreeMap<String, AppNetwork> = BTreeMap::new();
    for container in containers.as_array().into_iter().flatten() {
        let id = container["Labels"]["com.docker.compose.project"]
            .as_str()
            .map(str::to_string)
            .or_else(|| {
                container["Names"][0]
                    .as_str()
                    .map(|name| name.trim_start_matches('/').to_string())
            })
            .unwrap_or_default();
        if id.is_empty() {
            continue;
        }
        let app = apps.entry(id).or_default();
        if container["HostConfig"]["NetworkMode"] == "host" {
            app.host_network = true;
        }
        for network in container["NetworkSettings"]["Networks"]
            .as_object()
            .into_iter()
            .flatten()
            .map(|(_, network)| network)
        {
            if let Some(address) = network["IPAddress"].as_str() {
                if address.parse::<std::net::Ipv4Addr>().is_ok() {
                    app.addresses.insert(address.to_string());
                }
            }
        }
    }
    apps
}

pub fn apps() -> Result<BTreeMap<String, AppNetwork>> {
    Ok(parse_apps(&docker_get("/containers/json")?))
}

fn own_app_id() -> String {
    std::env::var("VESPER_APP_ID").unwrap_or_else(|_| "crossbow-vesper".into())
}

/// "nextcloud" -> "Nextcloud", "crossbow-horizon-server" -> "Crossbow Horizon Server"
fn app_title(id: &str) -> String {
    id.split(['-', '_'])
        .filter(|word| !word.is_empty())
        .map(|word| {
            let mut letters = word.chars();
            letters
                .next()
                .map(|first| first.to_uppercase().collect::<String>() + letters.as_str())
                .unwrap_or_default()
        })
        .collect::<Vec<_>>()
        .join(" ")
}

/// Apps that can be told apart by address. Apps on the host network share the
/// Umbrel's own address, so per-app rules cannot apply to them.
pub fn installed_apps() -> Result<Vec<WindowsAppEntry>> {
    let own = own_app_id();
    Ok(apps()?
        .into_iter()
        .filter(|(id, app)| *id != own && !app.addresses.is_empty())
        .map(|(id, _)| WindowsAppEntry {
            name: if id == "umbrel" {
                "umbrelOS services".into()
            } else {
                app_title(&id)
            },
            source: if id == "umbrel" { "system" } else { "umbrel" }.into(),
            path: id,
        })
        .collect())
}

fn collect(state: &State) -> Result<Snapshot> {
    let store = crate::runtime::store()?;
    let preferences = store.preferences()?;
    let firewall = store.firewall_rules()?;
    let bypass_ids: Vec<String> = if preferences.split_tunneling {
        preferences.excluded_packages.clone()
    } else {
        Vec::new()
    };
    let (bridge_names, bridge_subnets) = bridges();
    let mut snapshot = Snapshot {
        tunnel: state.tunnel,
        kill_switch: state.kill_switch,
        dns: state.dns,
        lan_dns_direct: preferences.regional_bypass == "lan",
        ipv6: ipv6_enabled(),
        uplinks: uplinks(),
        bridges: bridge_names,
        bridge_subnets,
        ..Snapshot::default()
    };
    if !bypass_ids.is_empty() || !firewall.is_empty() {
        // Failing here (instead of dropping the rules) keeps the previous
        // table in place while Docker restarts.
        let apps = apps().context("reading the Umbrel app list from Docker")?;
        let addresses = |id: &str| apps.get(id).map(|app| app.addresses.clone());
        for id in &bypass_ids {
            snapshot.bypass.extend(addresses(id).unwrap_or_default());
        }
        for rule in &firewall {
            let own = addresses(&rule.id).unwrap_or_default();
            if !rule.allow_wifi {
                snapshot.no_internet.extend(own.iter().cloned());
            }
            if !rule.allow_mobile {
                snapshot.no_lan.extend(own);
            }
        }
    }
    Ok(snapshot)
}

fn sync_locked(state: &mut State) -> Result<()> {
    let snapshot = collect(state)?;
    let script = render(&snapshot);
    if script != state.applied {
        nft(&script)?;
        state.applied = script;
    }
    let wanted = rules(&snapshot);
    let signature = format!("{wanted:?}");
    if signature != state.routes || (!wanted.is_empty() && !rules_present()) {
        apply_rules(&wanted)?;
        state.routes = signature;
    }
    Ok(())
}

pub fn sync() -> Result<()> {
    sync_locked(&mut state())
}

fn change(update: impl FnOnce(&mut State)) -> Result<()> {
    let mut state = state();
    update(&mut state);
    sync_locked(&mut state)
}

pub fn set_tunnel(active: bool) -> Result<()> {
    change(|state| state.tunnel = active)
}

pub fn set_kill_switch(active: bool) -> Result<()> {
    change(|state| state.kill_switch = active)
}

pub fn kill_switch_active() -> bool {
    state().kill_switch
}

pub fn set_dns_redirect(active: bool) -> Result<()> {
    if active {
        add_dns_addresses()?;
    }
    let result = change(|state| state.dns = active);
    if !active {
        remove_dns_addresses();
    }
    result
}

pub fn add_dns_addresses() -> Result<()> {
    run("ip", &["-4", "addr", "replace", &format!("{DNS_V4}/32"), "dev", "lo"])?;
    if ipv6_enabled() {
        run(
            "ip",
            &["-6", "addr", "replace", &format!("{DNS_V6}/128"), "dev", "lo", "nodad"],
        )?;
    }
    Ok(())
}

fn remove_dns_addresses() {
    let _ = run("ip", &["-4", "addr", "del", &format!("{DNS_V4}/32"), "dev", "lo"]);
    let _ = run("ip", &["-6", "addr", "del", &format!("{DNS_V6}/128"), "dev", "lo"]);
}

/// Clears whatever a previous run left behind. An armed kill switch table is
/// only kept when the caller is about to resume that session.
pub fn recover(keep_kill_switch: bool) {
    purge_engine_rules();
    delete_rules(RULE_MARK);
    delete_rules(RULE_DIRECT);
    let _ = run("ip", &["link", "del", TUN_NAME]);
    remove_dns_addresses();
    if !keep_kill_switch {
        let _ = nft(&render(&Snapshot::default()));
    }
}

/// Restores the Umbrel's normal networking completely.
pub fn shutdown() {
    let mut state = state();
    state.tunnel = false;
    state.kill_switch = false;
    state.dns = false;
    state.applied.clear();
    state.routes.clear();
    drop(state);
    recover(false);
}

pub fn table_present() -> bool {
    run("nft", &["list", "table", "inet", TABLE]).is_ok()
}

/// Strict reverse path filtering drops connections from the network while the
/// tunnel holds the default route. umbrelOS uses loose mode.
pub fn warn_about_reverse_path_filter() {
    let strict = |name: &str| {
        std::fs::read_to_string(format!("/proc/sys/net/ipv4/conf/{name}/rp_filter"))
            .is_ok_and(|value| value.trim() == "1")
    };
    for name in uplinks() {
        if strict("all") || strict(&name) {
            eprintln!(
                "[vesper] {name} uses strict reverse path filtering; dashboards may be unreachable \
                 while connected. Set net.ipv4.conf.all.rp_filter=2 on the host."
            );
        }
    }
}

pub fn supported() -> Result<()> {
    if !std::path::Path::new("/dev/net/tun").exists() {
        bail!("/dev/net/tun is not available to the Vesper container");
    }
    run("nft", &["list", "tables"]).map(|_| ())
}

/// Wi-Fi power saving adds latency spikes; Gaming Mode switches it off.
static WIFI_POWER_SAVE_OFF: Mutex<Option<String>> = Mutex::new(None);

pub fn wlan_status() -> crate::models::WindowsWlanStatus {
    let engaged = WIFI_POWER_SAVE_OFF
        .lock()
        .ok()
        .and_then(|value| value.clone());
    let (transport, adapter) = active_transport();
    let wifi = transport == "wifi";
    crate::models::WindowsWlanStatus {
        supported: wifi,
        active: engaged.is_some(),
        adapter: adapter.filter(|_| wifi),
        media_streaming: engaged.as_ref().map(|_| true),
        background_scan: engaged.as_ref().map(|_| false),
        ethernet_only: transport == "ethernet",
        message: if engaged.is_some() {
            "Wi-Fi power saving is off".into()
        } else if wifi {
            "Wi-Fi power saving is managed by umbrelOS".into()
        } else {
            "Wired connection, no Wi-Fi tuning needed".into()
        },
    }
}

pub fn wlan_engage() -> Result<crate::models::WindowsWlanStatus> {
    if let ("wifi", Some(name)) = {
        let (transport, name) = active_transport();
        (if transport == "wifi" { "wifi" } else { "" }, name)
    } {
        run("iw", &["dev", &name, "set", "power_save", "off"])?;
        if let Ok(mut engaged) = WIFI_POWER_SAVE_OFF.lock() {
            *engaged = Some(name);
        }
    }
    Ok(wlan_status())
}

pub fn wlan_disengage() -> crate::models::WindowsWlanStatus {
    let engaged = WIFI_POWER_SAVE_OFF
        .lock()
        .ok()
        .and_then(|mut value| value.take());
    if let Some(name) = engaged {
        let _ = run("iw", &["dev", &name, "set", "power_save", "on"]);
    }
    wlan_status()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn set(values: &[&str]) -> BTreeSet<String> {
        values.iter().map(|value| value.to_string()).collect()
    }

    fn base() -> Snapshot {
        Snapshot {
            uplinks: set(&["eth0"]),
            bridges: set(&["br-1"]),
            bridge_subnets: set(&["10.21.0.0/16"]),
            ..Snapshot::default()
        }
    }

    #[test]
    fn idle_only_removes_the_table() {
        let script = render(&base());
        assert!(script.ends_with("delete table inet vesper\n"));
        assert!(rules(&base()).is_empty());
    }

    #[test]
    fn kill_switch_allows_the_engine_and_lan_but_not_lan_dns() {
        let mut snapshot = base();
        snapshot.kill_switch = true;
        let script = render(&snapshot);
        let dns = script.find("th dport 53 counter reject").unwrap();
        let lan = script.find("ip daddr { 10.0.0.0/8").unwrap();
        assert!(dns < lan);
        assert!(script.contains("meta skgid 7373 accept"));
        snapshot.lan_dns_direct = true;
        assert!(!render(&snapshot).contains("th dport 53 counter reject"));
    }

    #[test]
    fn docker_networks_and_marked_flows_skip_the_tunnel() {
        let mut snapshot = base();
        snapshot.tunnel = true;
        let rules = rules(&snapshot);
        assert!(rules.contains(&("-4", RULE_DIRECT, "to 10.21.0.0/16".into())));
        assert!(rules.iter().any(|rule| rule.1 == RULE_MARK));
    }

    #[test]
    fn containers_are_grouped_by_app() {
        let apps = parse_apps(&json!([
            {"Names": ["/a_web_1"], "Labels": {"com.docker.compose.project": "a"},
             "HostConfig": {"NetworkMode": "umbrel_main_network"},
             "NetworkSettings": {"Networks": {"n": {"IPAddress": "10.21.0.5"}}}},
            {"Names": ["/a_db_1"], "Labels": {"com.docker.compose.project": "a"},
             "HostConfig": {"NetworkMode": "umbrel_main_network"},
             "NetworkSettings": {"Networks": {"n": {"IPAddress": "10.21.0.6"}}}},
            {"Names": ["/h_1"], "Labels": {"com.docker.compose.project": "h"},
             "HostConfig": {"NetworkMode": "host"},
             "NetworkSettings": {"Networks": {"host": {"IPAddress": ""}}}}
        ]));
        assert_eq!(apps["a"].addresses, set(&["10.21.0.5", "10.21.0.6"]));
        assert!(apps["h"].host_network && apps["h"].addresses.is_empty());
    }

    #[test]
    fn subnets_are_masked() {
        assert_eq!(network_of("10.21.0.1", 16).as_deref(), Some("10.21.0.0/16"));
        assert_eq!(app_title("crossbow-horizon-server"), "Crossbow Horizon Server");
    }
}
