# Mavguard — broker and hub in one image; the command picks which.
#
# This is for server-side deployments (a hub, or a broker fronting SITL or the
# built-in simulator). For a real aircraft, install natively with deploy.sh
# instead: a companion computer needs raw serial access and shouldn't be
# running a container runtime.

FROM python:3.12-slim AS build

WORKDIR /src
RUN pip install --no-cache-dir build

# Copy only what the wheel needs, so editing docs doesn't bust the layer.
COPY pyproject.toml README.md* ./
COPY mavguard ./mavguard
RUN python -m build --wheel --outdir /dist


FROM python:3.12-slim

LABEL org.opencontainers.image.title="mavguard" \
      org.opencontainers.image.description="MAVLink authority broker and connection hub"

# curl is here for the healthchecks below; nothing else is needed at runtime.
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl \
 && rm -rf /var/lib/apt/lists/*

COPY --from=build /dist/*.whl /tmp/
# Resolve the wheel to a real filename before appending the extras: in a glob,
# `[all]` is a character class, so `/tmp/*.whl[all]` matches nothing.
RUN WHEEL="$(ls /tmp/mavguard-*.whl)" \
 && pip install --no-cache-dir "${WHEEL}[all]" \
 && rm -f /tmp/*.whl

# Run unprivileged. The hub writes its registry and logs to /var/lib, so that
# is the one path this user must own.
RUN useradd --system --create-home --home-dir /home/mavguard mavguard \
 && mkdir -p /var/lib/mavguard-hub \
 && chown -R mavguard:mavguard /var/lib/mavguard-hub
USER mavguard

EXPOSE 5760 5780 5790 5800

# Default to the hub; compose overrides this for the broker service.
CMD ["mavguard-hub", "--config", "/etc/mavguard/hub.toml"]
