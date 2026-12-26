package storage

import (
	"net/url"
	"testing"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials"
)

func TestSinglePutBoundary(test *testing.T) {
	config := aws.Config{Region: "us-east-1", Credentials: credentials.NewStaticCredentialsProvider("access", "secret", "")}
	store := New(config, "bucket", "https://storage.example.com", "https://upload.example.com", true)
	for _, size := range []int64{0, 1, 64 << 20} {
		_, upload, err := store.Plan(test.Context(), "key", size)
		if err != nil {
			test.Fatal(err)
		}
		if len(upload.URLs) != 1 {
			test.Fatal("expected single PUT")
		}
		signed, err := url.Parse(upload.URLs[0])
		if err != nil || signed.Host != "upload.example.com" || signed.Query().Get("X-Amz-Expires") != "900" || signed.Query().Has("uploadId") {
			test.Fatal("incorrect signing endpoint or expiry")
		}
	}
}
