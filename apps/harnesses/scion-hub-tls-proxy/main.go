// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// Command scion-hub-tls-proxy is a minimal, zero-dependency TLS reverse proxy
// sidecar for the in-cluster GKE Scion Hub (:8443 -> http://127.0.0.1:8080).
//
// It reads the Layer-3 internal PKI JSON secret ({"cert_pem": "...", "key_pem": "..."})
// mounted by the GKE Secret Manager CSI add-on (secrets-store-gke.csi.k8s.io),
// reloads certificates atomically on file/symlink updates, enforces TLS 1.2+,
// preserves HTTP/1.1 streaming/SSE and WebSocket upgrades, forces
// X-Forwarded-Proto: https, and strips all incoming IAP and forwarding headers
// so internal pod traffic can never spoof an IAP session or proxy scheme.
package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"os/signal"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

const (
	defaultListenAddr    = ":8443"
	defaultHealthAddr    = ":8444"
	defaultUpstreamURL   = "http://127.0.0.1:8080"
	defaultTLSSecretFile = "/var/run/secrets/scion-tls/tls.json"
	maxSecretBytes       = 1 << 20 // 1 MiB ceiling for cert + key JSON
)

var (
	// iapHeaders are stripped unconditionally on the internal TLS listener so
	// cluster workloads can never inject IAP identity assertions over :8443.
	iapHeaders = []string{
		"X-Goog-IAP-JWT-Assertion",
		"X-Goog-Authenticated-User-Email",
		"X-Goog-Authenticated-User-Id",
	}

	// clientForwardingHeaders are stripped before writing authoritative values
	// observed directly by this TLS-terminating listener.
	clientForwardingHeaders = []string{
		"Forwarded",
		"X-Forwarded-Proto",
		"X-Forwarded-For",
		"X-Forwarded-Host",
		"X-Real-Ip",
	}
)

type tlsSecretPayload struct {
	CertPEM string `json:"cert_pem"`
	KeyPEM  string `json:"key_pem"`
}

type certSnapshot struct {
	cert     *tls.Certificate
	notAfter time.Time
	info     os.FileInfo
	subject  string
	serial   string
}

// CertReloader loads a TLS certificate/key pair from a JSON secret file and
// reloads atomically when the underlying file or CSI symlink target changes.
// Error messages and logs never include raw secret payloads or private key bytes.
type CertReloader struct {
	path    string
	now     func() time.Time
	logger  *slog.Logger
	mu      sync.Mutex
	current atomic.Pointer[certSnapshot]
}

// NewCertReloader reads and validates path eagerly, failing closed if the
// secret cannot be loaded, parsed, matched, or has already expired.
func NewCertReloader(path string, logger *slog.Logger) (*CertReloader, error) {
	return newCertReloaderWithClock(path, logger, time.Now)
}

func newCertReloaderWithClock(path string, logger *slog.Logger, now func() time.Time) (*CertReloader, error) {
	if strings.TrimSpace(path) == "" {
		return nil, errors.New("tls secret file path is empty")
	}
	if logger == nil {
		logger = slog.New(slog.NewJSONHandler(io.Discard, nil))
	}
	r := &CertReloader{
		path:   path,
		now:    now,
		logger: logger,
	}
	if err := r.Reload(); err != nil {
		return nil, err
	}
	return r, nil
}

// Reload forces reading and validating the JSON secret from disk. On failure,
// any previously loaded valid certificate remains untouched and a sanitized error
// is returned.
func (r *CertReloader) Reload() error {
	r.mu.Lock()
	defer r.mu.Unlock()
	info, err := os.Stat(r.path)
	if err != nil {
		return fmt.Errorf("stat tls secret %q: %s", r.path, sanitizeFSErr(err))
	}
	return r.loadLocked(info)
}

// GetCertificate implements crypto/tls.Config.GetCertificate. It checks file
// metadata (following Kubernetes/CSI symlinks) and reloads atomically when the
// file changes. Fails closed if no unexpired certificate is available.
func (r *CertReloader) GetCertificate(_ *tls.ClientHelloInfo) (*tls.Certificate, error) {
	cur := r.current.Load()
	info, statErr := os.Stat(r.path)
	if statErr != nil {
		r.logger.Error("failed to stat TLS secret during reload check", "path", r.path, "error", sanitizeFSErr(statErr))
	} else if cur == nil || fileChanged(cur.info, info) {
		r.mu.Lock()
		cur = r.current.Load()
		if cur == nil || fileChanged(cur.info, info) {
			if err := r.loadLocked(info); err != nil {
				r.logger.Error("rejected invalid TLS secret on reload; keeping prior certificate if still valid", "path", r.path, "error", err.Error())
			} else {
				cur = r.current.Load()
			}
		}
		r.mu.Unlock()
	}

	if cur == nil || cur.cert == nil {
		return nil, errors.New("no valid TLS certificate loaded")
	}
	if r.now().After(cur.notAfter) {
		return nil, errors.New("loaded TLS certificate is expired")
	}
	return cur.cert, nil
}

// Healthy reports whether an unexpired certificate is currently loaded.
func (r *CertReloader) Healthy() bool {
	cur := r.current.Load()
	if cur == nil || cur.cert == nil {
		return false
	}
	return !r.now().After(cur.notAfter)
}

func (r *CertReloader) loadLocked(info os.FileInfo) error {
	if info.Size() <= 0 || info.Size() > maxSecretBytes {
		return fmt.Errorf("tls secret %q has invalid size %d bytes", r.path, info.Size())
	}
	f, err := os.Open(r.path)
	if err != nil {
		return fmt.Errorf("open tls secret %q: %s", r.path, sanitizeFSErr(err))
	}
	defer f.Close()

	raw, err := io.ReadAll(io.LimitReader(f, maxSecretBytes+1))
	if err != nil {
		return fmt.Errorf("read tls secret %q: %s", r.path, sanitizeFSErr(err))
	}
	if len(raw) > maxSecretBytes {
		return fmt.Errorf("tls secret %q exceeds %d byte limit", r.path, maxSecretBytes)
	}

	var payload tlsSecretPayload
	if err := json.Unmarshal(raw, &payload); err != nil {
		return errors.New("invalid TLS secret JSON payload")
	}
	certPEM := strings.TrimSpace(payload.CertPEM)
	keyPEM := strings.TrimSpace(payload.KeyPEM)
	if certPEM == "" || keyPEM == "" {
		return errors.New("TLS secret JSON missing required cert_pem or key_pem field")
	}

	pair, err := tls.X509KeyPair([]byte(certPEM+"\n"), []byte(keyPEM+"\n"))
	if err != nil {
		return errors.New("invalid X.509 certificate or private key pair")
	}
	if len(pair.Certificate) == 0 {
		return errors.New("TLS certificate chain is empty")
	}
	leaf, err := x509.ParseCertificate(pair.Certificate[0])
	if err != nil {
		return errors.New("failed to parse leaf X.509 certificate")
	}
	pair.Leaf = leaf

	if r.now().After(leaf.NotAfter) {
		return fmt.Errorf("leaf TLS certificate expired at %s", leaf.NotAfter.UTC().Format(time.RFC3339))
	}

	snap := &certSnapshot{
		cert:     &pair,
		notAfter: leaf.NotAfter,
		info:     info,
		subject:  leaf.Subject.CommonName,
		serial:   leaf.SerialNumber.Text(16),
	}
	r.current.Store(snap)
	r.logger.Info("loaded TLS certificate",
		"path", r.path,
		"common_name", snap.subject,
		"serial", snap.serial,
		"not_after", snap.notAfter.UTC().Format(time.RFC3339),
	)
	return nil
}

func fileChanged(prev, cur os.FileInfo) bool {
	if prev == nil || cur == nil {
		return true
	}
	if !os.SameFile(prev, cur) {
		return true
	}
	return !prev.ModTime().Equal(cur.ModTime()) || prev.Size() != cur.Size()
}

func sanitizeFSErr(err error) string {
	switch {
	case errors.Is(err, os.ErrNotExist):
		return "file not found"
	case errors.Is(err, os.ErrPermission):
		return "permission denied"
	default:
		return "i/o error"
	}
}

// parseUpstreamURL validates that the proxy forwards strictly over http:// to a
// loopback host (127.0.0.1, ::1, or localhost) inside the same Pod.
func parseUpstreamURL(raw string) (*url.URL, error) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return nil, errors.New("upstream URL is required")
	}
	u, err := url.Parse(trimmed)
	if err != nil || u.Host == "" {
		return nil, fmt.Errorf("invalid upstream URL %q", trimmed)
	}
	if !strings.EqualFold(u.Scheme, "http") {
		return nil, fmt.Errorf("upstream URL %q must use http scheme (loopback sidecar hop)", trimmed)
	}
	host := strings.ToLower(u.Hostname())
	ip := net.ParseIP(host)
	if host != "localhost" && (ip == nil || !ip.IsLoopback()) {
		return nil, fmt.Errorf("upstream URL host %q must be a loopback address", host)
	}
	return u, nil
}

// NewProxyHandler constructs the reverse proxy handler enforcing TLS arrival,
// stripping all IAP and client-supplied forwarding headers, forcing
// X-Forwarded-Proto: https, and streaming HTTP/1.1 + WebSocket upgrades with
// zero response buffering.
func NewProxyHandler(upstream *url.URL, logger *slog.Logger) http.Handler {
	if logger == nil {
		logger = slog.New(slog.NewJSONHandler(io.Discard, nil))
	}
	transport := &http.Transport{
		Proxy: nil, // Never send loopback sidecar hops through an HTTP proxy.
		DialContext: (&net.Dialer{
			Timeout:   10 * time.Second,
			KeepAlive: 30 * time.Second,
		}).DialContext,
		ForceAttemptHTTP2:     false,
		TLSNextProto:          make(map[string]func(string, *tls.Conn) http.RoundTripper),
		MaxIdleConns:          100,
		MaxIdleConnsPerHost:   100,
		IdleConnTimeout:       90 * time.Second,
		ResponseHeaderTimeout: 0, // Allow long-running SSE / WebSocket / streaming responses.
	}

	rp := &httputil.ReverseProxy{
		Transport:     transport,
		FlushInterval: -1, // Immediate flush for SSE and chunked streaming (proxy_buffering off).
		Rewrite: func(pr *httputil.ProxyRequest) {
			out := pr.Out
			out.URL.Scheme = upstream.Scheme
			out.URL.Host = upstream.Host
			out.Host = pr.In.Host

			for _, h := range iapHeaders {
				out.Header.Del(h)
			}
			for _, h := range clientForwardingHeaders {
				out.Header.Del(h)
			}

			out.Header.Set("X-Forwarded-Proto", "https")
			if pr.In.Host != "" {
				out.Header.Set("X-Forwarded-Host", pr.In.Host)
			}
			if peer, _, err := net.SplitHostPort(pr.In.RemoteAddr); err == nil && peer != "" {
				out.Header.Set("X-Forwarded-For", peer)
				out.Header.Set("X-Real-Ip", peer)
			}
		},
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
			logger.Warn("upstream proxy error", "method", r.Method, "path", r.URL.Path, "error", err.Error())
			http.Error(w, "Bad Gateway", http.StatusBadGateway)
		},
	}

	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.TLS == nil {
			http.Error(w, "TLS required", http.StatusForbidden)
			return
		}
		rp.ServeHTTP(w, r)
	})
}

// NewHealthHandler exposes GET/HEAD /healthz reporting certificate readiness
// without ever forwarding to the Hub.
func NewHealthHandler(reloader *CertReloader) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet && r.Method != http.MethodHead {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		if !reloader.Healthy() {
			w.WriteHeader(http.StatusServiceUnavailable)
			if r.Method == http.MethodGet {
				_, _ = w.Write([]byte(`{"status":"unready"}`))
			}
			return
		}
		w.WriteHeader(http.StatusOK)
		if r.Method == http.MethodGet {
			_, _ = w.Write([]byte(`{"status":"ok"}`))
		}
	})
	return mux
}

// NewTLSServer builds the HTTPS server (TLS 1.2+, HTTP/1.1 only for reliable
// RFC 6455 WebSocket upgrades, unbounded read/write timeouts for long-lived
// broker control channels and Conduit sessions).
func NewTLSServer(listenAddr string, reloader *CertReloader, handler http.Handler) *http.Server {
	return &http.Server{
		Addr:    listenAddr,
		Handler: handler,
		TLSConfig: &tls.Config{
			MinVersion:     tls.VersionTLS12,
			GetCertificate: reloader.GetCertificate,
			NextProtos:     []string{"http/1.1"},
		},
		// Disable HTTP/2 on the TLS listener (parity with nginx `listen 8443 ssl;`)
		// so RFC 6455 WebSocket upgrade requests always negotiate over HTTP/1.1.
		TLSNextProto:      make(map[string]func(*http.Server, *tls.Conn, http.Handler)),
		ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout:       120 * time.Second,
	}
}

func envOr(key, fallback string) string {
	if v := strings.TrimSpace(os.Getenv(key)); v != "" {
		return v
	}
	return fallback
}

func main() {
	logger := slog.New(slog.NewJSONHandler(os.Stderr, &slog.HandlerOptions{Level: slog.LevelInfo}))

	listenAddr := flag.String("listen-addr", envOr("LISTEN_ADDR", defaultListenAddr), "TLS listen address")
	healthAddr := flag.String("health-addr", envOr("HEALTH_ADDR", defaultHealthAddr), "Plain-HTTP /healthz probe listen address (empty disables)")
	upstreamRaw := flag.String("upstream-url", envOr("UPSTREAM_URL", defaultUpstreamURL), "Loopback HTTP upstream URL")
	secretFile := flag.String("tls-secret-file", envOr("TLS_SECRET_FILE", defaultTLSSecretFile), "Path to Layer-3 TLS JSON secret (cert_pem + key_pem)")
	flag.Parse()

	upstream, err := parseUpstreamURL(*upstreamRaw)
	if err != nil {
		logger.Error("invalid configuration", "error", err.Error())
		os.Exit(1)
	}

	reloader, err := NewCertReloader(*secretFile, logger)
	if err != nil {
		logger.Error("failed to load initial TLS secret", "path", *secretFile, "error", err.Error())
		os.Exit(1)
	}

	tlsSrv := NewTLSServer(*listenAddr, reloader, NewProxyHandler(upstream, logger))
	tlsLn, err := net.Listen("tcp", *listenAddr)
	if err != nil {
		logger.Error("failed to bind TLS listener", "addr", *listenAddr, "error", err.Error())
		os.Exit(1)
	}

	var healthSrv *http.Server
	errCh := make(chan error, 2)

	if strings.TrimSpace(*healthAddr) != "" {
		healthSrv = &http.Server{
			Addr:              *healthAddr,
			Handler:           NewHealthHandler(reloader),
			ReadHeaderTimeout: 5 * time.Second,
			ReadTimeout:       5 * time.Second,
			WriteTimeout:      5 * time.Second,
			IdleTimeout:       30 * time.Second,
		}
		hLn, err := net.Listen("tcp", *healthAddr)
		if err != nil {
			_ = tlsLn.Close()
			logger.Error("failed to bind health listener", "addr", *healthAddr, "error", err.Error())
			os.Exit(1)
		}
		logger.Info("health listener started", "addr", *healthAddr)
		go func() {
			if err := healthSrv.Serve(hLn); err != nil && !errors.Is(err, http.ErrServerClosed) {
				errCh <- fmt.Errorf("health server: %w", err)
			}
		}()
	}

	logger.Info("TLS reverse proxy started", "listen_addr", *listenAddr, "upstream", upstream.String())
	go func() {
		if err := tlsSrv.ServeTLS(tlsLn, "", ""); err != nil && !errors.Is(err, http.ErrServerClosed) {
			errCh <- fmt.Errorf("tls server: %w", err)
		}
	}()

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)

	select {
	case sig := <-sigCh:
		logger.Info("shutting down on signal", "signal", sig.String())
	case err := <-errCh:
		logger.Error("server exited unexpectedly", "error", err.Error())
		os.Exit(1)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if err := tlsSrv.Shutdown(ctx); err != nil {
		logger.Error("TLS server shutdown error", "error", err.Error())
	}
	if healthSrv != nil {
		if err := healthSrv.Shutdown(ctx); err != nil {
			logger.Error("health server shutdown error", "error", err.Error())
		}
	}
}
