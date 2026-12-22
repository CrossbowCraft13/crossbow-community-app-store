FROM node:22-slim

# git is needed for Claude Code's repo-aware features; ca-certs for TLS.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY package.json ./
RUN npm install --omit=dev && npm cache clean --force

COPY server.js ./

# Home for the `node` user — the SDK reads/writes ~/.claude here,
# which docker-compose mounts from your host.
ENV HOME=/home/node \
    NODE_ENV=production \
    PORT=8080 \
    WORKSPACE_ROOT=/workspace

USER node
WORKDIR /workspace
RUN mkdir -p /workspace /home/node/.claude

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD node -e "fetch('http://127.0.0.1:8080/health').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"

CMD ["node", "/app/server.js"]
