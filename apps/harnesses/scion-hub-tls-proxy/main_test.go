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

package main

import (
	"bufio"
	"bytes"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"encoding/pem"
	"io"
	"log/slog"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

type testPKI struct {
	caCert    *x509.Certificate
	caCertPEM []byte
	caKey     *ecdsa.PrivateKey
	caPool    *x509.CertPool
}

func newTestPKI(t *testing.T) *testPKI {
	t.Helper()
	caKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatalf("generate ca key: %v", err)
	}
	tmpl := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: "Esmeralda Test Root CA"},
		NotBefore:             time.Now().Add(-time.Hour),
		NotAfter:              time.Now().Add(24 * time.Hour),
		KeyUsage:              x509.KeyUsageCertSign | x509.KeyUsageCRLSign,
		BasicConstraintsValid: true,
		IsCA:                  true,
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &caKey.PublicKey, caKey)
	if err != nil {
		t.Fatalf("create ca cert: %v", err)
	}
	caCert, err := x509.ParseCertificate(der)
	if err != nil {
		t.Fatalf("parse ca cert: %v", err)
	}
	caPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(caPEM) {
		t.Fatal("append ca pem failed")
	}
	return &testPKI{caCert: caCert, caCertPEM: caPEM, caKey: caKey, caPool: pool}
}

func (p *testPKI) issueLeaf(t *testing.T, serial int64, notAfter time.Time, dnsNames ...string) (certChainPEM, keyPEM string) {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatalf("generate leaf key: %v", err)
	}
	tmpl := &x509.Certificate{
		SerialNumber: big.NewInt(serial),
		Subject:      pkix.Name{CommonName: dnsNames[0]},
		DNSNames:     dnsNames,
		IPAddresses:  []net.IP{net.ParseIP("127.0.0.1")},
		NotBefore:    time.Now().Add(-2 * time.Hour),
		NotAfter:     notAfter,
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, p.caCert, &key.PublicKey, p.caKey)
	if err != nil {
		t.Fatalf("create leaf cert: %v", err)
	}
	leafPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
	keyDER, err := x509.MarshalECPrivateKey(key)
	if err != nil {
		t.Fatalf("marshal leaf key: %v", err)
	}
	kPEM := pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: keyDER})
	// Match Layer-3 pki.tf format: leaf + CA chain concatenated in cert_pem.
	return string(leafPEM) + string(p.caCertPEM), string(kPEM)
}

func writeSecretJSON(t *testing.T, path, certPEM, keyPEM string) {
	t.Helper()
	data, err := json.Marshal(tlsSecretPayload{CertPEM: certPEM, KeyPEM: keyPEM})
	if err != nil {
		t.Fatalf("marshal secret json: %v", err)
	}
	if err := os.WriteFile(path, data, 0o600); err != nil {
		t.Fatalf("write secret json: %v", err)
	}
}

func startTestProxy(t *testing.T, secretPath string, upstreamHandler http.Handler, logger *slog.Logger) (addr string, reloader *CertReloader, stop func()) {
	t.Helper()
	upstream := httptest.NewServer(upstreamHandler)
	u, err := parseUpstreamURL(upstream.URL)
	if err != nil {
		upstream.Close()
		t.Fatalf("parse upstream url: %v", err)
	}
	reloader, err = NewCertReloader(secretPath, logger)
	if err != nil {
		upstream.Close()
		t.Fatalf("new cert reloader: %v", err)
	}
	srv := NewTLSServer("127.0.0.1:0", reloader, NewProxyHandler(u, logger))
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		upstream.Close()
		t.Fatalf("listen: %v", err)
	}
	go func() {
		_ = srv.ServeTLS(ln, "", "")
	}()
	return ln.Addr().String(), reloader, func() {
		_ = srv.Close()
		_ = ln.Close()
		upstream.Close()
	}
}

func TestTLSTerminationAndHeaderHardening(t *testing.T) {
	pki := newTestPKI(t)
	certPEM, keyPEM := pki.issueLeaf(t, 100, time.Now().Add(time.Hour),
		"scion-hub.esmeralda.internal",
		"scion-hub.scion-system.svc",
		"scion-hub.scion-system.svc.cluster.local",
	)
	secretPath := filepath.Join(t.TempDir(), "tls.json")
	writeSecretJSON(t, secretPath, certPEM, keyPEM)

	type observed struct {
		Host   string      `json:"host"`
		Header http.Header `json:"header"`
	}
	upstream := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(observed{Host: r.Host, Header: r.Header.Clone()})
	})

	addr, _, stop := startTestProxy(t, secretPath, upstream, nil)
	defer stop()

	client := &http.Client{
		Transport: &http.Transport{
			TLSClientConfig: &tls.Config{
				RootCAs:    pki.caPool,
				ServerName: "scion-hub.scion-system.svc.cluster.local",
				MinVersion: tls.VersionTLS12,
			},
		},
	}
	defer client.CloseIdleConnections()

	req, err := http.NewRequest(http.MethodPost, "https://"+addr+"/api/v1/brokers/join", strings.NewReader(`{}`))
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	req.Host = "scion-hub.scion-system.svc.cluster.local:8443"
	// Inject hostile IAP and forwarding headers to verify every single one is stripped/overwritten.
	req.Header.Set("X-Goog-IAP-JWT-Assertion", "forged.jwt.assertion")
	req.Header.Set("X-Goog-Authenticated-User-Email", "accounts.google.com:attacker@example.com")
	req.Header.Set("X-Goog-Authenticated-User-Id", "accounts.google.com:999999")
	req.Header.Add("X-Forwarded-Proto", "http")
	req.Header.Add("X-Forwarded-Proto", "http")
	req.Header.Set("Forwarded", "for=198.51.100.1;proto=http;host=evil.example")
	req.Header.Set("X-Forwarded-For", "198.51.100.1, 203.0.113.5")
	req.Header.Set("X-Forwarded-Host", "evil.example")
	req.Header.Set("X-Real-Ip", "198.51.100.1")
	req.Header.Set("Authorization", "Bearer broker-join-token")

	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("https request failed: %v", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d, want 200", resp.StatusCode)
	}
	if resp.TLS == nil || resp.TLS.Version < tls.VersionTLS12 {
		t.Fatalf("expected TLS >= 1.2, got %+v", resp.TLS)
	}
	if resp.ProtoMajor != 1 || resp.ProtoMinor != 1 {
		t.Fatalf("expected HTTP/1.1, got %s", resp.Proto)
	}

	var got observed
	if err := json.NewDecoder(resp.Body).Decode(&got); err != nil {
		t.Fatalf("decode response: %v", err)
	}

	for _, stripped := range []string{
		"X-Goog-Iap-Jwt-Assertion",
		"X-Goog-Authenticated-User-Email",
		"X-Goog-Authenticated-User-Id",
		"Forwarded",
	} {
		if vals := got.Header.Values(stripped); len(vals) != 0 {
			t.Errorf("header %s was not stripped: %v", stripped, vals)
		}
	}

	if xfp := got.Header.Values("X-Forwarded-Proto"); len(xfp) != 1 || xfp[0] != "https" {
		t.Errorf("X-Forwarded-Proto = %v, want [https]", xfp)
	}
	if xff := got.Header.Values("X-Forwarded-For"); len(xff) != 1 || xff[0] != "127.0.0.1" {
		t.Errorf("X-Forwarded-For = %v, want [127.0.0.1]", xff)
	}
	if xri := got.Header.Values("X-Real-Ip"); len(xri) != 1 || xri[0] != "127.0.0.1" {
		t.Errorf("X-Real-Ip = %v, want [127.0.0.1]", xri)
	}
	if xfh := got.Header.Get("X-Forwarded-Host"); xfh != "scion-hub.scion-system.svc.cluster.local:8443" {
		t.Errorf("X-Forwarded-Host = %q, want scion-hub.scion-system.svc.cluster.local:8443", xfh)
	}
	if got.Host != "scion-hub.scion-system.svc.cluster.local:8443" {
		t.Errorf("Host = %q, want scion-hub.scion-system.svc.cluster.local:8443", got.Host)
	}
	if auth := got.Header.Get("Authorization"); auth != "Bearer broker-join-token" {
		t.Errorf("Authorization = %q, want preserved token", auth)
	}

	// Verify TLS < 1.2 is rejected.
	oldConn, err := tls.Dial("tcp", addr, &tls.Config{
		RootCAs:    pki.caPool,
		ServerName: "scion-hub.scion-system.svc.cluster.local",
		MaxVersion: tls.VersionTLS11,
	})
	if err == nil {
		_ = oldConn.Close()
		t.Fatal("expected TLS 1.1 handshake to be rejected")
	}
}

func TestWebSocketUpgradePassthrough(t *testing.T) {
	pki := newTestPKI(t)
	certPEM, keyPEM := pki.issueLeaf(t, 101, time.Now().Add(time.Hour), "scion-hub.scion-system.svc.cluster.local")
	secretPath := filepath.Join(t.TempDir(), "tls.json")
	writeSecretJSON(t, secretPath, certPEM, keyPEM)

	upstream := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.EqualFold(r.Header.Get("Upgrade"), "websocket") {
			http.Error(w, "missing upgrade header", http.StatusBadRequest)
			return
		}
		if r.Header.Get("X-Forwarded-Proto") != "https" {
			http.Error(w, "missing https proto", http.StatusForbidden)
			return
		}
		if r.Header.Get("X-Goog-IAP-JWT-Assertion") != "" {
			http.Error(w, "iap header leaked", http.StatusForbidden)
			return
		}
		hj, ok := w.(http.Hijacker)
		if !ok {
			http.Error(w, "hijack unsupported", http.StatusInternalServerError)
			return
		}
		conn, rw, err := hj.Hijack()
		if err != nil {
			return
		}
		defer conn.Close()
		_, _ = rw.WriteString("HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n")
		_ = rw.Flush()

		line, err := rw.ReadString('\n')
		if err != nil {
			return
		}
		_, _ = rw.WriteString("echo:" + line)
		_ = rw.Flush()
	})

	addr, _, stop := startTestProxy(t, secretPath, upstream, nil)
	defer stop()

	conn, err := tls.Dial("tcp", addr, &tls.Config{
		RootCAs:    pki.caPool,
		ServerName: "scion-hub.scion-system.svc.cluster.local",
		NextProtos: []string{"http/1.1"},
	})
	if err != nil {
		t.Fatalf("tls dial: %v", err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(5 * time.Second))

	reqText := "GET /api/v1/runtime-brokers/connect HTTP/1.1\r\n" +
		"Host: scion-hub.scion-system.svc.cluster.local:8443\r\n" +
		"Connection: Upgrade\r\n" +
		"Upgrade: websocket\r\n" +
		"X-Goog-IAP-JWT-Assertion: spoofed\r\n" +
		"X-Forwarded-Proto: http\r\n" +
		"\r\n"
	if _, err := conn.Write([]byte(reqText)); err != nil {
		t.Fatalf("write upgrade request: %v", err)
	}

	br := bufio.NewReader(conn)
	resp, err := http.ReadResponse(br, nil)
	if err != nil {
		t.Fatalf("read upgrade response: %v", err)
	}
	if resp.StatusCode != http.StatusSwitchingProtocols {
		t.Fatalf("status = %d, want 101 Switching Protocols", resp.StatusCode)
	}
	if !strings.EqualFold(resp.Header.Get("Upgrade"), "websocket") {
		t.Fatalf("Upgrade header = %q, want websocket", resp.Header.Get("Upgrade"))
	}

	if _, err := conn.Write([]byte("hello-conduit\n")); err != nil {
		t.Fatalf("write payload: %v", err)
	}
	echo, err := br.ReadString('\n')
	if err != nil {
		t.Fatalf("read echo: %v", err)
	}
	if echo != "echo:hello-conduit\n" {
		t.Fatalf("echo = %q, want %q", echo, "echo:hello-conduit\n")
	}
}

func TestStreamingSSEFlushesImmediately(t *testing.T) {
	pki := newTestPKI(t)
	certPEM, keyPEM := pki.issueLeaf(t, 102, time.Now().Add(time.Hour), "scion-hub.scion-system.svc.cluster.local")
	secretPath := filepath.Join(t.TempDir(), "tls.json")
	writeSecretJSON(t, secretPath, certPEM, keyPEM)

	releaseSecond := make(chan struct{})
	upstream := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		flusher := w.(http.Flusher)
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("data: first\n\n"))
		flusher.Flush()
		<-releaseSecond
		_, _ = w.Write([]byte("data: second\n\n"))
		flusher.Flush()
	})

	addr, _, stop := startTestProxy(t, secretPath, upstream, nil)
	defer stop()

	client := &http.Client{
		Timeout: 5 * time.Second,
		Transport: &http.Transport{
			TLSClientConfig: &tls.Config{
				RootCAs:    pki.caPool,
				ServerName: "scion-hub.scion-system.svc.cluster.local",
			},
		},
	}
	defer client.CloseIdleConnections()

	resp, err := client.Get("https://" + addr + "/api/v1/events")
	if err != nil {
		t.Fatalf("sse get: %v", err)
	}
	defer resp.Body.Close()

	br := bufio.NewReader(resp.Body)
	first, err := br.ReadString('\n')
	if err != nil {
		t.Fatalf("read first sse event before stream end: %v", err)
	}
	if first != "data: first\n" {
		t.Fatalf("first line = %q, want %q", first, "data: first\n")
	}
	close(releaseSecond)
	rest, err := io.ReadAll(br)
	if err != nil {
		t.Fatalf("read remainder: %v", err)
	}
	if !strings.Contains(string(rest), "data: second\n") {
		t.Fatalf("remainder = %q, want data: second", string(rest))
	}
}

func TestCertReloadSymlinkSwapAndBadSecretFailClosed(t *testing.T) {
	pki := newTestPKI(t)
	cert1, key1 := pki.issueLeaf(t, 201, time.Now().Add(time.Hour), "scion-hub.scion-system.svc.cluster.local")
	cert2, key2 := pki.issueLeaf(t, 202, time.Now().Add(2*time.Hour), "scion-hub.scion-system.svc.cluster.local")

	// Simulate GKE Secret Manager CSI atomic symlink swap (..data -> version dir).
	dir := t.TempDir()
	v1Dir := filepath.Join(dir, "v1")
	v2Dir := filepath.Join(dir, "v2")
	badDir := filepath.Join(dir, "bad")
	for _, d := range []string{v1Dir, v2Dir, badDir} {
		if err := os.MkdirAll(d, 0o700); err != nil {
			t.Fatalf("mkdir %s: %v", d, err)
		}
	}
	writeSecretJSON(t, filepath.Join(v1Dir, "tls.json"), cert1, key1)
	writeSecretJSON(t, filepath.Join(v2Dir, "tls.json"), cert2, key2)
	// Mismatched cert/key payload (cert1 + key2) to verify reload rejects and never logs key2.
	writeSecretJSON(t, filepath.Join(badDir, "tls.json"), cert1, key2)

	dataLink := filepath.Join(dir, "..data")
	secretLink := filepath.Join(dir, "tls.json")
	if err := os.Symlink(v1Dir, dataLink); err != nil {
		t.Fatalf("symlink v1: %v", err)
	}
	if err := os.Symlink(filepath.Join("..data", "tls.json"), secretLink); err != nil {
		t.Fatalf("symlink tls.json: %v", err)
	}

	var logBuf bytes.Buffer
	var logMu sync.Mutex
	logger := slog.New(slog.NewJSONHandler(&syncWriter{mu: &logMu, w: &logBuf}, nil))

	addr, reloader, stop := startTestProxy(t, secretLink, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	}), logger)
	defer stop()

	dialSerial := func() *big.Int {
		conn, err := tls.Dial("tcp", addr, &tls.Config{
			RootCAs:    pki.caPool,
			ServerName: "scion-hub.scion-system.svc.cluster.local",
		})
		if err != nil {
			t.Fatalf("tls dial: %v", err)
		}
		defer conn.Close()
		return conn.ConnectionState().PeerCertificates[0].SerialNumber
	}

	if got := dialSerial(); got.Int64() != 201 {
		t.Fatalf("initial cert serial = %v, want 201", got)
	}

	swap := func(target string) {
		tmp := filepath.Join(dir, "..data.tmp")
		_ = os.Remove(tmp)
		if err := os.Symlink(target, tmp); err != nil {
			t.Fatalf("symlink tmp: %v", err)
		}
		if err := os.Rename(tmp, dataLink); err != nil {
			t.Fatalf("rename symlink: %v", err)
		}
	}

	// Swap to cert2 and verify concurrent handshakes pick it up cleanly under -race.
	swap(v2Dir)
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if got := dialSerial(); got.Int64() != 202 {
				t.Errorf("reloaded cert serial = %v, want 202", got)
			}
		}()
	}
	wg.Wait()

	// Swap to mismatched cert/key: must reject bad secret and keep serving valid cert2.
	swap(badDir)
	if err := reloader.Reload(); err == nil {
		t.Fatal("expected Reload() to reject mismatched cert/key")
	}
	if got := dialSerial(); got.Int64() != 202 {
		t.Fatalf("after bad reload, cert serial = %v, want prior valid 202", got)
	}

	logMu.Lock()
	logs := logBuf.String()
	logMu.Unlock()
	if strings.Contains(logs, "PRIVATE KEY") {
		t.Fatalf("logs leaked private key marker: %s", logs)
	}
	keyBody := strings.Split(strings.TrimSpace(key2), "\n")[1]
	if strings.Contains(logs, keyBody) {
		t.Fatalf("logs leaked private key bytes")
	}
}

func TestStartupBadSecretsFailClosedAndNeverLeakKeys(t *testing.T) {
	pki := newTestPKI(t)
	cert1, key1 := pki.issueLeaf(t, 301, time.Now().Add(time.Hour), "scion-hub.scion-system.svc.cluster.local")
	_, key2 := pki.issueLeaf(t, 302, time.Now().Add(time.Hour), "scion-hub.scion-system.svc.cluster.local")
	expiredCert, expiredKey := pki.issueLeaf(t, 303, time.Now().Add(-time.Minute), "scion-hub.scion-system.svc.cluster.local")

	dir := t.TempDir()
	// Built from parts so repository PEM header scanners do not flag this synthetic test payload.
	fakePEMHeader := "-----" + "BEGIN EC " + "PRIVATE KEY-----"
	cases := []struct {
		name    string
		content string
		missing bool
	}{
		{name: "missing", missing: true},
		{name: "empty", content: ""},
		{name: "malformed_json", content: `{"cert_pem": "x", "key_pem": "` + fakePEMHeader + `\nSECRETKEYBYTES`},
		{name: "missing_key", content: `{"cert_pem":"x"}`},
		{name: "mismatched_pair", content: mustJSON(t, cert1, key2)},
		{name: "expired_leaf", content: mustJSON(t, expiredCert, expiredKey)},
	}
	_ = key1

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			p := filepath.Join(dir, tc.name+".json")
			if !tc.missing {
				if err := os.WriteFile(p, []byte(tc.content), 0o600); err != nil {
					t.Fatalf("write: %v", err)
				}
			}
			_, err := NewCertReloader(p, nil)
			if err == nil {
				t.Fatalf("expected error for %s", tc.name)
			}
			if strings.Contains(err.Error(), "PRIVATE KEY") || strings.Contains(err.Error(), "SECRETKEYBYTES") {
				t.Fatalf("error leaked private key material: %v", err)
			}
		})
	}
}

func TestExpiredCachedCertFailsClosedAndUnhealthy(t *testing.T) {
	pki := newTestPKI(t)
	expiry := time.Now().Add(30 * time.Minute)
	certPEM, keyPEM := pki.issueLeaf(t, 401, expiry, "scion-hub.scion-system.svc.cluster.local")
	p := filepath.Join(t.TempDir(), "tls.json")
	writeSecretJSON(t, p, certPEM, keyPEM)

	now := time.Now()
	reloader, err := newCertReloaderWithClock(p, nil, func() time.Time { return now })
	if err != nil {
		t.Fatalf("load: %v", err)
	}
	health := NewHealthHandler(reloader)

	rec := httptest.NewRecorder()
	health.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("healthy status = %d, want 200", rec.Code)
	}

	// Advance clock past expiry: both GetCertificate and /healthz must fail closed.
	now = expiry.Add(time.Second)
	if _, err := reloader.GetCertificate(nil); err == nil {
		t.Fatal("expected GetCertificate to fail closed for expired cert")
	}
	rec2 := httptest.NewRecorder()
	health.ServeHTTP(rec2, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if rec2.Code != http.StatusServiceUnavailable {
		t.Fatalf("expired status = %d, want 503", rec2.Code)
	}
}

func TestProxyRejectsPlaintextRequestAndNonLoopbackUpstream(t *testing.T) {
	u, err := url.Parse("http://127.0.0.1:8080")
	if err != nil {
		t.Fatal(err)
	}
	h := NewProxyHandler(u, nil)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if rec.Code != http.StatusForbidden {
		t.Fatalf("non-TLS request status = %d, want 403", rec.Code)
	}

	for _, bad := range []string{
		"",
		"https://127.0.0.1:8080",
		"http://10.0.0.5:8080",
		"http://scion-hub.scion-system.svc.cluster.local:8080",
	} {
		if _, err := parseUpstreamURL(bad); err == nil {
			t.Errorf("expected parseUpstreamURL(%q) to fail", bad)
		}
	}
	for _, good := range []string{
		"http://127.0.0.1:8080",
		"http://[::1]:8080",
		"http://localhost:8080",
	} {
		if _, err := parseUpstreamURL(good); err != nil {
			t.Errorf("expected parseUpstreamURL(%q) to succeed, got %v", good, err)
		}
	}
}

func mustJSON(t *testing.T, certPEM, keyPEM string) string {
	t.Helper()
	b, err := json.Marshal(tlsSecretPayload{CertPEM: certPEM, KeyPEM: keyPEM})
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

type syncWriter struct {
	mu *sync.Mutex
	w  io.Writer
}

func (s *syncWriter) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.w.Write(p)
}
