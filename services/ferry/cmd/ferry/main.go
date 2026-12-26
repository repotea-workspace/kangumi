package main

import (
	"context"
	"flag"
	"fmt"
	"log"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/google/go-containerregistry/pkg/authn"
	"github.com/repotea-workspace/kangumi/services/ferry/internal/client"
	"github.com/repotea-workspace/kangumi/services/ferry/internal/server"
	"github.com/repotea-workspace/kangumi/services/ferry/internal/storage"
)

var version = "dev"

func required(key string) string {
	value := os.Getenv(key)
	if value == "" {
		log.Fatalf("missing %s", key)
	}
	return value
}
func main() {
	if len(os.Args) < 2 {
		log.Fatal("usage: ferry serve|sync|version")
	}
	env := os.Getenv
	switch os.Args[1] {
	case "version":
		fmt.Println(version)
	case "serve":
		config := aws.Config{Region: required("AWS_REGION"), Credentials: credentials.NewStaticCredentialsProvider(required("AWS_ACCESS_KEY_ID"), required("AWS_SECRET_ACCESS_KEY"), env("AWS_SESSION_TOKEN"))}
		store := storage.New(config, required("FERRY_S3_BUCKET"), env("FERRY_S3_INTERNAL_ENDPOINT"), env("FERRY_S3_UPLOAD_ENDPOINT"), env("FERRY_S3_PATH_STYLE") == "true")
		handler := &server.Server{Token: required("FERRY_AUTH_TOKEN"), Registry: required("FERRY_TARGET_REGISTRY"), Prefix: env("FERRY_ALLOWED_REPO_PREFIX"), Auth: &authn.Basic{Username: env("FERRY_TARGET_USERNAME"), Password: env("FERRY_TARGET_PASSWORD")}, Store: store}
		addr := env("FERRY_LISTEN")
		if addr == "" {
			addr = ":8080"
		}
		srv := http.Server{Addr: addr, Handler: handler, ReadHeaderTimeout: 10 * time.Second, ReadTimeout: time.Minute}
		log.Fatal(srv.ListenAndServe())
	case "sync":
		flags := flag.NewFlagSet("sync", flag.ExitOnError)
		source := flags.String("source", "", "source image")
		platform := flags.String("platform", "", "select an os/arch from the source index")
		skip := flags.Bool("skip-attestations", true, "omit attestation descriptors from indexes")
		user := flags.String("source-username", env("FERRY_SOURCE_USERNAME"), "registry user")
		password := flags.String("source-password", env("FERRY_SOURCE_PASSWORD"), "registry password")
		repo := flags.String("target-repo", "", "repository path")
		tags := flags.String("target-tags", "", "comma-separated tags")
		url := flags.String("relay-url", env("FERRY_RELAY_URL"), "relay URL")
		token := flags.String("relay-token", env("FERRY_AUTH_TOKEN"), "relay token")
		flags.Parse(os.Args[2:])
		if *source == "" || *repo == "" || *tags == "" || *url == "" || *token == "" {
			log.Fatal("source, target-repo, target-tags, relay-url and relay-token required")
		}
		relay := client.Client{URL: *url, Token: *token, Auth: &authn.Basic{Username: *user, Password: *password}, Platform: *platform, KeepAttestations: !*skip}
		stats, err := relay.Sync(context.Background(), *source, *repo, strings.Split(*tags, ","))
		if err != nil {
			log.Fatal(err)
		}
		mb := float64(stats.Bytes) / 1e6
		fmt.Printf("layers: %d (%d cached) | uploaded %.2f MB in %.2fs (%.2f MB/s) | commit %.2fs | %s\n", stats.Layers, stats.Cached, mb, stats.Upload.Seconds(), mb/max(stats.Upload.Seconds(), 1e-9), stats.Seconds, stats.Digest)
	default:
		log.Fatal("unknown command")
	}
}
