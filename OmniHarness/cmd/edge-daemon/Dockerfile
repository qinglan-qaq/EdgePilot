# Build the edge daemon as a static binary, then run it without a shell.
FROM golang:1.22-alpine AS build

WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/edge-daemon .

FROM alpine:3.20

RUN adduser -D -u 10001 harness
RUN mkdir -p /data/edge && chown harness:harness /data/edge
COPY --from=build /out/edge-daemon /usr/local/bin/edge-daemon

# The container convention from spec §7.2.2: the WAL lives outside the synced
# tree, under /data/edge, while the workspace is mounted elsewhere.
ENV HARNESS_DEFAULT_DB_DIR=/data/edge
WORKDIR /data/edge
USER harness
ENTRYPOINT ["/usr/local/bin/edge-daemon"]
