# Syntax=docker/dockerfile:1
FROM ubuntu:24.04

LABEL maintainer="Duna Mod Manager Contributors"
LABEL description="Isolated development and testing environment for Duna Mod Manager"

ENV DEBIAN_FRONTEND=noninteractive \
    TZ=UTC \
    PYTHONUNBUFFERED=1

# 1. Install base build tools, desktop libraries (GTK 4, Libadwaita, WebKitGTK), and nodejs for pyright
ARG APT_MIRROR=""
RUN if [ -n "${APT_MIRROR:-}" ]; then \
        for src in /etc/apt/sources.list /etc/apt/sources.list.d/ubuntu.sources; do \
            [ -f "$src" ] && sed -i "s|http://archive.ubuntu.com/ubuntu|${APT_MIRROR}|g" "$src"; \
        done; \
    fi

RUN apt-get update -o Acquire::Retries=5 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 && apt-get install -y --no-install-recommends -o Acquire::Retries=5 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 \
    python3 \
    python3-pip \
    libcairo2-dev \
    libgirepository-2.0-dev \
    pkg-config \
    build-essential \
    gir1.2-gtk-4.0 \
    gir1.2-adw-1 \
    gir1.2-webkit-6.0 \
    libgtk-4-bin \
    gsettings-desktop-schemas \
    adwaita-icon-theme \
    librsvg2-common \
    hicolor-icon-theme \
    gobject-introspection \
    p7zip-full \
    libarchive-tools \
    fontconfig \
    curl \
    git \
    procps \
    xvfb \
    dbus-daemon \
    util-linux \
    nodejs \
    ca-certificates \
    xz-utils \
    && rm -rf /var/lib/apt/lists/*

# Update icon caches in an independently grouped step without masking apt errors
RUN (gtk4-update-icon-cache -f -t /usr/share/icons/Adwaita 2>/dev/null || gtk-update-icon-cache -f -t /usr/share/icons/Adwaita 2>/dev/null || true) \
    && (gtk4-update-icon-cache -f -t /usr/share/icons/hicolor 2>/dev/null || gtk-update-icon-cache -f -t /usr/share/icons/hicolor 2>/dev/null || true)

# Install Astral uv with pinned version and verified SHA256 checksum
ARG TARGETARCH
ENV UV_VERSION="0.13.15"
RUN case "${TARGETARCH:-$(dpkg --print-architecture)}" in \
        amd64) uv_arch=x86_64; uv_sha256=0bfe1e1319fcf977189b2cae1e39de6525f9412714a580b5c6d209d03e7dceab ;; \
        arm64) uv_arch=aarch64; uv_sha256=9c7ffc5ef480251577f6388ef1c09b5d717a61df5b23bdbd03ebf63ee9102767 ;; \
        *) echo "Unsupported uv target architecture: ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && curl -fsSL -o /tmp/uv.tar.gz \
       "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-${uv_arch}-unknown-linux-gnu.tar.gz" \
    && echo "${uv_sha256}  /tmp/uv.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/uv.tar.gz -C /usr/local/bin --strip-components=1 \
    && rm /tmp/uv.tar.gz \
    && uv --version

# 4. Create non-root developer user (dev) and directories
ARG DEV_UID=1000
ARG DEV_GID=1000
RUN if id "ubuntu" >/dev/null 2>&1; then userdel -r ubuntu 2>/dev/null || true; fi \
    && if getent group "${DEV_GID}" >/dev/null 2>&1; then groupdel "$(getent group "${DEV_GID}" | cut -d: -f1)" 2>/dev/null || true; fi \
    && groupadd -g "${DEV_GID}" dev \
    && useradd -u "${DEV_UID}" -g dev -m -s /bin/bash dev

# 5. Create Steam mounts, workspace, and image-owned virtualenv directory
RUN mkdir -p /home/dev/.local/share/Steam \
             /home/dev/.config/dunamodmanager \
             /home/dev/.local/share/dunamodmanager \
             /home/dev/.cache/dunamodmanager \
             /mnt/secondary_drive/SteamLibrary \
             /workspace/dunamodmanager \
             /opt/venv \
             /etc/dmm-docker \
    && chown -R dev:dev /home/dev /mnt/secondary_drive /workspace /opt/venv /etc/dmm-docker \
    && chmod -R a+rwX /home/dev /mnt/secondary_drive /workspace /opt/venv /etc/dmm-docker

# 6. Keep Python separate from Ubuntu's system interpreter. The AppImage copies
# this relocatable runtime; GI/Cairo are built for it against Ubuntu 24.04.
ENV UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_PYTHON_BIN_DIR=/opt/python/bin
ARG PYTHON_VERSION=3.14.11
RUN uv python install "${PYTHON_VERSION}" \
    && uv venv --seed --python "${PYTHON_VERSION}" /opt/venv \
    && uv venv --python "${PYTHON_VERSION}" /opt/runtime-venv \
    && chown -R dev:dev /opt/venv /opt/runtime-venv

COPY pyproject.toml uv.lock README.md LICENSE THIRD_PARTY_LICENSES.md /tmp/build/

RUN uv export --all-extras --no-emit-project --frozen --project /tmp/build -o /tmp/build/requirements.txt \
    && uv export --no-dev --no-emit-project --frozen --project /tmp/build -o /tmp/build/runtime-requirements.txt \
    && uv pip install --python /opt/venv/bin/python --no-deps -r /tmp/build/requirements.txt \
    && uv pip install --python /opt/runtime-venv/bin/python --no-deps -r /tmp/build/runtime-requirements.txt \
    && mkdir -p /etc/dmm-docker/wheels \
    && /opt/venv/bin/pip wheel --no-cache-dir --wheel-dir /etc/dmm-docker/wheels hatchling==1.29.0 editables==0.6 \
    && uv pip install --python /opt/venv/bin/python --no-index --find-links /etc/dmm-docker/wheels hatchling editables \
    && /opt/venv/bin/python -c "import sys, gi, cairo; assert sys.version_info[:2] == (3, 14); gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1'); gi.require_version('WebKit', '6.0'); gi.require_foreign('cairo'); from gi.repository import Gtk, Adw, WebKit" \
    && /opt/runtime-venv/bin/python -c "import sys, gi, cairo; assert sys.version_info[:2] == (3, 14); gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1'); gi.require_version('WebKit', '6.0'); gi.require_foreign('cairo'); from gi.repository import Gtk, Adw, WebKit" \
    && sha256sum /tmp/build/uv.lock > /etc/dmm-docker/uv.lock.sha256 \
    && sha256sum /tmp/build/pyproject.toml > /etc/dmm-docker/pyproject.toml.sha256 \
    && rm -rf /tmp/build/requirements.txt /tmp/build/runtime-requirements.txt /root/.cache/uv \
    && chown -R dev:dev /opt/venv /opt/runtime-venv /etc/dmm-docker \
    && chmod -R a+rwX /opt/venv /etc/dmm-docker \
    && chmod -R a+rX /opt/runtime-venv

COPY src /tmp/build/src
COPY docs/wiki /tmp/build/docs/wiki

RUN su -s /bin/sh dev -c 'umask 000 && UV_CACHE_DIR=/tmp/uv-cache uv pip install --python /opt/venv/bin/python --no-deps --no-build-isolation /tmp/build && rm -rf /tmp/uv-cache' \
    && rm -rf /tmp/build \
    && chmod -R a+rwX /opt/venv/lib/python3.14/site-packages/dunamodmanager* /opt/venv/bin/dmm /opt/venv/bin/dunamodmanager /opt/venv/share/doc/dunamodmanager

# Image gate support contains harnesses only: no application src or editable metadata.
COPY docker/scenarios /opt/dmm-support/docker/scenarios
COPY docker/tests /opt/dmm-support/docker/tests
COPY scripts/test_display.py /opt/dmm-support/scripts/test_display.py
ENV PYTHONPATH=/opt/dmm-support

# 7. Install container entrypoint outside source bind mount
COPY docker/entrypoint.sh /usr/local/bin/dmm-entrypoint.sh
RUN chmod +x /usr/local/bin/dmm-entrypoint.sh

USER dev
WORKDIR /workspace/dunamodmanager

RUN git config --global --add safe.directory /workspace/dunamodmanager

# Container environment defaults: image-owned venv first on PATH
ENV HOME=/home/dev \
    USER=dev \
    VIRTUAL_ENV="/opt/venv" \
    PATH="/opt/venv/bin:/home/dev/.local/bin:${PATH}" \
    DMM_DEV_CONTAINER=1 \
    DMM_DEV_PLAINTEXT_KEYRING=1

# Expose Broadway GTK4 web canvas port
EXPOSE 8085

ENTRYPOINT ["/usr/local/bin/dmm-entrypoint.sh"]
CMD ["gui"]
