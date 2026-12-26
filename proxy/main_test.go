package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net"
	"strings"
	"testing"
	"time"
)

func startEchoServer(t *testing.T) (int, func()) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				defer conn.Close()
				_, _ = io.Copy(conn, conn)
			}(c)
		}
	}()
	return ln.Addr().(*net.TCPAddr).Port, func() { _ = ln.Close() }
}

func startTestProxy(t *testing.T, cfg config) (string, func()) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	if cfg.maxConns == 0 {
		cfg.maxConns = 64
	}
	if cfg.maxHeaderBytes == 0 {
		cfg.maxHeaderBytes = 8192
	}
	if cfg.headerTimeout == 0 {
		cfg.headerTimeout = 2 * time.Second
	}
	if cfg.partialTimeout == 0 {
		cfg.partialTimeout = 150 * time.Millisecond
	}
	if cfg.dialTimeout == 0 {
		cfg.dialTimeout = 2 * time.Second
	}
	if cfg.bannerWait == 0 {
		cfg.bannerWait = 2 * time.Second
	}
	if cfg.idleTimeout == 0 {
		cfg.idleTimeout = 2 * time.Second
	}
	ctx, cancel := context.WithCancel(context.Background())
	srv := newServer(cfg, log.New(io.Discard, "", 0))
	done := make(chan struct{})
	go func() {
		srv.serve(ctx, []net.Listener{ln})
		close(done)
	}()
	return ln.Addr().String(), func() {
		cancel()
		<-done
	}
}

func TestParsePortsMultiFormat(t *testing.T) {
	got, err := parsePorts([]string{"8080,8888", "9090 8080"})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	want := []int{8080, 8888, 9090}
	if len(got) != len(want) {
		t.Fatalf("got %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("got %v, want %v", got, want)
		}
	}
	if _, err := parsePorts([]string{"99999"}); err == nil {
		t.Fatal("expected error for invalid port")
	}
}

func TestBackendHeaderTunnelAndWebSocketUpgrade(t *testing.T) {
	echoPort, stopEcho := startEchoServer(t)
	defer stopEcho()

	addr, stopProxy := startTestProxy(t, config{defaultPort: 1})
	defer stopProxy()

	conn, err := net.DialTimeout("tcp", addr, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(3 * time.Second))

	req := fmt.Sprintf("GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n%s: %d\r\n\r\n", backendHeader, echoPort)
	if _, err := io.WriteString(conn, req); err != nil {
		t.Fatal(err)
	}

	buf := make([]byte, 1024)
	n, err := conn.Read(buf)
	if err != nil {
		t.Fatal(err)
	}
	hdr := string(buf[:n])
	if !strings.Contains(hdr, "101 Switching Protocols") || !strings.Contains(hdr, "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=") {
		t.Fatalf("unexpected upgrade response: %q", hdr)
	}

	if _, err := io.WriteString(conn, "HELLO_KABUTI"); err != nil {
		t.Fatal(err)
	}
	n, err = conn.Read(buf)
	if err != nil {
		t.Fatal(err)
	}
	if string(buf[:n]) != "HELLO_KABUTI" {
		t.Fatalf("got echoed %q, want HELLO_KABUTI", string(buf[:n]))
	}
}

func TestSecurityChecks(t *testing.T) {
	addr, stopProxy := startTestProxy(t, config{
		defaultPort:    22,
		allowedPorts:   map[int]bool{22: true},
		maxHeaderBytes: 512,
	})
	defer stopProxy()

	send := func(req string) string {
		c, err := net.DialTimeout("tcp", addr, time.Second)
		if err != nil {
			t.Fatal(err)
		}
		defer c.Close()
		_ = c.SetDeadline(time.Now().Add(2 * time.Second))
		_, _ = io.WriteString(c, req)
		b, _ := io.ReadAll(c)
		return string(b)
	}

	if r := send("GET / HTTP/1.1\r\n" + backendHeader + ": 9999\r\n\r\n"); !strings.Contains(r, "403 Forbidden") {
		t.Fatalf("expected 403 for disallowed port, got %q", r)
	}
	if r := send("GET / HTTP/1.1\r\n" + backendHeader + ": abc\r\n\r\n"); !strings.Contains(r, "400 Bad Request") {
		t.Fatalf("expected 400 for invalid port, got %q", r)
	}
	if r := send("GET / HTTP/1.1\r\nX-Big: " + strings.Repeat("A", 600) + "\r\n\r\n"); !strings.Contains(r, "431 ") {
		t.Fatalf("expected 431 for oversized header, got %q", r)
	}

	hz := send("GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
	if !strings.Contains(hz, "200 OK") {
		t.Fatalf("expected 200 OK on /healthz, got %q", hz)
	}
	parts := strings.SplitN(hz, "\r\n\r\n", 2)
	var body map[string]any
	if len(parts) != 2 || json.Unmarshal([]byte(parts[1]), &body) != nil || body["name"] != appName || body["version"] != appVersion {
		t.Fatalf("unexpected /healthz body: %q", hz)
	}
}

func TestPartialPayloadWithoutBlankLine(t *testing.T) {
	echoPort, stopEcho := startEchoServer(t)
	defer stopEcho()

	addr, stopProxy := startTestProxy(t, config{defaultPort: 1, partialTimeout: 120 * time.Millisecond})
	defer stopProxy()

	conn, err := net.DialTimeout("tcp", addr, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(2 * time.Second))

	// Incomplete payload missing trailing CRLFCRLF (legacy HTTP Injector compatibility)
	_, err = io.WriteString(conn, fmt.Sprintf("GET / HTTP/1.1\r\n%s: %d\r\n", backendHeader, echoPort))
	if err != nil {
		t.Fatal(err)
	}

	buf := make([]byte, 1024)
	n, err := conn.Read(buf)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(buf[:n]), "101 Switching Protocols") {
		t.Fatalf("expected 101 for partial payload, got %q", string(buf[:n]))
	}
	_, _ = io.WriteString(conn, "PARTIAL_OK")
	n, err = conn.Read(buf)
	if err != nil || string(buf[:n]) != "PARTIAL_OK" {
		t.Fatalf("expected PARTIAL_OK echo, got %q err=%v", string(buf[:n]), err)
	}
}

func TestSimple101Flag(t *testing.T) {
	echoPort, stopEcho := startEchoServer(t)
	defer stopEcho()

	addr, stopProxy := startTestProxy(t, config{defaultPort: 1, simple101: true})
	defer stopProxy()

	conn, err := net.DialTimeout("tcp", addr, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(2 * time.Second))

	req := fmt.Sprintf("GET / HTTP/1.1\r\nUpgrade: websocket\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n%s: %d\r\n\r\n", backendHeader, echoPort)
	_, _ = io.WriteString(conn, req)
	buf := make([]byte, 1024)
	n, err := conn.Read(buf)
	if err != nil {
		t.Fatal(err)
	}
	if string(buf[:n]) != "HTTP/1.1 101 Switching Protocols\r\n\r\n" {
		t.Fatalf("expected plain 101 with --simple-101, got %q", string(buf[:n]))
	}
}

func TestUpgradeWebsocketWithoutKey(t *testing.T) {
	echoPort, stopEcho := startEchoServer(t)
	defer stopEcho()

	addr, stopProxy := startTestProxy(t, config{defaultPort: echoPort})
	defer stopProxy()

	conn, err := net.DialTimeout("tcp", addr, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(2 * time.Second))

	req := "GET /mwaka HTTP/1.1\r\nHost: d2tdf98fk77bwh.cloudfront.net\r\nConnection: Upgrade\r\nUser-Agent: Test\r\nUpgrade: websocket\r\n\r\n"
	if _, err := io.WriteString(conn, req); err != nil {
		t.Fatal(err)
	}
	buf := make([]byte, 1024)
	n, err := conn.Read(buf)
	if err != nil {
		t.Fatal(err)
	}
	hdr := string(buf[:n])
	if !strings.Contains(hdr, "101 Switching Protocols") || !strings.Contains(hdr, "Upgrade: websocket") || !strings.Contains(hdr, "Connection: Upgrade") || strings.Contains(hdr, "Sec-WebSocket-Accept") {
		t.Fatalf("unexpected ws upgrade without key response: %q", hdr)
	}
	if _, err := io.WriteString(conn, "SSH-2.0-Test\r\n"); err != nil {
		t.Fatal(err)
	}
	n, err = conn.Read(buf)
	if err != nil || string(buf[:n]) != "SSH-2.0-Test\r\n" {
		t.Fatalf("expected tunnel echo, got %q err=%v", string(buf[:n]), err)
	}
}

func TestHalfOpenClientDrainAfterUpstreamCloses(t *testing.T) {
	// Upstream closes immediately after accepting, while client never sends FIN.
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			_ = c.Close()
		}
	}()
	upPort := ln.Addr().(*net.TCPAddr).Port

	// Use a long idleTimeout (30s) to verify the 5s half-close drain timer kicks in quickly.
	addr, stopProxy := startTestProxy(t, config{defaultPort: upPort, idleTimeout: 30 * time.Second})
	defer stopProxy()

	conn, err := net.DialTimeout("tcp", addr, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()

	start := time.Now()
	_, _ = io.WriteString(conn, "GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
	// Drain until proxy closes the connection (must happen in ~5s, well below 30s idleTimeout).
	_ = conn.SetReadDeadline(time.Now().Add(8 * time.Second))
	_, _ = io.Copy(io.Discard, conn)
	if elapsed := time.Since(start); elapsed > 7*time.Second {
		t.Fatalf("half-open connection took too long to drain: %v", elapsed)
	}
}

func TestGracefulShutdownWithActiveTunnel(t *testing.T) {
	echoPort, stopEcho := startEchoServer(t)
	defer stopEcho()

	addr, stopProxy := startTestProxy(t, config{defaultPort: echoPort, idleTimeout: 30 * time.Minute})

	conn, err := net.DialTimeout("tcp", addr, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()

	_, _ = io.WriteString(conn, "GET /ws HTTP/1.1\r\nHost: example.com\r\nUpgrade: websocket\r\n\r\n")
	buf := make([]byte, 512)
	if _, err := conn.Read(buf); err != nil {
		t.Fatal(err)
	}

	// Shutdown must complete within ~1.5s even while long-lived tunnel is active (not hang 90s for SIGKILL).
	start := time.Now()
	stopProxy()
	if elapsed := time.Since(start); elapsed > 3*time.Second {
		t.Fatalf("graceful shutdown hung with active tunnel: %v", elapsed)
	}
}

func startBannerServer(t *testing.T, banner string) (int, func()) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				defer conn.Close()
				// Emulate Dropbear: immediately emit SSH banner + KEXINIT on TCP accept
				_, _ = io.WriteString(conn, banner)
				_, _ = io.Copy(conn, conn)
			}(c)
		}
	}()
	return ln.Addr().(*net.TCPAddr).Port, func() { _ = ln.Close() }
}

func TestBannerHeldUntilClientSpeaksAfter101(t *testing.T) {
	const fakeDropbearBanner = "SSH-2.0-dropbear_2025.89\r\nFAKE_KEXINIT"
	backendPort, stopBackend := startBannerServer(t, fakeDropbearBanner)
	defer stopBackend()

	addr, stopProxy := startTestProxy(t, config{defaultPort: backendPort, bannerWait: 2 * time.Second})
	defer stopProxy()

	conn, err := net.DialTimeout("tcp", addr, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()

	req := "GET /kabut HTTP/1.1\r\nHost: d2tdf98fk77bwh.cloudfront.net\r\nConnection: Upgrade\r\nUpgrade: Websocket\r\n\r\n"
	if _, err := io.WriteString(conn, req); err != nil {
		t.Fatal(err)
	}

	// Simulate 180ms mobile latency before client reads HTTP 101 response
	time.Sleep(180 * time.Millisecond)
	_ = conn.SetReadDeadline(time.Now().Add(150 * time.Millisecond))
	buf := make([]byte, 4096)
	n, err := conn.Read(buf)
	if err != nil {
		t.Fatalf("expected 101 response, got err=%v", err)
	}
	got101 := string(buf[:n])
	if !strings.Contains(got101, "101 Switching Protocols") {
		t.Fatalf("expected 101 Switching Protocols, got %q", got101)
	}
	if strings.Contains(got101, "SSH-2.0-") {
		t.Fatalf("backend SSH banner coalesced with HTTP 101 response: %q", got101)
	}

	// Ensure nothing else arrives while client hasn't started SSH yet
	_ = conn.SetReadDeadline(time.Now().Add(150 * time.Millisecond))
	if n2, err2 := conn.Read(buf); n2 > 0 || err2 == nil {
		t.Fatalf("expected backend banner to stay held before client speaks, got %q err=%v", string(buf[:n2]), err2)
	}

	// Now client sends its SSH-2.0 banner -> server banner must arrive immediately!
	start := time.Now()
	if _, err := io.WriteString(conn, "SSH-2.0-TrileadSSH2Java\r\n"); err != nil {
		t.Fatal(err)
	}
	_ = conn.SetReadDeadline(time.Now().Add(time.Second))
	var acc strings.Builder
	for !strings.Contains(acc.String(), fakeDropbearBanner) {
		m, rerr := conn.Read(buf)
		if m > 0 {
			acc.Write(buf[:m])
		}
		if rerr != nil {
			t.Fatalf("failed reading held backend banner: got %q err=%v", acc.String(), rerr)
		}
	}
	if elapsed := time.Since(start); elapsed > 500*time.Millisecond {
		t.Fatalf("held backend banner took too long after client spoke: %v", elapsed)
	}
}

func TestBannerFallbackForServerFirstClients(t *testing.T) {
	const fakeBanner = "SSH-2.0-dropbear_2025.89\r\n"
	backendPort, stopBackend := startBannerServer(t, fakeBanner)
	defer stopBackend()

	addr, stopProxy := startTestProxy(t, config{defaultPort: backendPort, bannerWait: 150 * time.Millisecond})
	defer stopProxy()

	conn, err := net.DialTimeout("tcp", addr, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()

	_, _ = io.WriteString(conn, "GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
	_ = conn.SetReadDeadline(time.Now().Add(time.Second))
	buf := make([]byte, 1024)
	n, err := conn.Read(buf)
	if err != nil || !strings.Contains(string(buf[:n]), "101 Switching Protocols") {
		t.Fatalf("expected 101 first, got %q err=%v", string(buf[:n]), err)
	}
	// Do not send any client bytes; fallback timer must release server banner around ~150ms.
	start := time.Now()
	n, err = conn.Read(buf)
	if err != nil || !strings.Contains(string(buf[:n]), fakeBanner) {
		t.Fatalf("expected fallback server banner, got %q err=%v", string(buf[:n]), err)
	}
	if elapsed := time.Since(start); elapsed < 100*time.Millisecond || elapsed > 600*time.Millisecond {
		t.Fatalf("unexpected fallback banner delay: %v", elapsed)
	}
}

func TestLoopbackSourceIPRotation(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	seenIPs := make(chan string, 16)
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			host, _, _ := net.SplitHostPort(c.RemoteAddr().String())
			seenIPs <- host
			_ = c.Close()
		}
	}()
	backendPort := ln.Addr().(*net.TCPAddr).Port

	addr, stopProxy := startTestProxy(t, config{defaultPort: backendPort, bannerWait: 50 * time.Millisecond})
	defer stopProxy()

	unique := map[string]bool{}
	for i := 0; i < 8; i++ {
		c, err := net.DialTimeout("tcp", addr, time.Second)
		if err != nil {
			t.Fatal(err)
		}
		_, _ = io.WriteString(c, "GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
		buf := make([]byte, 256)
		_ = c.SetReadDeadline(time.Now().Add(time.Second))
		_, _ = c.Read(buf)
		_ = c.Close()

		select {
		case ip := <-seenIPs:
			unique[ip] = true
		case <-time.After(time.Second):
			t.Fatal("timed out waiting for backend accept")
		}
	}
	if len(unique) < 6 {
		t.Fatalf("expected rotating loopback source IPs to avoid Dropbear MAX_UNAUTH_PER_IP=5, saw only %v", unique)
	}
}
