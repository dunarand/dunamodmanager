# syntax=docker/dockerfile:1
ARG DMM_DEV_IMAGE=dunamodmanager-dev:latest
ARG GTK_ARTIFACT_IMAGE=gtk-artifact
ARG APT_MIRROR=""
ARG GTK4_VERSION=""

FROM ubuntu:24.04 AS gtk-build
ARG APT_MIRROR
ENV DEBIAN_FRONTEND=noninteractive
RUN if [ -n "${APT_MIRROR:-}" ]; then \
        for src in /etc/apt/sources.list /etc/apt/sources.list.d/ubuntu.sources; do \
            [ -f "$src" ] && sed -i "s|http://archive.ubuntu.com/ubuntu|${APT_MIRROR}|g" "$src"; \
        done; \
    fi \
    && sed -i 's/^Types: deb$/Types: deb deb-src/' /etc/apt/sources.list.d/ubuntu.sources \
    && apt-get update -o Acquire::Retries=5 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 \
    && apt-get install -y --no-install-recommends -o Acquire::Retries=5 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 \
        dpkg-dev libgtk-4-1 patch \
    && apt-get build-dep -y --no-install-recommends --arch-only \
        --build-profiles=nocheck,nodoc gtk4 \
    && rm -rf /var/lib/apt/lists/*
COPY patches/gtk-window-null-surface.patch /build/gtk-window-null-surface.patch
WORKDIR /build
ARG GTK4_VERSION
# Keep Ubuntu's existing fixes and build the same ABI as its installed typelibs.
RUN apt-get update -o Acquire::Retries=5 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 \
    && version="${GTK4_VERSION:-$(dpkg-query -W -f='${Version}' libgtk-4-1)}" \
    && apt-get source "gtk4=$version" \
    && cd gtk4-* \
    && patch --batch --fuzz=0 -p1 < /build/gtk-window-null-surface.patch \
    && meson setup _build --prefix=/usr --libdir=lib/x86_64-linux-gnu \
        --buildtype=release -Dauto_features=enabled -Dcloudproviders=disabled \
        -Dbroadway-backend=true -Dcolord=enabled -Dsysprof=enabled \
        -Ddocumentation=false -Dman-pages=false -Dintrospection=disabled \
        -Dbuild-demos=false -Dbuild-examples=false -Dbuild-tests=false \
        -Dbuild-testsuite=false \
    && ninja -C _build -j"$(nproc)" gtk/libgtk-4.so.1.1400.5 \
    && mkdir -p /opt/dmm-gtk \
    && cp _build/gtk/libgtk-4.so.1.1400.5 /opt/dmm-gtk/libgtk-4.so.1 \
    && printf '%s\n' "$version" > /opt/dmm-gtk/ubuntu-version \
    && cp /build/gtk-window-null-surface.patch /opt/dmm-gtk/ \
    && rm -rf /var/lib/apt/lists/*

FROM scratch AS gtk-artifact
COPY --from=gtk-build /opt/dmm-gtk /opt/dmm-gtk

FROM ${GTK_ARTIFACT_IMAGE} AS gtk-source

FROM ${DMM_DEV_IMAGE}

USER root
RUN apt-get update -o Acquire::Retries=5 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 \
    && apt-get install -y --no-install-recommends -o Acquire::Retries=5 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 \
        file patchelf \
    && rm -rf /var/lib/apt/lists/*
COPY --from=gtk-source /opt/dmm-gtk /opt/dmm-gtk
RUN test "$(cat /opt/dmm-gtk/ubuntu-version)" = "$(dpkg-query -W -f='${Version}' libgtk-4-1)"
USER dev
