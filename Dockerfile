# Zecnero node (zecnerod), RPC gateway and dashboard for umbrelOS.
# zecnerod is built from the project's source, pinned by commit.

FROM rust:1.91.0-bookworm AS build

RUN apt-get update \
	&& apt-get install -y --no-install-recommends cmake libclang-dev protobuf-compiler python3 \
	&& rm -rf /var/lib/apt/lists/*

# mainnet-v1.0.0 plus "launch Mainnet with its genesis block"
ARG ZECNEROD_COMMIT=e5301a84218ff293fc4a1b89056e58bb61963d7c
WORKDIR /src/zecnerod
RUN git init -q . \
	&& git fetch -q --depth 1 https://gitlab.com/zecnero/zecnerod.git "${ZECNEROD_COMMIT}" \
	&& git checkout -q FETCH_HEAD \
	&& test "$(git rev-parse HEAD)" = "${ZECNEROD_COMMIT}"

# Without this, zecnerod aborts at every start once the chain is past block 6,286: it compares the
# first complete Orchard subtree with Zcash's. No consensus rule or stored data changes.
COPY patches /src/patches
RUN git apply --verbose /src/patches/zcash-subtree-check.patch

# mainnet-release refuses to compile while any Mainnet parameter is a placeholder
RUN CARGO_INCREMENTAL=0 cargo build --locked --release -p zebrad --bin zecnerod --features mainnet-release \
	&& install -D -m 0755 target/release/zecnerod /out/zecnerod \
	&& strip /out/zecnerod \
	&& rm -rf target

# The app's tests, against the zecnerod that goes into the image
COPY server /app/server
COPY tests /app/tests
RUN cd /app && ZECNEROD=/out/zecnerod python3 -m unittest discover -s tests

FROM python:3.12-slim-bookworm

COPY --from=build /out/zecnerod /usr/local/bin/zecnerod
COPY server /app

ENV HOME=/data \
	PYTHONUNBUFFERED=1 \
	PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
USER 1000:1000
EXPOSE 3000 8732 8733
VOLUME /data

CMD ["python3", "server.py"]
