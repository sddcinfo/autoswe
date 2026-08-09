# autoswe orchestrator image (k3s Deployment, AUTOSWE_POD mode).
#
# Unlike journey-server (a tiny python-slim HTTP server), the orchestrator drives
# Claude Code + Codex + the Workflow subagents, so it carries the full agent
# toolchain. It dials the local Qwen proxy (keyless) for the canonical --legacy
# loop; the only runtime secret is Codex auth (the external judge) + git-push
# creds, mounted read-only at runtime, NEVER baked into the image (see the chart
# Secret + Phase 0 security model).
#
# BUILD CONTEXT = the sddcinfo monorepo root, so both clones are reachable.
# Built daemonless with rootless buildah (no dockerd on this k3s/containerd box);
# `autoswe images build` wraps this:
#   buildah bud --isolation chroot \
#     -f repos/autoswe/containers/orchestrator/Dockerfile \
#     -t ghcr.io/sddcinfo/autoswe-orchestrator:<tag> .
# (auto-sre provides the `autosre` CLI that routes model calls to the proxy.)

FROM python:3.14-trixie

LABEL org.opencontainers.image.title="autoswe-orchestrator"
LABEL org.opencontainers.image.source="https://github.com/sddcinfo/autoswe"
LABEL org.opencontainers.image.description="Autonomous SWE loop orchestrator (k3s pod, headless)"

# System tools the Workflow + sandbox need. bubblewrap = the unprivileged test
# sandbox (validated to run with userns on the GB10 kernel); tmux is kept even
# though pod mode does not attach (some subagents shell to it); git for worktrees.
RUN apt-get update && apt-get install -y --no-install-recommends \
        git tmux bubblewrap curl ca-certificates jq build-essential \
    && rm -rf /var/lib/apt/lists/*

# Operator UID 1000 (matches the appliance operator + the journey-server image).
# python:3.14-trixie already ships a Debian system group named `operator` (GID 37),
# which collides with useradd's default same-named-group creation. So make a dedicated
# GID-1000 group first and bind the user to it explicitly. The chart's runAsUser/fsGroup
# are 1000:1000; the group NAME is irrelevant, only the GID matters.
RUN groupadd -g 1000 appuser \
    && useradd -u 1000 -g 1000 -m -d /home/operator -s /bin/bash operator
USER 1000:1000
ENV HOME=/home/operator
ENV PATH=/home/operator/.local/bin:/home/operator/.local/share/mise/shims:$PATH

# mise, version-pinned to the host instead of an unpinned latest-version installer
# (same class of fix as the claude pin below). To bump: run `mise --version` on the
# host and update the ARG. The rest mirrors the monorepo mise.toml (age/node/codex/uv);
# go is fetched per-target by the bwrap sandbox from ~/sddc/.mise.toml at runtime.
ARG MISE_VERSION=2026.4.19
RUN curl -fsSL https://mise.run | MISE_VERSION=v${MISE_VERSION} sh \
    && mise use -g age@1.3.1 node@24.14.1 codex@latest uv@0.11.18 \
    && mise install

# Claude Code, version+digest pinned (no curl|bash of remote installer code).
# Fetches the linux-arm64 build directly since this image runs on GB10 (Grace
# aarch64). To bump: read the new version's platforms.linux-arm64.checksum
# from https://downloads.claude.ai/claude-code-releases/<ver>/manifest.json
# and update both ARGs below.
ARG CLAUDE_CODE_VERSION=2.1.200
ARG CLAUDE_CODE_SHA256=434ab85cd215ef7d5cd7afc1d02c0a95c0521357d8819f70ca77b6b4b1c5273d
RUN mkdir -p /home/operator/.local/bin \
    && curl -fsSL -o /tmp/claude \
        "https://downloads.claude.ai/claude-code-releases/${CLAUDE_CODE_VERSION}/linux-arm64/claude" \
    && echo "${CLAUDE_CODE_SHA256}  /tmp/claude" | sha256sum -c - \
    && install -m 0755 /tmp/claude /home/operator/.local/bin/claude \
    && rm /tmp/claude \
    && claude --version | grep -F "${CLAUDE_CODE_VERSION}"

# The two Python packages: autosre (proxy-routing CLI) editable from its clone,
# then autoswe itself. Copied from the monorepo build context.
COPY --chown=1000:1000 repos/auto-sre /opt/auto-sre
COPY --chown=1000:1000 repos/autoswe  /opt/autoswe
RUN pip install --no-cache-dir --user -e /opt/auto-sre \
    && pip install --no-cache-dir --user -e /opt/autoswe

ENV AUTOSWE_POD=1
ENV AUTOSWE_REPO_ROOT=/opt/autoswe
WORKDIR /opt/autoswe
ENTRYPOINT ["/opt/autoswe/containers/orchestrator/entrypoint.sh"]
