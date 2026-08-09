# Minimal container for the autoswe journey-server HTTP service.
#
# The repo is mounted as a read-only volume into the pod at /repo, so this
# image only needs Python + the markdown package + the launcher script
# itself. Heavy synth toolchain (codex / pnpm / node) stays on the host
# where it has the operator's credentials; the in-pod /synthesize endpoint
# delegates to the host via a trigger-file watched by
# autoswe-synth-bridge.path.
FROM python:3.14-slim

LABEL org.opencontainers.image.title="autoswe-journey-server"
LABEL org.opencontainers.image.source="https://github.com/sddcinfo/autoswe"
LABEL org.opencontainers.image.description="HTTP server for the autoswe journey site (k3s deployment image)"

RUN pip install --no-cache-dir markdown==3.7

WORKDIR /app
COPY scripts/journey_server.py /app/journey_server.py

# Non-root by default; the host /repo and /data/autoswe hostPath mounts must
# be readable by UID 1000 (matches the appliance operator UID on the GB10 appliance).
RUN useradd -u 1000 -m -d /home/journey -s /bin/sh journey
USER 1000:1000

EXPOSE 8765
ENTRYPOINT ["python", "/app/journey_server.py"]
CMD ["--bind", "0.0.0.0", "--port", "8765", "--repo", "/repo", "--trigger-dir", "/data/autoswe"]
