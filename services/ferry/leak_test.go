package ferry_test

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"go/scanner"
	"go/token"
	"io/fs"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"testing"
)

var fingerprints = []string{
	"09a7aa65f442faeef92028a434be9b90c07eff944fe6ddc8f2020ff95e69d0af",
	"4cbe19716b1aa73a67dc4b28c34391879b503259fc76852082b4dafcf0de85b2",
	"634f790aac88a39f7e3ddc446b77dc987b76b3bedfa25e87bd309bab07de3dd4",
	"6f97a8dc9b4df0aef4dff9ce7f7d13c5b90d1a4383cfd3296cc52cbab0b264f0",
	"a925617886e8799cc5be05aee17f9b70fa3e91370a471e06c21277c10804d0dc",
	"ab19e74f4e538246b88e4aee833e52c58d166809fba43d7f1bb8c5db5e699dd9",
	"ada94b62535a0c8a3768efbcc4dbec31c966691a3d16c3645c346fe41fd8a68f",
	"bc67b62314012aa6b79d8e683ab9a4d7e425a2f37cd2b057b7e527f2926c8171",
	"d2d8dbb4afb9beac63bfff6198464e42dd206381876176175b4102f8e65a3239",
	"ddcfb6172bc4083e6738ee1dad0b15d035d7c4aa72d39c43af901534b0f1dd3d",
	"e5aa9f89d67fe5b86451b55a4b7c80435d0ffb2d45dad4c72c27d30d32cf3125",
	"fe209c0056c41229b3c84ba28f31c462ef859453dea647b05f7e176b2fac367f",
}

type denySet map[[32]byte]bool

func (blocked denySet) matches(data []byte) bool {
	data = bytes.ToLower(data)
	for start := 0; start < len(data); start++ {
		for size := 1; size <= min(16, len(data)-start); size++ {
			if blocked[sha256.Sum256(data[start:start+size])] {
				return true
			}
		}
	}
	return false
}

func allowed(host string) bool {
	host = strings.ToLower(strings.TrimSuffix(host, "."))
	switch host {
	case "localhost", "127.0.0.1", "::1", "github.com", "ghcr.io", "gcr.io", "golang.org", "pkg.go.dev", "googleapis.com", "gopkg.in", "gotest.tools":
		return true
	}
	for _, suffix := range []string{"example.com", "example.org", "example.net"} {
		if host == suffix || strings.HasSuffix(host, "."+suffix) {
			return true
		}
	}
	return false
}

var address = regexp.MustCompile(`(?i)\b[a-z][a-z0-9+.-]*://[^\s"'<>` + "`" + `]+`)
var domain = regexp.MustCompile(`(?i)\b(?:[a-z0-9_-]+\.)+[a-z]{2,}\b|\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b`)
var expression = regexp.MustCompile(`\$\{\{\s*(?:github|inputs|secrets)\.[a-zA-Z0-9_-]+\s*\}\}`)

func unsafeHost(text string) bool {
	for _, literal := range address.FindAllString(text, -1) {
		parsed, err := url.Parse(literal)
		if err != nil || !allowed(parsed.Hostname()) {
			return true
		}
	}
	for _, host := range domain.FindAllString(expression.ReplaceAllString(text, ""), -1) {
		switch host {
		case "go.mod", "go.sum", "main.version":
			continue
		}
		if !allowed(host) {
			return true
		}
	}
	return false
}

func checkHosts(path string, data []byte) bool {
	if !strings.HasSuffix(path, ".go") {
		return unsafeHost(string(data))
	}
	files := token.NewFileSet()
	var lexer scanner.Scanner
	lexer.Init(files.AddFile(path, -1, len(data)), data, nil, scanner.ScanComments)
	for {
		_, kind, text := lexer.Scan()
		switch kind {
		case token.EOF:
			return false
		case token.STRING:
			literal, err := strconv.Unquote(text)
			if err != nil || unsafeHost(literal) {
				return true
			}
		case token.COMMENT:
			if unsafeHost(text) {
				return true
			}
		}
	}
}

func TestScanner(test *testing.T) {
	blocked := denySet{sha256.Sum256([]byte("sample")): true}
	if !blocked.matches([]byte("a-SAMPLE")) || blocked.matches([]byte("safe")) {
		test.Fatal("unexpected scanner result")
	}
	for _, host := range []string{"https://relay.example.com:8080", "127.0.0.1:8080", "github.com/repotea-workspace/kangumi/services/ferry"} {
		if unsafeHost(host) {
			test.Error("unexpected rejection", host)
		}
	}
	for _, host := range []string{"https://" + "unlisted", "example.com." + "invalid", "10." + "0.0.1", "https://" + "example.com@unlisted"} {
		if !unsafeHost(host) {
			test.Error("missed unlisted host")
		}
	}
}

func TestPublicTree(test *testing.T) {
	blocked := denySet{}
	for _, code := range fingerprints {
		raw, err := hex.DecodeString(code)
		if err != nil || len(raw) != sha256.Size {
			test.Fatal("invalid fingerprint")
		}
		blocked[[32]byte(raw)] = true
	}
	err := filepath.WalkDir(".", func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if path == ".git" || path == ".worktrees" {
			if entry.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		if blocked.matches([]byte(path)) {
			test.Fatal("restricted filename")
		}
		if entry.IsDir() {
			return nil
		}
		if entry.Type()&fs.ModeSymlink != 0 {
			target, err := os.Readlink(path)
			if blocked.matches([]byte(target)) || unsafeHost(target) {
				test.Error("restricted link", path)
			}
			return err
		}
		data, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		if blocked.matches(data) {
			test.Error("restricted identifier in", path)
		}
		if checkHosts(path, data) {
			test.Error("unlisted host in", path)
		}
		return nil
	})
	if err != nil {
		test.Fatal(err)
	}
}
