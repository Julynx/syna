FROM {{BASE_IMAGE}}

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install -y --no-install-recommends git dnscrypt-proxy \
    && rm -rf /var/lib/apt/lists/*
