FROM python:3.12-slim AS builder

RUN apt-get update \
	&& apt-get install -y --no-install-recommends protobuf-compiler jq curl ca-certificates libprotobuf-dev \
	&& rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY . .

# Leave empty to build against the Chatto tag pinned in scripts/generate_pb.sh;
# override (e.g. --build-arg CHATTO_REF=v0.6.0) when tracking a new release.
ARG CHATTO_REF=
RUN chmod +x scripts/generate_pb.sh && CHATTO_REF="${CHATTO_REF}" ./scripts/generate_pb.sh

RUN pip wheel --no-cache-dir --wheel-dir /wheels .

FROM python:3.12-slim

COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir /wheels/* && rm -rf /wheels

COPY --from=builder /src/chatto_bridge/_pb /usr/local/lib/python3.12/site-packages/chatto_bridge/_pb

WORKDIR /app
RUN chown -R nobody:nogroup /app
RUN chown -R nobody:nogroup /app /usr/local/lib/python3.12/site-packages/chatto_bridge/_pb
USER nobody

CMD ["chatto-bridge"]
