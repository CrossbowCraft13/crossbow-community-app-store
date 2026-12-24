# Vesper VPN for umbrelOS. See README.md in this directory.
#
# The app is built from the pinned upstream commit, plus patches/ (changes to
# upstream files) and overlay/ (new files).

FROM --platform=$BUILDPLATFORM debian:bookworm-slim AS source
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates git python3
ARG VESPER_COMMIT=197f9ce38733308ade16deee3762c301ad04e714
WORKDIR /src
RUN git init -q . \
    && git fetch -q --depth 1 https://github.com/HM-dev3/Vesper.git "$VESPER_COMMIT" \
    && git checkout -q FETCH_HEAD
COPY patches /patches
COPY overlay /overlay
COPY tools /tools
RUN git apply --whitespace=nowarn /patches/*.patch \
    && cp -a /overlay/. . \
    && python3 /tools/gen_bridge.py . \
    && rm -rf .git

FROM --platform=$BUILDPLATFORM debian:bookworm-slim AS ui
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl git unzip xz-utils
ARG FLUTTER_VERSION=3.50.1
ARG FLUTTER_SHA256=4ad17fc8462fbcef2ba19ff4a78c0a16b7147fde1add8578e267ea62cdb92678
RUN curl -fsSL -o /tmp/flutter.tar.xz "https://storage.googleapis.com/flutter_infra_release/releases/stable/linux/flutter_linux_${FLUTTER_VERSION}-stable.tar.xz" \
    && echo "${FLUTTER_SHA256}  /tmp/flutter.tar.xz" | sha256sum -c - \
    && tar -xJf /tmp/flutter.tar.xz -C /opt \
    && rm /tmp/flutter.tar.xz \
    && git config --global --add safe.directory /opt/flutter
ENV PATH=/opt/flutter/bin:$PATH
COPY --from=source /src/app /src/app
WORKDIR /src/app
# CanvasKit and the fonts are bundled: the UI must work without the internet.
RUN flutter build web --release --no-web-resources-cdn --no-wasm-dry-run \
    && find build/web -type f \( -name '*.js' -o -name '*.wasm' -o -name '*.json' -o -name '*.ttf' -o -name '*.otf' \) -exec gzip -9 -k {} +

FROM --platform=$BUILDPLATFORM rust:1.97.1-bookworm AS core
ARG TARGETARCH
RUN case "$TARGETARCH" in \
        amd64) echo x86_64-unknown-linux-gnu ;; \
        arm64) echo aarch64-unknown-linux-gnu ;; \
        *) echo "unsupported architecture $TARGETARCH" >&2; exit 1 ;; \
    esac > /target \
    && rustup target add "$(cat /target)" \
    && if [ "$TARGETARCH" != "$(dpkg --print-architecture)" ] && [ "$TARGETARCH" = arm64 ]; then \
        apt-get update && apt-get install -y --no-install-recommends gcc-aarch64-linux-gnu libc6-dev-arm64-cross; \
    fi
COPY --from=source /src /src
WORKDIR /src
ENV CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER=aarch64-linux-gnu-gcc \
    CC_aarch64_unknown_linux_gnu=aarch64-linux-gnu-gcc
RUN if [ "$TARGETARCH" = "$(dpkg --print-architecture)" ]; then \
        unset CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER CC_aarch64_unknown_linux_gnu; \
        cargo test --locked --target "$(cat /target)" -p vpn_core -p vesper_server --lib --bins; \
    fi \
    && cargo build --release --locked --target "$(cat /target)" -p vesper_server \
    && cp "target/$(cat /target)/release/vesper" /vesper

FROM --platform=$BUILDPLATFORM debian:bookworm-slim AS singbox
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl
ARG TARGETARCH
ARG SING_BOX_VERSION=1.14.10
ARG SING_BOX_SHA256_AMD64=735c69efe07748af75f29ab5cb6c75b233980cc8591cb8439b037e2d1d1d00ef
ARG SING_BOX_SHA256_ARM64=93eb704158172adbc85b44670a3dc547db43efd4613a99400e84fdc079de7578
# The core checks the binary's own hash again before every start.
RUN case "$TARGETARCH" in amd64) sum=$SING_BOX_SHA256_AMD64 ;; arm64) sum=$SING_BOX_SHA256_ARM64 ;; esac \
    && curl -fsSL -o /tmp/sing-box.tar.gz "https://github.com/SagerNet/sing-box/releases/download/v${SING_BOX_VERSION}/sing-box-${SING_BOX_VERSION}-linux-${TARGETARCH}.tar.gz" \
    && echo "${sum}  /tmp/sing-box.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/sing-box.tar.gz --strip-components=1 -C /opt

FROM debian:bookworm-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates iproute2 iw nftables \
    && rm -rf /var/lib/apt/lists/*
COPY --from=core /vesper /opt/vesper/vesper
COPY --from=singbox /opt/sing-box /opt/vesper/sing-box
COPY --from=source /src/app/assets/shield/adblock.srs /src/app/assets/rulesets/ /opt/vesper/
COPY --from=source /src/LICENSE /usr/share/doc/vesper/LICENSE
COPY --from=ui /src/app/build/web /usr/share/vesper/web
ENTRYPOINT ["/opt/vesper/vesper"]
CMD ["web"]
