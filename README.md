# Crossbow Community App Store

A community app store for [umbrelOS](https://umbrel.com). Currently ships:

- **Horizon Minecraft Server** (`crossbow-horizon-server`) — a dedicated Minecraft: Java Edition
  26.3 server powered by [Horizon](https://playhorizon.dev/) (Minecraft rewritten in Rust), with
  a built-in web dashboard: setup wizard, prepared game-file import, live metrics, console,
  player moderation, backups and settings.

## Add this store to umbrelOS

1. Open the **App Store** from the dock.
2. Click the **three dots** (top-right) → **Community App Stores**.
3. Paste this repository's URL:
   `https://github.com/CrossbowCraft13/crossbow-community-app-store`
4. Click **Add**, then open the Crossbow store and install **Horizon Minecraft Server**.

## After installing

The app opens into a setup wizard:

1. **Prepare game files on your own computer** (the image never ships or downloads Mojang files):
   - Play Minecraft 26.3 once from the official launcher, then run
     `horizon-prepare --prepare --server-jar /path/to/server.jar` (a Java 25 runtime is needed
     once; see [Horizon's hosting docs](https://playhorizon.dev/docs/hosting)).
   - Zip the prepared `26.3` folder and upload it in the dashboard, or copy it into the app's
     `inbox` folder via SMB / the file manager and press **Scan**.
2. **Create the server**: accept the Minecraft EULA, name the world, set the seed, port,
   whitelist and first operator.
3. Start the server; players join at `<your-umbrel>:25565`.

The dashboard (port 3000, fronted by your Umbrel login) offers live TPS/MSPT/RAM/CPU graphs,
a console, the player list with kick/ban/op/whitelist actions, backups with one-click restore,
`server.toml` settings, and one-click access to Horizon's native web panel. Horizon's built-in
updater (`Update` button) downloads new signed releases into persistent storage, so updates
survive container restarts.

## Updating the app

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
image/                          Dockerfile + dashboard served by the image
.github/workflows/docker.yml    builds and publishes ghcr.io/crossbowcraft13/horizon-server
```

## Disclaimer

This store and its apps are not verified by Umbrel. Horizon is an unofficial, open-source
project and is not affiliated with Mojang or Microsoft.
