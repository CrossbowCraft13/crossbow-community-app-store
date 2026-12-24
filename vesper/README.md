# Vesper for umbrelOS

Source of the `ghcr.io/crossbowcraft13/vesper` image used by the `crossbow-vesper` app.
[Vesper](https://github.com/HM-dev3/Vesper) (MIT) is a desktop and Android VPN app; this
directory turns it into a service with a web page.

```
Dockerfile              checks out the pinned upstream commit, applies the files below, builds it
patches/umbrelos.patch  changes to upstream files
overlay/                new files, copied over the upstream tree
tools/gen_bridge.py     generates the browser-to-core calls (both ends) from the Rust API
tools/smoke.sh          starts the published image and checks it (run by GitHub Actions)
```

## How it works

One image, two containers:

- **web** serves Vesper's own Flutter interface and forwards its calls to a Unix socket. It has
  no privileges.
- **engine** runs Vesper's Rust core and sing-box on the host network. It creates the `vesper0`
  tunnel, the routing rules, and one nftables table called `inet vesper` for the kill switch, app
  firewall, app bypass and DNS Shield. Stopping it removes all of them.

Replies to connections from outside (dashboards, SSH, port forwards) are marked and leave the
way they came in, so the Umbrel stays reachable while its own traffic uses the tunnel.

What differs from the Windows app: the engine reconnects by itself, with no browser open;
"launch at startup" resumes the last connection; the firewall's two switches mean internet and
local network; updates come from the app store. A selected private server is never replaced by a
public one when it fails.

## Moving to a newer Vesper

Change `VESPER_COMMIT` in the Dockerfile. If the patch no longer applies, apply it to a checkout
with `git apply --3way`, resolve the conflicts, and save `git diff` as the new patch.
