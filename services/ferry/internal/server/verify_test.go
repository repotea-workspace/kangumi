package server

import (
	"crypto/sha256"
	"fmt"
	"io"
	"strings"
	"testing"
)

func TestVerify(test *testing.T) {
	for _, data := range []string{"valid", "wrong", "shortened", ""} {
		stream := verified{io.NopCloser(strings.NewReader(data)), sha256.New(), 5, fmt.Sprintf("%x", sha256.Sum256([]byte("valid")))}
		_, err := io.ReadAll(&stream)
		if (err == nil) != (data == "valid") {
			test.Errorf("input %q: %v", data, err)
		}
	}
}
