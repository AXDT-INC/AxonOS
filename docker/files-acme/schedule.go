package main

import (
	"crypto/rand"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"math/big"
	"net/http"
	"strings"
	"time"
)

var client = &http.Client{
	Timeout:       12 * time.Second,
	CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
}

func getJSON(url string, dst any) error {
	resp, err := client.Get(url)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("GET %s: %s", url, resp.Status)
	}
	return json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(dst)
}

// RFC 9773 uses the contents of a positive DER INTEGER, including its sign byte.
func renewalID(cert *x509.Certificate) string {
	serial := cert.SerialNumber.Bytes()
	if len(serial) > 0 && serial[0]&0x80 != 0 {
		serial = append([]byte{0}, serial...)
	}
	enc := base64.RawURLEncoding
	return enc.EncodeToString(cert.AuthorityKeyId) + "." + enc.EncodeToString(serial)
}

func suggestedRenewal(directory string, cert *x509.Certificate) (time.Time, error) {
	var acme struct{ RenewalInfo string }
	if err := getJSON(directory, &acme); err != nil {
		return time.Time{}, err
	}
	if !strings.HasPrefix(acme.RenewalInfo, "https://") {
		return time.Time{}, fmt.Errorf("no HTTPS renewalInfo endpoint")
	}
	var info struct {
		SuggestedWindow struct{ Start, End time.Time }
	}
	if err := getJSON(strings.TrimRight(acme.RenewalInfo, "/")+"/"+renewalID(cert), &info); err != nil {
		return time.Time{}, err
	}
	w := info.SuggestedWindow
	if w.Start.IsZero() || !w.End.After(w.Start) || !w.Start.Before(cert.NotAfter) {
		return time.Time{}, fmt.Errorf("invalid suggested window")
	}
	offset, err := rand.Int(rand.Reader, big.NewInt(int64(w.End.Sub(w.Start))))
	if err != nil {
		return time.Time{}, err
	}
	return w.Start.Add(time.Duration(offset.Int64())), nil
}

func renewalTime(directory string, cert *x509.Certificate) time.Time {
	life := cert.NotAfter.Sub(cert.NotBefore)
	margin := life / 3
	if life < 10*24*time.Hour {
		margin = life / 2
	}
	fallback := cert.NotAfter.Add(-margin)
	date, err := suggestedRenewal(directory, cert)
	if err != nil {
		log.Printf("renewal window unavailable, using certificate lifetime: %v", err)
		return fallback
	}
	if date.After(cert.NotAfter.Add(-min(24*time.Hour, margin))) {
		return fallback
	}
	return date.UTC()
}

func retryDelay(failures int) time.Duration {
	delays := [...]time.Duration{time.Minute, 10 * time.Minute, time.Hour, 6 * time.Hour, 24 * time.Hour}
	return delays[min(failures-1, len(delays)-1)]
}
