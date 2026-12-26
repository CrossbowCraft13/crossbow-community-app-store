# Horizon (Minecraft Rust Edition) dedicated server with a web dashboard.
# https://playhorizon.dev/ — upstream image docs: packaging/server/Dockerfile in horizon-rust/horizon.
#
# The image holds none of Minecraft's files. The dashboard's setup page imports the game files
# the user prepares from their own Minecraft 26.3 copy (horizon-prepare), by zip upload or a
# dropped folder. Nothing of Mojang's is ever downloaded or shipped.
FROM debian:bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 curl ca-certificates openssl unzip tini \
    && rm -rf /var/lib/apt/lists/*

# Java 25 (Temurin JRE): horizon-prepare runs Minecraft's data exporters on JVMs
RUN curl -fsSL "https://api.adoptium.net/v3/binary/latest/25/ga/linux/x64/jre/hotspot/normal/eclipse" \
        -o /tmp/jre.tar.gz \
    && mkdir -p /opt/java \
    && tar -xzf /tmp/jre.tar.gz -C /opt/java --strip-components=1 \
    && rm /tmp/jre.tar.gz

# playit.gg agent (optional tunnel so players can join without port forwarding), pinned
ARG PLAYIT_VERSION=2.1.0
RUN mkdir -p /opt/playit \
    && curl -fsSL -o /opt/playit/playit \
        "https://github.com/playit-cloud/playit-agent/releases/download/v${PLAYIT_VERSION}/playit-linux-amd64" \
    && curl -fsSL -o /opt/playit/playit-cli \
        "https://github.com/playit-cloud/playit-agent/releases/download/v${PLAYIT_VERSION}/playit-cli-linux-amd64" \
    && chmod +x /opt/playit/playit /opt/playit/playit-cli

# Bake a signed Horizon release at build time. HORIZON_VERSION=nightly follows the moving
# tag through Horizon's installer; a dated tag (e.g. nightly-2026-12-24) is fetched straight
# from that GitHub release and checked against its SHA256SUMS before install (the installer's
# catalog only lists the moving nightly, but its --archive path takes any tarball).
ARG HORIZON_VERSION=nightly
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}
COPY image/dashboard /opt/dashboard
ADD https://dl.playhorizon.dev/install/install.sh /tmp/install.sh
RUN chmod +x /tmp/install.sh \
    && if [ "$HORIZON_VERSION" = "nightly" ]; then \
         HOME=/seed sh /tmp/install.sh --version "$HORIZON_VERSION"; \
       else \
         curl -fsSL -o /tmp/horizon-server-linux-x86_64.tar.gz \
           "https://github.com/horizon-rust/horizon/releases/download/${HORIZON_VERSION}/horizon-server-linux-x86_64.tar.gz" \
         && curl -fsSL -o /tmp/SHA256SUMS \
           "https://github.com/horizon-rust/horizon/releases/download/${HORIZON_VERSION}/SHA256SUMS" \
         && (cd /tmp && grep "horizon-server-linux-x86_64.tar.gz" SHA256SUMS | sha256sum -c -) \
         && HOME=/seed sh /tmp/install.sh --archive /tmp/horizon-server-linux-x86_64.tar.gz --version "$HORIZON_VERSION"; \
       fi \
    && rm -f /tmp/install.sh /tmp/horizon-server-linux-x86_64.tar.gz /tmp/SHA256SUMS \
    && mkdir -p /horizon /data/server /data/inbox \
    && chown -R 1000:1000 /data /horizon

ENV HOME=/horizon \
    HORIZON_HOME=/horizon \
    HORIZON_SERVER_DIR=/data/server \
    HORIZON_INBOX_DIR=/data/inbox \
    HORIZON_MC_DIR=/horizon/minecraft \
    JAVA_HOME=/opt/java \
    PATH=/opt/java/bin:$PATH \
    DASH_PORT=3000 \
    PYTHONUNBUFFERED=1

USER 1000:1000
WORKDIR /data/server
EXPOSE 3000 25565
VOLUME /data

# SIGTERM stops horizon-server cleanly (it saves the world first). Give the runtime
# stop_grace_period: 3m (the Umbrel compose file does).
ENTRYPOINT ["/usr/bin/tini", "--", "python3", "-u", "/opt/dashboard/app.py"]
