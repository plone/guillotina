FROM python:3.11-slim-bookworm

LABEL name="Guillotina" \
    description="The Python AsyncIO REST API Framework" \
    maintainer="Plone Community"

ENV LANG C.UTF-8
ENV LANGUAGE C.UTF-8
ENV LC_ALL C.UTF-8

# Build the native extension with the interpreter supplied by the base image.
# hadolint ignore=DL3008
RUN apt-get update && \
    apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*

COPY . /app
# hadolint ignore=DL3013
RUN python -m pip install --no-cache-dir /app uvloop
