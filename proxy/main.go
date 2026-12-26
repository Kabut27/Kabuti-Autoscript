package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha1"
	"encoding/base64"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

const (
	appName          = "Kabuti Proxy"
	appVersion       = "1.1.0"
	backendHeader    = "x-kabuti-backend-port"
	websocketGUID    = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
	defaultRelaySize = 32 * 1024
)

type config struct {
	host           string
	ports          []int
	defaultPort    int
	allowedPorts   map[int]bool
	maxConns       int64
	maxHeaderBytes int
	headerTimeout  time.Duration
	partialTimeout time.Duration
	dialTimeout    time.Duration
	bannerWait     time.Duration
	idleTimeout    time.Duration
	simple101      bool
	verbose        bool
}

type server struct {
	cfg         config
	logger      *log.Logger
	activeConns atomic.Int64
	totalConns  atomic.Uint64
	rejected    atomic.Uint64
	dialSeq     atomic.Uint64
	bufPool     sync.Pool
	wg          sync.WaitGroup
	mu          sync.Mutex
	conns       map[net.Conn]struct{}
}

type portList []string

func (p *portList) String() string { return strings.Join(*p, ",") }
func (p *portList) Set(v string) error {
	*p = append(*p, v)
	return nil
}

func parsePorts(raw []string) ([]int, error) {
	seen := map[int]bool{}
	var out []int
	for _, item := range raw {
		for _, tok := range strings.FieldsFunc(item, func(r rune) bool {
			return r == ',' || r == ' ' || r == '\t'
		}) {
			n, err := strconv.Atoi(strings.TrimSpace(tok))
			if err != nil || n < 1 || n > 65535 {
				return nil, fmt.Errorf("invalid port %q (must be 1-65535)", tok)
			}
			if !seen[n] {
				seen[n] = true
				out = append(out, n)
			}
		}
	}
	return out, nil
}

func parseConfig(args []string) (config, bool, error) {
	fs := flag.NewFlagSet("kabutiproxy", flag.ContinueOnError)
	fs.SetOutput(io.Discard)

	var pFlags portList
	host := fs.String("host", "::", "Host/address to bind (default :: dual-stack with IPv4 fallback)")
	fs.Var(&pFlags, "p", "Port(s) to listen on (comma or space separated)")
	fs.Var(&pFlags, "ports", "Port(s) to listen on (comma or space separated)")
	defaultPort := fs.Int("default-port", 22, "Default loopback upstream port when header is omitted")
	allowedRaw := fs.String("allowed-ports", "", "Optional comma-separated allowlist of loopback upstream ports")
	maxConns := fs.Int64("max-conns", 4096, "Maximum concurrent client connections")
	maxHeader := fs.Int("max-header-bytes", 16384, "Maximum HTTP upgrade header size in bytes")
	headerTO := fs.Duration("header-timeout", 10*time.Second, "Timeout for reading initial HTTP upgrade headers")
	partialTO := fs.Duration("partial-timeout", 1*time.Second, "Wait before accepting incomplete/split payloads without blank line")
	dialTO := fs.Duration("dial-timeout", 5*time.Second, "Timeout for connecting to loopback backend")
	bannerWait := fs.Duration("banner-wait", 2*time.Second, "Max wait for first client byte after 101 before forwarding backend banner (0 disables)")
	idleTO := fs.Duration("idle-timeout", 30*time.Minute, "Idle timeout per tunnel direction (0 disables)")
	simple101 := fs.Bool("simple-101", false, "Always reply plain HTTP/1.1 101 Switching Protocols without WebSocket accept header")
	verbose := fs.Bool("verbose", false, "Enable per-connection debug logging")
	showVer := fs.Bool("version", false, "Print version and exit")
	showVerShort := fs.Bool("V", false, "Print version and exit")
	showHelp := fs.Bool("help", false, "Print help and exit")
	showHelpShort := fs.Bool("h", false, "Print help and exit")

	if err := fs.Parse(args); err != nil {
		return config{}, false, err
	}
	if *showHelp || *showHelpShort {
		printUsage()
		return config{}, true, nil
	}
	if *showVer || *showVerShort {
		fmt.Printf("%s %s\n", appName, appVersion)
		return config{}, true, nil
	}

	rawPorts := append([]string{}, pFlags...)
	rawPorts = append(rawPorts, fs.Args()...)
	if len(rawPorts) == 0 {
		rawPorts = []string{"8080"}
	}
	ports, err := parsePorts(rawPorts)
	if err != nil {
		return config{}, false, err
	}
	if *defaultPort < 1 || *defaultPort > 65535 {
		return config{}, false, fmt.Errorf("invalid --default-port %d", *defaultPort)
	}
	if *maxConns < 1 {
		return config{}, false, errors.New("--max-conns must be >= 1")
	}
	if *maxHeader < 256 || *maxHeader > 65536 {
		return config{}, false, errors.New("--max-header-bytes must be between 256 and 65536")
	}

	var allowed map[int]bool
	if strings.TrimSpace(*allowedRaw) != "" {
		list, err := parsePorts([]string{*allowedRaw})
		if err != nil {
			return config{}, false, fmt.Errorf("invalid --allowed-ports: %w", err)
		}
		allowed = make(map[int]bool, len(list))
		for _, p := range list {
			allowed[p] = true
		}
	}

	return config{
		host:           *host,
		ports:          ports,
		defaultPort:    *defaultPort,
		allowedPorts:   allowed,
		maxConns:       *maxConns,
		maxHeaderBytes: *maxHeader,
		headerTimeout:  *headerTO,
		partialTimeout: *partialTO,
		dialTimeout:    *dialTO,
		bannerWait:     *bannerWait,
		idleTimeout:    *idleTO,
		simple101:      *simple101,
		verbose:        *verbose,
	}, false, nil
}

func printUsage() {
	fmt.Printf("%s v%s - High-performance async TCP/WebSocket SSH tunnel proxy\n\n", appName, appVersion)
	fmt.Println("Usage: kabutiproxy [OPTIONS] [PORTS...]")
	fmt.Println("\nOptions:")
	fmt.Println("  -p, --ports <PORTS>         Comma/space-separated ports to listen on (default: 8080)")
	fmt.Println("      --host <HOST>           Bind address (default: :: dual-stack)")
	fmt.Println("      --default-port <PORT>   Default loopback backend port (default: 22)")
	fmt.Println("      --allowed-ports <LIST>  Optional comma-separated upstream port allowlist")
	fmt.Println("      --max-conns <N>         Maximum concurrent connections (default: 4096)")
	fmt.Println("      --max-header-bytes <N>  Max HTTP header bytes (default: 16384)")
	fmt.Println("      --header-timeout <DUR>  Initial header read timeout (default: 10s)")
	fmt.Println("      --partial-timeout <DUR> Split/incomplete payload fallback wait (default: 1s)")
	fmt.Println("      --dial-timeout <DUR>    Backend TCP dial timeout (default: 5s)")
	fmt.Println("      --banner-wait <DUR>     Hold backend banner until client speaks after 101 (default: 2s)")
	fmt.Println("      --idle-timeout <DUR>    Tunnel idle timeout (default: 30m)")
	fmt.Println("      --simple-101            Reply plain 101 even when Sec-WebSocket-Key is sent")
	fmt.Println("      --verbose               Log individual connections")
	fmt.Println("  -V, --version               Print version")
	fmt.Println("  -h, --help                  Print help")
	fmt.Printf("\nCustom backend port header: %s (loopback 127.0.0.1 only)\n", backendHeader)
}

func newServer(cfg config, logger *log.Logger) *server {
	if logger == nil {
		logger = log.New(os.Stdout, "[kabutiproxy] ", log.LstdFlags)
	}
	return &server{
		cfg:    cfg,
		logger: logger,
		conns:  make(map[net.Conn]struct{}),
		bufPool: sync.Pool{
			New: func() any {
				b := make([]byte, defaultRelaySize)
				return &b
			},
		},
	}
}

func (s *server) trackConn(c net.Conn, add bool) {
	s.mu.Lock()
	if add {
		s.conns[c] = struct{}{}
	} else {
		delete(s.conns, c)
	}
	s.mu.Unlock()
}

func (s *server) closeAllConns() {
	s.mu.Lock()
	list := make([]net.Conn, 0, len(s.conns))
	for c := range s.conns {
		list = append(list, c)
	}
	s.mu.Unlock()
	for _, c := range list {
		_ = c.Close()
	}
}

func writeHTTPResponse(conn net.Conn, status, body string, extraHeaders ...string) {
	var buf strings.Builder
	buf.WriteString("HTTP/1.1 ")
	buf.WriteString(status)
	buf.WriteString("\r\n")
	for _, h := range extraHeaders {
		buf.WriteString(h)
		buf.WriteString("\r\n")
	}
	if body != "" {
		fmt.Fprintf(&buf, "Content-Length: %d\r\n", len(body))
	}
	buf.WriteString("\r\n")
	if body != "" {
		buf.WriteString(body)
	}
	_, _ = io.WriteString(conn, buf.String())
}

func computeWebSocketAccept(key string) string {
	sum := sha1.Sum([]byte(strings.TrimSpace(key) + websocketGUID))
	return base64.StdEncoding.EncodeToString(sum[:])
}

func readHTTPHead(conn net.Conn, r *bufio.Reader, maxBytes int, headerTO, partialTO time.Duration) ([]byte, error) {
	var out bytes.Buffer
	deadline := time.Now().Add(headerTO)
	for {
		if out.Len() > 0 && partialTO > 0 {
			next := time.Now().Add(partialTO)
			if headerTO > 0 && next.After(deadline) {
				next = deadline
			}
			_ = conn.SetReadDeadline(next)
		} else if headerTO > 0 {
			_ = conn.SetReadDeadline(deadline)
		}
		line, err := r.ReadSlice('\n')
		if errors.Is(err, bufio.ErrBufferFull) {
			return nil, errors.New("header line too long")
		}
		if err != nil {
			// Accept split/incomplete HTTP Injector payloads lacking trailing CRLFCRLF
			if ne, ok := err.(net.Error); ok && ne.Timeout() && (out.Len() > 0 || len(line) > 0) {
				if len(line) > 0 {
					if out.Len()+len(line) > maxBytes {
						return nil, errors.New("header too large")
					}
					out.Write(line)
				}
				return out.Bytes(), nil
			}
			return nil, err
		}
		if out.Len()+len(line) > maxBytes {
			return nil, errors.New("header too large")
		}
		out.Write(line)
		if bytes.Equal(line, []byte("\r\n")) || bytes.Equal(line, []byte("\n")) {
			return out.Bytes(), nil
		}
	}
}

func parseRequestHead(raw []byte) (method, path string, headers map[string]string, ok bool) {
	lines := strings.Split(strings.ReplaceAll(string(raw), "\r\n", "\n"), "\n")
	if len(lines) == 0 {
		return "", "", nil, false
	}
	parts := strings.Fields(lines[0])
	if len(parts) < 2 {
		return "", "", nil, false
	}
	headers = make(map[string]string, len(lines))
	for _, l := range lines[1:] {
		if l == "" {
			break
		}
		idx := strings.IndexByte(l, ':')
		if idx <= 0 {
			continue
		}
		headers[strings.ToLower(strings.TrimSpace(l[:idx]))] = strings.TrimSpace(l[idx+1:])
	}
	return parts[0], parts[1], headers, true
}

func tuneTCP(conn net.Conn) {
	if tc, ok := conn.(*net.TCPConn); ok {
		_ = tc.SetNoDelay(true)
		_ = tc.SetKeepAlive(true)
		_ = tc.SetKeepAlivePeriod(20 * time.Second)
	}
}

func (s *server) dialUpstream(port int) (net.Conn, error) {
	// Strict loopback-only upstream prevents SSRF to external networks.
	upstreamAddr := net.JoinHostPort("127.0.0.1", strconv.Itoa(port))
	// Rotate loopback source IP across 127.0.1.1..127.0.254.254 (64,516 distinct IPs)
	// so Dropbear's compile-time MAX_UNAUTH_PER_IP=5 and OpenSSH PerSourcePenalties
	// never throttle concurrent WebSocket/CloudFront handshakes behind 127.0.0.1.
	seq := s.dialSeq.Add(1)
	b3 := byte(1 + ((seq / 254) % 254))
	b4 := byte(1 + (seq % 254))
	d := net.Dialer{
		Timeout:   s.cfg.dialTimeout,
		LocalAddr: &net.TCPAddr{IP: net.IPv4(127, 0, b3, b4), Port: 0},
	}
	conn, err := d.Dial("tcp4", upstreamAddr)
	if err == nil || errors.Is(err, syscall.ECONNREFUSED) {
		return conn, err
	}
	// Graceful fallback to default 127.0.0.1 on non-Linux or restricted containers.
	return net.DialTimeout("tcp", upstreamAddr, s.cfg.dialTimeout)
}

func (s *server) resolveBackendPort(headers map[string]string) (int, int, string) {
	port := s.cfg.defaultPort
	if v, exists := headers[backendHeader]; exists && v != "" {
		n, err := strconv.Atoi(strings.TrimSpace(v))
		if err != nil || n < 1 || n > 65535 {
			return 0, http.StatusBadRequest, "Invalid backend port header"
		}
		port = n
	}
	if len(s.cfg.allowedPorts) > 0 && !s.cfg.allowedPorts[port] {
		return 0, http.StatusForbidden, "Backend port not allowed"
	}
	return port, 0, ""
}

func (s *server) handleConn(client net.Conn) {
	defer s.wg.Done()
	defer client.Close()
	s.trackConn(client, true)
	defer s.trackConn(client, false)

	if cur := s.activeConns.Add(1); cur > s.cfg.maxConns {
		s.activeConns.Add(-1)
		s.rejected.Add(1)
		_ = client.SetWriteDeadline(time.Now().Add(2 * time.Second))
		writeHTTPResponse(client, "503 Service Unavailable", "Too many connections\n", "Connection: close")
		return
	}
	defer s.activeConns.Add(-1)
	s.totalConns.Add(1)
	tuneTCP(client)

	if s.cfg.headerTimeout > 0 {
		_ = client.SetReadDeadline(time.Now().Add(s.cfg.headerTimeout))
	}
	readerSize := s.cfg.maxHeaderBytes
	if readerSize < 4096 {
		readerSize = 4096
	}
	reader := bufio.NewReaderSize(client, readerSize)
	rawHead, err := readHTTPHead(client, reader, s.cfg.maxHeaderBytes, s.cfg.headerTimeout, s.cfg.partialTimeout)
	if err != nil {
		if strings.Contains(err.Error(), "too large") || strings.Contains(err.Error(), "too long") {
			_ = client.SetWriteDeadline(time.Now().Add(2 * time.Second))
			writeHTTPResponse(client, "431 Request Header Fields Too Large", "Header too large\n", "Connection: close")
		}
		return
	}
	_ = client.SetReadDeadline(time.Time{})

	method, path, headers, ok := parseRequestHead(rawHead)
	if !ok {
		writeHTTPResponse(client, "400 Bad Request", "Malformed request\n", "Connection: close")
		return
	}

	// Lightweight health endpoint for monitoring (never triggers backend dial)
	if method == http.MethodGet && path == "/healthz" && headers[backendHeader] == "" && !strings.EqualFold(headers["upgrade"], "websocket") {
		payload, _ := json.Marshal(map[string]any{
			"status":       "ok",
			"name":         appName,
			"version":      appVersion,
			"active_conns": s.activeConns.Load(),
			"total_conns":  s.totalConns.Load(),
			"rejected":     s.rejected.Load(),
		})
		writeHTTPResponse(client, "200 OK", string(payload), "Content-Type: application/json", "Connection: close")
		return
	}

	targetPort, code, msg := s.resolveBackendPort(headers)
	if code != 0 {
		statusText := fmt.Sprintf("%d %s", code, http.StatusText(code))
		writeHTTPResponse(client, statusText, msg+"\n", "Connection: close")
		return
	}

	// Strict loopback-only upstream prevents SSRF to external networks
	upstreamAddr := net.JoinHostPort("127.0.0.1", strconv.Itoa(targetPort))
	upstream, err := s.dialUpstream(targetPort)
	if err != nil {
		if s.cfg.verbose {
			s.logger.Printf("dial failed client=%s upstream=%s err=%v", client.RemoteAddr(), upstreamAddr, err)
		}
		writeHTTPResponse(client, "502 Bad Gateway", "Upstream unavailable\n", "Connection: close")
		return
	}
	defer upstream.Close()
	tuneTCP(upstream)

	if s.cfg.headerTimeout > 0 {
		_ = client.SetWriteDeadline(time.Now().Add(s.cfg.headerTimeout))
	}
	isUpgrade := headers["upgrade"] != "" || strings.Contains(strings.ToLower(headers["connection"]), "upgrade")
	if !s.cfg.simple101 && isUpgrade {
		respHeaders := []string{
			"Upgrade: websocket",
			"Connection: Upgrade",
		}
		if wsKey := headers["sec-websocket-key"]; wsKey != "" {
			respHeaders = append(respHeaders, "Sec-WebSocket-Accept: "+computeWebSocketAccept(wsKey))
		}
		writeHTTPResponse(client, "101 Switching Protocols", "", respHeaders...)
	} else {
		writeHTTPResponse(client, "101 Switching Protocols", "")
	}
	_ = client.SetWriteDeadline(time.Time{})

	if s.cfg.verbose {
		s.logger.Printf("tunnel open client=%s upstream=%s active=%d", client.RemoteAddr(), upstreamAddr, s.activeConns.Load())
	}

	s.relay(client, reader, upstream)
}

func (s *server) relay(client net.Conn, clientReader io.Reader, upstream net.Conn) {
	done := make(chan struct{}, 2)
	clientReady := make(chan struct{})
	var readyOnce sync.Once
	markReady := func() {
		readyOnce.Do(func() { close(clientReady) })
	}

	// Hold upstream->client forwarding until the client sends its first post-101
	// tunnel byte (e.g. "SSH-2.0-...") or bannerWait elapses. This prevents
	// Dropbear/OpenSSH's immediate SSH banner + KEXINIT from coalescing with the
	// HTTP 101 response over high-latency mobile/CDN links (which causes Android
	// HTTP Custom/Injector payload proxies to swallow the server banner and hit kexTimeout).
	var bannerTimer *time.Timer
	if s.cfg.bannerWait > 0 {
		bannerTimer = time.AfterFunc(s.cfg.bannerWait, markReady)
		defer bannerTimer.Stop()
	} else {
		markReady()
	}

	// Bound how long an upgraded socket can sit with zero post-101 client bytes
	// so scanners/aborted retries do not hold backend unauth slots for 30 minutes.
	preDataTimeout := s.cfg.idleTimeout
	if preDataTimeout > 30*time.Second {
		preDataTimeout = 30 * time.Second
	}

	var clientActive atomic.Bool

	// Client -> Upstream
	go func() {
		defer func() {
			markReady()
			if tc, ok := upstream.(*net.TCPConn); ok {
				_ = tc.CloseWrite()
			}
			done <- struct{}{}
		}()
		bufPtr := s.bufPool.Get().(*[]byte)
		defer s.bufPool.Put(bufPtr)
		buf := *bufPtr
		for {
			if !clientActive.Load() {
				if preDataTimeout > 0 {
					_ = client.SetReadDeadline(time.Now().Add(preDataTimeout))
				}
			} else if s.cfg.idleTimeout > 0 {
				_ = client.SetReadDeadline(time.Now().Add(s.cfg.idleTimeout))
			}
			n, rerr := clientReader.Read(buf)
			if n > 0 {
				clientActive.Store(true)
				if s.cfg.idleTimeout > 0 {
					now := time.Now()
					_ = upstream.SetWriteDeadline(now.Add(s.cfg.idleTimeout))
					_ = upstream.SetReadDeadline(now.Add(s.cfg.idleTimeout))
				}
				if _, werr := upstream.Write(buf[:n]); werr != nil {
					_ = client.Close()
					return
				}
				markReady()
			}
			if rerr != nil {
				return
			}
		}
	}()

	// Upstream -> Client
	go func() {
		defer func() {
			if tc, ok := client.(*net.TCPConn); ok {
				_ = tc.CloseWrite()
			}
			done <- struct{}{}
		}()
		<-clientReady
		bufPtr := s.bufPool.Get().(*[]byte)
		defer s.bufPool.Put(bufPtr)
		buf := *bufPtr
		for {
			if s.cfg.idleTimeout > 0 {
				_ = upstream.SetReadDeadline(time.Now().Add(s.cfg.idleTimeout))
			}
			n, rerr := upstream.Read(buf)
			if n > 0 {
				if s.cfg.idleTimeout > 0 {
					now := time.Now()
					_ = client.SetWriteDeadline(now.Add(s.cfg.idleTimeout))
					if clientActive.Load() {
						_ = client.SetReadDeadline(now.Add(s.cfg.idleTimeout))
					}
				}
				if _, werr := client.Write(buf[:n]); werr != nil {
					_ = upstream.Close()
					return
				}
			}
			if rerr != nil {
				return
			}
		}
	}()

	<-done
	drainTimer := time.AfterFunc(3*time.Second, func() {
		_ = client.Close()
		_ = upstream.Close()
	})
	<-done
	drainTimer.Stop()
}

func listenPort(host string, port int) (net.Listener, error) {
	addr := net.JoinHostPort(host, strconv.Itoa(port))
	ln, err := net.Listen("tcp", addr)
	if err != nil && host == "::" {
		// Graceful fallback when IPv6 is disabled in kernel
		return net.Listen("tcp4", net.JoinHostPort("0.0.0.0", strconv.Itoa(port)))
	}
	return ln, err
}

func (s *server) serve(ctx context.Context, listeners []net.Listener) {
	go func() {
		<-ctx.Done()
		for _, ln := range listeners {
			_ = ln.Close()
		}
	}()

	var acceptWG sync.WaitGroup
	for _, ln := range listeners {
		acceptWG.Add(1)
		go func(l net.Listener) {
			defer acceptWG.Done()
			for {
				conn, err := l.Accept()
				if err != nil {
					if errors.Is(err, net.ErrClosed) || ctx.Err() != nil {
						return
					}
					if ne, ok := err.(net.Error); ok && ne.Timeout() {
						time.Sleep(20 * time.Millisecond)
						continue
					}
					s.logger.Printf("accept error on %s: %v", l.Addr(), err)
					return
				}
				s.wg.Add(1)
				go s.handleConn(conn)
			}
		}(ln)
	}
	acceptWG.Wait()
	wgDone := make(chan struct{})
	go func() {
		s.wg.Wait()
		close(wgDone)
	}()
	select {
	case <-wgDone:
	case <-time.After(1500 * time.Millisecond):
		s.closeAllConns()
		<-wgDone
	}
}

func main() {
	cfg, exited, err := parseConfig(os.Args[1:])
	if err != nil {
		fmt.Fprintf(os.Stderr, "Error: %v\n", err)
		os.Exit(2)
	}
	if exited {
		return
	}

	logger := log.New(os.Stdout, "[kabutiproxy] ", log.LstdFlags)
	var listeners []net.Listener
	for _, port := range cfg.ports {
		ln, err := listenPort(cfg.host, port)
		if err != nil {
			for _, open := range listeners {
				_ = open.Close()
			}
			logger.Fatalf("failed to bind %s:%d: %v", cfg.host, port, err)
		}
		listeners = append(listeners, ln)
		logger.Printf("%s v%s listening on %s (default backend 127.0.0.1:%d, header %s)",
			appName, appVersion, ln.Addr(), cfg.defaultPort, backendHeader)
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	srv := newServer(cfg, logger)
	srv.serve(ctx, listeners)
	logger.Printf("shutdown complete (total=%d rejected=%d)", srv.totalConns.Load(), srv.rejected.Load())
}
