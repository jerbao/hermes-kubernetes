# The macOS desktop packed on Linux (patch 0036): osxcross compiles the Objective-C helpers
# against the SDK, electron-builder packs darwin-arm64 and rcodesign signs ad hoc.
# The toolchain stage carries the Apple SDK, so its image stays private in Harbor
# (docs/development/macos-sdk.md); CI builds only the artifact stage from it.
ARG TOOLCHAIN=desktop-macos-toolchain:local

FROM debian:trixie AS toolchain
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      clang lld llvm make cmake git patch python3 xz-utils bzip2 libssl-dev liblzma-dev libxml2-dev \
      zlib1g-dev libbz2-dev ca-certificates file curl zip \
    && rm -rf /var/lib/apt/lists/* \
    && ln -s "$(command -v ld.lld)" /usr/local/bin/ld64.lld
ARG OSXCROSS_COMMIT=e713090b7f4d012a332217a4e8298aec03eacfe2
RUN git clone https://github.com/tpoechtrager/osxcross.git /osxcross && git -C /osxcross checkout -q "$OSXCROSS_COMMIT"
ARG SDK_SHA256=b81e4320bf7fbc11fd25dc52c78d707028ee7c7bd547966bc8f33ee054f78ccd
COPY MacOSX26.5.sdk.tar.xz /osxcross/tarballs/
RUN printf '%s  /osxcross/tarballs/MacOSX26.5.sdk.tar.xz\n' "$SDK_SHA256" | sha256sum -c - \
    && cd /osxcross && UNATTENDED=1 BUILD_FLAVOR=llvm SDK_VERSION=26.5 ENABLE_ARCHS="arm64 x86_64" \
       DEFAULT_DEPLOYMENT_TARGET=11.0 JOBS=8 TARGET_DIR=/opt/osxcross ./build.sh \
    && rm -rf /osxcross
ARG NODE_VERSION=26.14.0
ARG NODE_SHA256=9d71dc178e15eb59247e7acfc863b1ad501d0c8feffbec81ff775d43cfb0e8f1
RUN curl -fsSL --retry 3 -o /tmp/node.tar.xz "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" \
    && printf '%s  /tmp/node.tar.xz\n' "$NODE_SHA256" | sha256sum -c - \
    && tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1 && rm /tmp/node.tar.xz \
    && npm install -g pnpm@12.15.0
ARG RCODESIGN_VERSION=0.29.0
ARG RCODESIGN_SHA256=dbe85cedd8ee4217b64e9a0e4c2aef92ab8bcaaa41f20bde99781ff02e600002
RUN curl -fsSL --retry 3 -o /tmp/rcodesign.tar.gz \
      "https://github.com/indygreg/apple-platform-rs/releases/download/apple-codesign/${RCODESIGN_VERSION}/apple-codesign-${RCODESIGN_VERSION}-x86_64-unknown-linux-musl.tar.gz" \
    && printf '%s  /tmp/rcodesign.tar.gz\n' "$RCODESIGN_SHA256" | sha256sum -c - \
    && tar -xzf /tmp/rcodesign.tar.gz -C /usr/local/bin --strip-components=1 --wildcards '*/rcodesign' \
    && rm /tmp/rcodesign.tar.gz
ENV PATH=/opt/osxcross/bin:$PATH CSC_IDENTITY_AUTO_DISCOVERY=false

FROM ${TOOLCHAIN} AS pack
COPY . /src
WORKDIR /src
ARG NAME=hermes-desktop-macos-arm64
ARG PLATFORM_REVISION
RUN python3 hermes_kubernetes/source/prepare.py --checkout --output hermes-agent \
    && python3 -m hermes_kubernetes.source.desktop --install --pack --target darwin-arm64 \
    && python3 -m hermes_kubernetes.source.desktop --sign-app hermes-agent/apps/desktop/release/mac-arm64/Nyra.app \
    && cd hermes-agent/apps/desktop/release/mac-arm64 && zip -qry "/$NAME.zip" Nyra.app

FROM scratch AS artifact
COPY --from=pack /*.zip /
