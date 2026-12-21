# syntax=docker/dockerfile:1
ARG DMM_DEV_IMAGE=dunamodmanager-dev:latest
FROM ${DMM_DEV_IMAGE}

USER root
RUN apt-get update -o Acquire::Retries=5 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 \
    && apt-get install -y --no-install-recommends -o Acquire::Retries=5 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 \
        dconf-gsettings-backend file libglib2.0-bin patchelf \
    && rm -rf /var/lib/apt/lists/*
USER dev
