FROM golang:1.26-alpine@sha256:7092ef53ed1c692a612acc4547cd4f7779deff8936f5e12bd0da12e61fc06b95 AS build
WORKDIR /src
COPY *.go ./
RUN GO111MODULE=off go test ./... && CGO_ENABLED=0 go build -trimpath -o /renew-files schedule.go main.go

FROM goacme/lego:v5.10.0@sha256:433f118def4a00a75abe7737ae28e26f03e5250ae14a5f5195b471371c0eaef2
COPY --from=build /renew-files /renew-files
ENTRYPOINT ["/renew-files"]
