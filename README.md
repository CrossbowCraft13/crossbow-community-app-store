# Crossbow Community App Store

A community app store for [umbrelOS](https://umbrel.com). Currently ships:

- **Horizon Minecraft Server** (`crossbow-horizon-server`) — a dedicated Minecraft: Java Edition
  26.3 server powered by [Horizon](https://playhorizon.dev/) (Minecraft rewritten in Rust), with
  a built-in web dashboard: setup wizard, prepared game-file import, live metrics, console,
  player moderation, backups and settings.
- **Vesper VPN** (`crossbow-vesper`) — routes the traffic of umbrelOS and all its apps through
  [Vesper](https://github.com/HM-dev3/Vesper), with its normal interface as the web page.

## Add this store to umbrelOS

1. Open the **App Store** from the dock.
2. Click the **three dots** (top-right) → **Community App Stores**.
3. Paste this repository's URL:
   `https://github.com/CrossbowCraft13/crossbow-community-app-store`
4. Click **Add**, then open the Crossbow store and install the app you want.

## Horizon Minecraft Server

The app opens into a short setup wizard: accept the Minecraft EULA, name your world, and press
**Create server**. That's it — the dashboard then downloads Minecraft's public game files from
Mojang's own download servers (sha1-verified, the pinned 26.3 version JSON this Horizon release
was built against), runs Horizon's `horizon-prepare` to turn them into the server's game files,
and starts the server. Watch the progress live in the wizard; the whole thing is hands-off.

Prefer your own copy of the game? In the wizard you can instead upload a zip of the prepared
`26.3` folder (made on your computer with
`horizon-prepare --prepare --server-jar /path/to/server.jar`, see
[Horizon's hosting docs](https://playhorizon.dev/docs/hosting)), or copy it into the app's
`inbox` folder via SMB / the file manager and press **Scan**.

Players join at `<your-umbrel>:25565`.

The dashboard (port 3000, fronted by your Umbrel login) offers live TPS/MSPT/RAM/CPU graphs,
a console, the player list with kick/ban/op/whitelist actions, backups with one-click restore,
`server.toml` settings, and one-click access to Horizon's native web panel. Horizon's built-in
updater (`Update` button) downloads new signed releases into persistent storage, so updates
survive container restarts.

## Multiple servers, in parallel

The dashboard can host several servers: **+ New server** in the header creates one (its own
world, settings, whitelist and backups — the game files are downloaded once and shared).
Any number of them can run at the same time, each on its own port (the first on 25565, the
next ones follow; the overview lists every server with its live RAM and TPS and a Start/Stop
button each). Players join at your Umbrel's address with that server's port. Your
pre-existing server is kept as "main". The header's server picker just changes which server
the console, settings and player tabs look at — it never stops anything.

Memory usage per server defaults to **Auto**: Horizon's engine is one native program with no
Java heap to size, so it takes what it needs (~0.3 GB idle, ~1 GB with 20 players). The
Settings tab offers a Low mode that idles ~20% lighter for slightly slower ticks.

## playit.gg tunnel (no port forwarding)

If players can't reach your network, open the **Tunnel** tab and enable playit.gg: open the
claim link, sign in (or create an account), claim the agent, then add a **Minecraft Java**
tunnel pointing at `127.0.0.1:25565`. Players then join at your playit address (e.g.
`something.playit.gg`). Alternatively paste an existing agent secret (playit.gg → your agent).
The agent runs inside the app's container, its identity is kept in the app's data folder, and
the tunnel choice survives restarts. Disable or reset it from the same tab.

Tuning knobs (compose environment): `HORIZON_AUTO_PREPARE=0` disables the automatic
download-and-prepare, `HORIZON_MC_VERSION` pins a Minecraft version (default `26.3`).
The downloaded Minecraft install (~1.5 GB, in the app's data folder) is kept so later
preparations are incremental; the prepared game files land next to it.

## Vesper VPN

Open the app, finish the short introduction, then press the power button. While it says
**Protected**, everything your Umbrel and its apps send to the internet goes through the VPN.
App dashboards and your local network keep working.

- **Stay connected after a restart:** Settings → umbrelOS → *Connect when the Umbrel starts*.
- **No traffic outside the tunnel, ever:** Customize → *Kill switch*. If no server can be reached,
  the Umbrel stays offline until you disconnect or a server answers.
- **An app needs your home IP address:** Customize → *App bypass*.
- **Only some devices or apps should use the VPN:** Settings → *Proxy only*, then use
  `<your-umbrel>:17890` as HTTP or SOCKS5 proxy.

The free servers are run by strangers, who can see which sites you connect to. Prefer your own
server or Cloudflare WARP for anything sensitive. The app needs network administration rights and
read access to Docker, because it changes the routing of the whole machine.

How it is built: [vesper/README.md](vesper/README.md).

## Updating Vesper

GitHub Actions builds the image from `vesper/`. Bump `version` in `crossbow-vesper/umbrel-app.yml`,
push, then put the new version and digest
(`docker buildx imagetools inspect ghcr.io/crossbowcraft13/vesper:<version>`) into both `image:`
lines of `crossbow-vesper/docker-compose.yml`.

## Updating the app (Horizon)

The image is built automatically by GitHub Actions from `image/`. To ship a newer Horizon
release:

1. Set the tag in `image/HORIZON_VERSION` (`nightly`, or e.g. `nightly-2026-12-06-11cd443`) and
   bump `version` in `crossbow-horizon-server/umbrel-app.yml`; commit and push.
2. When the workflow finishes, refresh the digest pin in
   `crossbow-horizon-server/docker-compose.yml`:
   `docker buildx imagetools inspect ghcr.io/crossbowcraft13/horizon-server:<version>` and copy
   the index digest into the `image:` line. Commit and push — then update the app in umbrelOS.

## Repository layout

```
umbrel-app-store.yml            store id and name
crossbow-horizon-server/        the app package (manifest, compose, icon, screenshots)
crossbow-vesper/                the Vesper app package
vesper/                         Dockerfile, patch and new files for the Vesper image
image/                          Dockerfile + dashboard served by the image
.github/workflows/docker.yml    builds and publishes ghcr.io/crossbowcraft13/horizon-server
.github/workflows/vesper.yml    builds and publishes ghcr.io/crossbowcraft13/vesper
```

## Disclaimer

This store and its apps are not verified by Umbrel. Horizon is an unofficial, open-source
project and is not affiliated with Mojang or Microsoft.
