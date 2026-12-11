package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

const (
	store      = "/state"
	stateFile  = store + "/renewal.json"
	reloadFile = store + "/reload.request"
	defaultCA  = "https://acme-v02.api.letsencrypt.org/directory"
)

type schedule struct {
	Domain      string    `json:"domain"`
	Fingerprint string    `json:"verified_sha256,omitempty"`
	Expires     time.Time `json:"expires_at,omitzero"`
	Renew       time.Time `json:"renew_at,omitzero"`
	Retry       time.Time `json:"retry_at,omitzero"`
	Failures    int       `json:"failures"`
	Critical    bool      `json:"critical"`
}

func readSchedule(domain string) (schedule, error) {
	var s schedule
	data, err := os.ReadFile(stateFile)
	if errors.Is(err, os.ErrNotExist) {
		return schedule{Domain: domain}, nil
	}
	if err != nil {
		return s, err
	}
	if err := json.Unmarshal(data, &s); err != nil || s.Domain != domain || s.Failures < 0 {
		log.Print("saved schedule unavailable; reconstructing from the installed certificate")
		return schedule{Domain: domain}, nil
	}
	return s, nil
}

func writeAtomic(path string, data []byte) error {
	dir := filepath.Dir(path)
	f, err := os.CreateTemp(dir, ".renew-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	_, err = f.Write(data)
	if err == nil {
		err = f.Sync()
	}
	closeErr := f.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	if err = os.Rename(f.Name(), path); err != nil {
		return err
	}
	d, err := os.Open(dir)
	if err != nil {
		return err
	}
	defer d.Close()
	return d.Sync()
}

func (s schedule) save() error {
	b, err := json.MarshalIndent(s, "", "  ")
	if err != nil {
		return err
	}
	return writeAtomic(stateFile, append(b, '\n'))
}

func fingerprint(cert *x509.Certificate) string { return fmt.Sprintf("%x", sha256.Sum256(cert.Raw)) }

var errBrokenPair = errors.New("incomplete issuer certificate and key")

func storedCert(domain string) (*x509.Certificate, []byte, error) {
	base := filepath.Join(store, "certificates", domain)
	chain, err := os.ReadFile(base + ".crt")
	if err != nil {
		return nil, nil, err
	}
	key, err := os.ReadFile(base + ".key")
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil, errBrokenPair
	}
	if err != nil {
		return nil, nil, err
	}
	pair, err := tls.X509KeyPair(chain, key)
	if err != nil {
		return nil, nil, fmt.Errorf("%w: %v", errBrokenPair, err)
	}
	cert, err := x509.ParseCertificate(pair.Certificate[0])
	if err != nil {
		return nil, nil, err
	}
	bundle := append(append(chain, '\n'), key...)
	return cert, bundle, cert.VerifyHostname(domain)
}

// Nginx reads the chain and key from one atomically replaced PEM. A crash
// between Lego's separate writes cannot leave nginx with a mismatched pair.
func publish(domain string, cert *x509.Certificate, bundle []byte) (bool, error) {
	intermediates := x509.NewCertPool()
	intermediates.AppendCertsFromPEM(bundle)
	if _, err := cert.Verify(x509.VerifyOptions{DNSName: domain, Intermediates: intermediates}); err != nil {
		return false, err
	}
	path := filepath.Join(store, domain+".served.pem")
	current, err := os.ReadFile(path)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return false, err
	}
	if bytes.Equal(current, bundle) {
		return false, nil
	}
	return true, writeAtomic(path, bundle)
}

func localMatch(domain string, cert *x509.Certificate) bool {
	d := net.Dialer{Timeout: 3 * time.Second}
	c, err := tls.DialWithDialer(&d, "tcp", "files-tls:443", &tls.Config{ServerName: domain})
	if err != nil {
		return false
	}
	defer c.Close()
	return bytes.Equal(c.ConnectionState().PeerCertificates[0].Raw, cert.Raw)
}

func publiclyServed(domain string, cert *x509.Certificate) error {
	req, err := http.NewRequest(http.MethodGet, "https://"+domain+"/api/files/list", nil)
	if err != nil {
		return err
	}
	// Always check the certificate from a fresh TLS handshake after a reload.
	req.Close = true
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.TLS == nil || !bytes.Equal(resp.TLS.PeerCertificates[0].Raw, cert.Raw) {
		return fmt.Errorf("public endpoint serves a different certificate")
	}
	var reply struct{ Error string }
	if resp.StatusCode != http.StatusForbidden {
		return fmt.Errorf("file API returned %s", resp.Status)
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 4096)).Decode(&reply); err != nil {
		return err
	}
	if reply.Error != "Valid wallet address required" {
		return fmt.Errorf("unexpected unauthenticated file API response")
	}
	return nil
}

func activate(ctx context.Context, domain string, cert *x509.Certificate, bundle []byte) error {
	changed, err := publish(domain, cert, bundle)
	if err != nil {
		return err
	}
	if changed || !localMatch(domain, cert) {
		if err := writeAtomic(reloadFile, []byte(fingerprint(cert)+"\n")); err != nil {
			return err
		}
		end := time.Now().Add(20 * time.Second)
		for !localMatch(domain, cert) {
			if time.Now().After(end) {
				return fmt.Errorf("nginx did not load certificate %s", fingerprint(cert))
			}
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-time.After(500 * time.Millisecond):
			}
		}
	}
	return publiclyServed(domain, cert)
}

func issue(ctx context.Context, domain, ca string, force bool) error {
	ctx, cancel := context.WithTimeout(ctx, 5*time.Minute)
	defer cancel()
	args := []string{
		"run", "--server", ca, "--path", store, "--account-id", "axonos-files",
		"--accept-tos", "--tls", "--tls.address", ":10443", "--domains", domain,
	}
	if force {
		args = append(args, "--renew-force", "--no-random-sleep")
	}
	cmd := exec.CommandContext(ctx, "/lego", args...)
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	return cmd.Run()
}

// A different leaf on disk may be from an interrupted deployment. Activate it
// before requesting another certificate. An unreachable app must not stall a
// due renewal of the known certificate.
func (s *schedule) reconcile(ctx context.Context, ca string) error {
	cert, bundle, err := storedCert(s.Domain)
	missing := errors.Is(err, os.ErrNotExist)
	broken := errors.Is(err, errBrokenPair)
	if err != nil && !missing && !broken {
		return err
	}
	var old string
	if cert != nil {
		old = fingerprint(cert)
		if s.Expires.IsZero() {
			s.Expires = cert.NotAfter
		}
	}
	due := old != "" && old == s.Fingerprint && !s.Renew.IsZero() && !time.Now().Before(s.Renew)
	if missing || broken || due || !time.Now().Before(cert.NotAfter) {
		log.Printf("requesting certificate for %s", s.Domain)
		if err := issue(ctx, s.Domain, ca, !missing); err != nil {
			return err
		}
		cert, bundle, err = storedCert(s.Domain)
		if err != nil {
			return err
		}
		if old == fingerprint(cert) {
			return fmt.Errorf("issuer returned without replacing the due certificate")
		}
	}
	if err := activate(ctx, s.Domain, cert, bundle); err != nil {
		return err
	}
	fp := fingerprint(cert)
	if s.Fingerprint != fp || s.Renew.IsZero() {
		s.Renew = renewalTime(ca, cert)
	}
	s.Fingerprint, s.Expires = fp, cert.NotAfter
	s.Retry, s.Failures = time.Time{}, 0
	if time.Now().Before(cert.NotAfter.Add(-24 * time.Hour)) {
		s.Critical = false
	} else {
		s.alarm(time.Now())
	}
	log.Printf("verified %s file API and certificate sha256=%s expires=%s renewal=%s", s.Domain, fp, s.Expires.Format(time.RFC3339), s.Renew.Format(time.RFC3339))
	return nil
}

func (s schedule) deadline() time.Time {
	next := s.Renew
	if !s.Retry.IsZero() {
		next = s.Retry
	}
	alarm := s.Expires.Add(-24 * time.Hour)
	if !s.Critical && !s.Expires.IsZero() && alarm.Before(next) {
		return alarm
	}
	return next
}

func (s *schedule) alarm(now time.Time) bool {
	if s.Critical || s.Expires.IsZero() || now.Before(s.Expires.Add(-24*time.Hour)) {
		return false
	}
	s.Critical = true
	log.Printf("CRITICAL: %s public certificate renewal is unconfirmed, known expiry %s", s.Domain, s.Expires.Format(time.RFC3339))
	return true
}

func run(ctx context.Context, domain, ca string) error {
	lock, err := os.OpenFile(store+"/timer.lock", os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return err
	}
	defer lock.Close()
	if err = syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		return fmt.Errorf("renewal timer lock: %w", err)
	}
	s, err := readSchedule(domain)
	if err != nil {
		return err
	}
	for ctx.Err() == nil {
		now := time.Now().UTC()
		if s.alarm(now) {
			if err := s.save(); err != nil {
				return err
			}
		}
		if !s.Retry.After(now) {
			if err := s.reconcile(ctx, ca); err != nil {
				if ctx.Err() != nil {
					return nil
				}
				s.Failures++
				s.Retry = time.Now().UTC().Add(retryDelay(s.Failures))
				s.alarm(time.Now().UTC())
				log.Printf("renewal check failed: %v; retry=%s", err, s.Retry.Format(time.RFC3339))
			}
			if err := s.save(); err != nil {
				return err
			}
		}
		timer := time.NewTimer(time.Until(s.deadline()))
		select {
		case <-ctx.Done():
			timer.Stop()
			return nil
		case <-timer.C:
		}
	}
	return nil
}

func main() {
	log.SetFlags(log.LstdFlags | log.LUTC)
	domain := os.Getenv("FILES_TLS_SERVER_NAME")
	if domain == "" || strings.ContainsAny(domain, "/:\\") || domain == "." || domain == ".." {
		log.Fatal("invalid FILES_TLS_SERVER_NAME")
	}
	if len(os.Args) == 2 && os.Args[1] == "health" {
		s, err := readSchedule(domain)
		if err != nil || s.Fingerprint == "" || s.Critical || s.Failures >= 2 || !time.Now().Before(s.Expires.Add(-24*time.Hour)) {
			os.Exit(1)
		}
		return
	}
	ca := os.Getenv("LEGO_SERVER")
	if ca == "" {
		ca = defaultCA
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	if err := run(ctx, domain, ca); err != nil {
		log.Fatal(err)
	}
}
