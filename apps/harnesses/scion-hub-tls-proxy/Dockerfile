# syntax=docker/dockerfile:1
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Zero-dependency pure-Go TLS reverse proxy sidecar for the in-cluster GKE
# Scion Hub (:8443 -> http://127.0.0.1:8080).
#
# Built by `uv run --frozen esmeralda build scion-hub-tls-proxy` (or `esmeralda build scion`,
# `.cloudbuild/scion-hub-tls-proxy.yaml`) and deployed by immutable `@sha256:` digest in
# `infrastructure/modules/5-workloads/factories/scion-hub-gke`.

FROM golang:1.26-alpine AS builder

ENV GOTOOLCHAIN=local \
    CGO_ENABLED=0 \
    GOOS=linux \
    GOARCH=amd64

WORKDIR /src
COPY go.mod main.go main_test.go ./

RUN go test ./... \
    && go build -trimpath -ldflags="-s -w" -o /out/scion-hub-tls-proxy .

FROM gcr.io/distroless/static-debian12:nonroot

COPY --from=builder /out/scion-hub-tls-proxy /usr/local/bin/scion-hub-tls-proxy

USER 65532:65532

EXPOSE 8443 8444

ENTRYPOINT ["/usr/local/bin/scion-hub-tls-proxy"]
