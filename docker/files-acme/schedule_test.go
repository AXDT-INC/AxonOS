package main

import (
	"crypto/x509"
	"fmt"
	"math/big"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestRenewalID(t *testing.T) {
	cert := &x509.Certificate{AuthorityKeyId: []byte{1}, SerialNumber: big.NewInt(128)}
	if got := renewalID(cert); got != "AQ.AIA" {
		t.Fatal(got)
	}
}

func TestRenewalWindowAndFallback(t *testing.T) {
	start := time.Now().UTC().Truncate(time.Second)
	cert := &x509.Certificate{NotBefore: start, NotAfter: start.Add(90 * 24 * time.Hour), SerialNumber: big.NewInt(1), AuthorityKeyId: []byte{1}}
	window := start.Add(64 * 24 * time.Hour)
	mux := http.NewServeMux()
	server := httptest.NewTLSServer(mux)
	defer server.Close()
	old := client
	client = server.Client()
	defer func() { client = old }()
	mux.HandleFunc("/dir", func(w http.ResponseWriter, r *http.Request) { fmt.Fprintf(w, `{"renewalInfo":"%s/ari"}`, server.URL) })
	mux.HandleFunc("/ari/AQ.AQ", func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprintf(w, `{"suggestedWindow":{"start":"%s","end":"%s"}}`, window.Format(time.RFC3339), window.Add(time.Hour).Format(time.RFC3339))
	})
	got := renewalTime(server.URL+"/dir", cert)
	if got.Before(window) || !got.Before(window.Add(time.Hour)) {
		t.Fatal(got)
	}
	if got := renewalTime(server.URL+"/missing", cert); !got.Equal(start.Add(60 * 24 * time.Hour)) {
		t.Fatal(got)
	}
}

func TestRetryAndAlarmDeadlines(t *testing.T) {
	now := time.Now().UTC()
	s := schedule{Renew: now.Add(-time.Hour), Retry: now.Add(12 * time.Hour), Expires: now.Add(26 * time.Hour)}
	if !s.deadline().Equal(now.Add(2 * time.Hour)) {
		t.Fatal(s.deadline())
	}
	if s.alarm(now) || !s.alarm(now.Add(2*time.Hour)) || s.alarm(now.Add(3*time.Hour)) {
		t.Fatal("24-hour alarm must fire once")
	}
	if !s.deadline().Equal(s.Retry) {
		t.Fatal("alarm bypassed the issuer backoff")
	}
	if retryDelay(1) != time.Minute || retryDelay(50) != 24*time.Hour {
		t.Fatal("unbounded retry")
	}
}
