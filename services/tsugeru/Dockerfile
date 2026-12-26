FROM --platform=$BUILDPLATFORM rust:1-bookworm AS build
ARG TARGETARCH
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY src ./src
RUN case "$TARGETARCH" in \
      amd64) arch=x86_64; compiler=gcc-x86-64-linux-gnu ;; \
      arm64) arch=aarch64; compiler=gcc-aarch64-linux-gnu ;; \
      *) exit 1 ;; \
    esac && \
    target="$arch-unknown-linux-gnu" && \
    if [ "$(uname -m)" != "$arch" ]; then \
      apt-get update && apt-get install -y --no-install-recommends "$compiler" "libc6-dev-$TARGETARCH-cross" && \
      rustup target add "$target"; \
    fi && \
    RUSTFLAGS="-C linker=$arch-linux-gnu-gcc" cargo build --locked --release --target "$target" -j 2 && \
    cp "target/$target/release/tsugeru" /tsugeru

FROM gcr.io/distroless/cc-debian12:nonroot
COPY --from=build /tsugeru /tsugeru
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["/tsugeru"]
