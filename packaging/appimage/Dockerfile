ARG DMM_DEV_IMAGE=dunamodmanager-dev:latest
FROM ${DMM_DEV_IMAGE} AS gtk-build

USER root
RUN sed -i 's/^Types: deb$/Types: deb deb-src/' /etc/apt/sources.list.d/ubuntu.sources \
    && apt-get update \
    && apt-get build-dep -y --no-install-recommends --arch-only \
        --build-profiles=nocheck,nodoc gtk4 \
    && rm -rf /var/lib/apt/lists/*
COPY patches/gtk-window-null-surface.patch /build/gtk-window-null-surface.patch
WORKDIR /build
# Keep Ubuntu's existing fixes and build the same ABI as its installed typelibs.
RUN apt-get update \
    && version=$(dpkg-query -W libgtk-4-1 | cut -f2) \
    && apt-get source "gtk4=$version" \
    && cd gtk4-* \
    && patch --batch --fuzz=0 -p1 < /build/gtk-window-null-surface.patch \
    && meson setup _build --prefix=/usr --libdir=lib/x86_64-linux-gnu \
        --buildtype=release -Dauto_features=enabled -Dcloudproviders=disabled \
        -Dbroadway-backend=true -Dcolord=enabled -Dsysprof=enabled \
        -Ddocumentation=false -Dman-pages=false -Dintrospection=disabled \
        -Dbuild-demos=false -Dbuild-examples=false -Dbuild-tests=false \
        -Dbuild-testsuite=false \
    && ninja -C _build -j4 gtk/libgtk-4.so.1.1400.5 \
    && mkdir -p /opt/dmm-gtk \
    && cp _build/gtk/libgtk-4.so.1.1400.5 /opt/dmm-gtk/libgtk-4.so.1 \
    && printf '%s\n' "$version" > /opt/dmm-gtk/ubuntu-version \
    && cp /build/gtk-window-null-surface.patch /opt/dmm-gtk/ \
    && rm -rf /var/lib/apt/lists/*

FROM ${DMM_DEV_IMAGE}

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends file patchelf \
    && rm -rf /var/lib/apt/lists/*
COPY --from=gtk-build /opt/dmm-gtk /opt/dmm-gtk
USER dev
