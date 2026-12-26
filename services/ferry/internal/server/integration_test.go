package server_test

import (
	"bytes"
	"encoding/json"
	"encoding/xml"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/google/go-containerregistry/pkg/authn"
	"github.com/google/go-containerregistry/pkg/name"
	"github.com/google/go-containerregistry/pkg/registry"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/empty"
	"github.com/google/go-containerregistry/pkg/v1/mutate"
	"github.com/google/go-containerregistry/pkg/v1/random"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	"github.com/google/go-containerregistry/pkg/v1/static"
	"github.com/google/go-containerregistry/pkg/v1/types"
	"github.com/repotea-workspace/kangumi/services/ferry/internal/client"
	"github.com/repotea-workspace/kangumi/services/ferry/internal/protocol"
	"github.com/repotea-workspace/kangumi/services/ferry/internal/server"
	"github.com/repotea-workspace/kangumi/services/ferry/internal/storage"
)

type bucket struct {
	sync.Mutex
	objects                                         map[string][]byte
	puts, starts, parts, completes, aborts, deletes int
	corrupt, fail, retried                          bool
}

func (mock *bucket) handler(test *testing.T, upload bool) http.HandlerFunc {
	return func(writer http.ResponseWriter, req *http.Request) {
		mock.Lock()
		defer mock.Unlock()
		query := req.URL.Query()
		key := req.URL.Path
		if upload != (req.Method == "PUT") {
			test.Error("incorrect endpoint")
		}
		switch req.Method {
		case "PUT":
			if query.Get("X-Amz-Expires") != "900" || query.Get("X-Amz-Signature") == "" {
				test.Error("bad signature parameters")
			}
			data, _ := io.ReadAll(req.Body)
			if query.Has("partNumber") {
				if !mock.retried {
					mock.retried = true
					writer.WriteHeader(503)
					return
				}
				mock.parts++
				mock.objects[key] = append(mock.objects[key], data...)
				writer.Header().Set("ETag", `"part"`)
			} else {
				mock.puts++
				mock.objects[key] = data
			}
		case "POST":
			if query.Has("uploads") {
				mock.starts++
				fmt.Fprint(writer, `<InitiateMultipartUploadResult><UploadId>upload</UploadId></InitiateMultipartUploadResult>`)
				return
			}
			var body struct {
				Parts []struct {
					Number int    `xml:"PartNumber"`
					Tag    string `xml:"ETag"`
				} `xml:"Part"`
			}
			if xml.NewDecoder(req.Body).Decode(&body) != nil || len(body.Parts) != 5 {
				test.Error("bad completion")
			}
			for index, part := range body.Parts {
				if part.Number != index+1 || part.Tag != `"part"` {
					test.Error("bad parts")
				}
			}
			if mock.fail {
				writer.WriteHeader(400)
				return
			}
			mock.completes++
			fmt.Fprint(writer, `<CompleteMultipartUploadResult><ETag>done</ETag></CompleteMultipartUploadResult>`)
		case "GET":
			data := mock.objects[key]
			if mock.corrupt && len(data) > 0 {
				data[0] ^= 1
			}
			writer.Write(data)
		case "DELETE":
			if query.Has("uploadId") {
				mock.aborts++
			} else {
				mock.deletes++
			}
			delete(mock.objects, key)
			writer.WriteHeader(204)
		default:
			writer.WriteHeader(405)
		}
	}
}
func check(test *testing.T, err error) {
	test.Helper()
	if err != nil {
		test.Fatal(err)
	}
}
func setup(test *testing.T, mock *bucket) (client.Client, name.Tag, name.Repository) {
	mock.objects = map[string][]byte{}
	start := func(handler http.Handler) string {
		endpoint := httptest.NewServer(handler)
		test.Cleanup(endpoint.Close)
		return endpoint.URL
	}
	reg := func() string {
		return strings.TrimPrefix(start(registry.New(registry.Logger(log.New(io.Discard, "", 0)))), "http://")
	}
	source, err := name.NewTag(reg() + "/source/app:one")
	check(test, err)
	target := reg()
	repo, err := name.NewRepository(target + "/team/app")
	check(test, err)
	config := aws.Config{Region: "us-east-1", Credentials: credentials.NewStaticCredentialsProvider("access", "secret", "")}
	store := storage.New(config, "bucket", start(mock.handler(test, false)), start(mock.handler(test, true)), true)
	url := start(&server.Server{Token: "token", Registry: target, Prefix: "team/", Store: store, Auth: authn.Anonymous})
	return client.Client{URL: url, Token: "token", Auth: authn.Anonymous}, source, repo
}
func TestSync(test *testing.T) {
	for _, mode := range []string{"single", "index", "multipart", "abort", "corrupt"} {
		test.Run(mode, func(test *testing.T) {
			mock := &bucket{fail: mode == "abort", corrupt: mode == "corrupt"}
			relay, source, repo := setup(test, mock)
			image, err := random.Image(1024, 1)
			check(test, err)
			if mode == "multipart" || mock.fail {
				image, err = mutate.AppendLayers(empty.Image, static.NewLayer(make([]byte, 64<<20+1), types.OCIUncompressedLayer))
				check(test, err)
			}
			digest, err := image.Digest()
			check(test, err)
			layers := 1
			if mode == "index" {
				extra, err := mutate.AppendLayers(image, static.NewLayer([]byte("extra"), types.OCIUncompressedLayer))
				check(test, err)
				index := mutate.AppendManifests(empty.Index, mutate.IndexAddendum{Add: image, Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "amd64"}}}, mutate.IndexAddendum{Add: extra, Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "arm64"}}})
				digest, err = index.Digest()
				check(test, err)
				check(test, remote.WriteIndex(source, index))
				layers = 2
			} else {
				check(test, remote.Write(source, image))
			}
			syncImage := func() (client.Stats, error) {
				return relay.Sync(test.Context(), source.Name(), "team/app", []string{"one", "two"})
			}
			stats, err := syncImage()
			if mock.fail || mock.corrupt {
				if err == nil {
					test.Fatal("accepted failed transfer")
				}
				if _, err := remote.Head(repo.Tag("one")); err == nil {
					test.Fatal("published failed transfer")
				}
			} else {
				check(test, err)
				if stats.Layers != layers || stats.Cached != 0 || stats.Digest != digest.String() || stats.Bytes == 0 {
					test.Fatal(stats)
				}
				for _, tag := range []string{"one", "two"} {
					desc, err := remote.Get(repo.Tag(tag))
					check(test, err)
					if desc.Digest != digest {
						test.Fatal("wrong digest")
					}
				}
				stats, err = syncImage()
				check(test, err)
				if stats.Cached != layers || stats.Bytes != 0 {
					test.Fatal(stats)
				}
			}
			mock.Lock()
			defer mock.Unlock()
			if len(mock.objects) != 0 || mock.puts != mock.deletes-mock.completes {
				test.Fatal("temporary data not cleaned")
			}
			if mode == "index" && mock.puts != 4 {
				test.Fatal("expected two configs and two distinct layers")
			}
			if mode == "multipart" && (mock.starts != 1 || mock.parts != 5 || mock.completes != 1 || !mock.retried) {
				test.Fatal("multipart was not exercised")
			}
			if mock.fail && mock.aborts != 1 {
				test.Fatal("expected abort")
			}
		})
	}
}
func TestAttestedIndex(test *testing.T) {
	for _, mode := range []string{"default", "platform", "filtered", "keep"} {
		test.Run(mode, func(test *testing.T) {
			mock := &bucket{}
			relay, source, repo := setup(test, mock)
			relay.KeepAttestations = mode == "keep"
			if mode == "platform" {
				relay.Platform = "linux/amd64"
			}
			index := v1.IndexManifest{SchemaVersion: 2, MediaType: types.OCIImageIndex}
			addImage := func(arch string) v1.Hash {
				image, err := random.Image(128, 1)
				check(test, err)
				digest, err := image.Digest()
				check(test, err)
				check(test, remote.Write(source.Context().Digest(digest.String()), image))
				size, err := image.Size()
				check(test, err)
				media, err := image.MediaType()
				check(test, err)
				index.Manifests = append(index.Manifests, v1.Descriptor{MediaType: media, Digest: digest, Size: size, Platform: &v1.Platform{OS: "linux", Architecture: arch}})
				return digest
			}
			if mode == "platform" || mode == "filtered" {
				addImage("arm64")
			}
			want := addImage("amd64").String()
			encode := func(media types.MediaType, value any) protocol.Manifest {
				data, err := json.Marshal(value)
				check(test, err)
				return protocol.Manifest{Media: media, Data: data}
			}
			puts := 2
			if mode == "filtered" {
				want = encode(index.MediaType, index).Digest()
				puts = 4
			}
			const media = types.OCIEmptyJSON
			config := static.NewLayer([]byte("{}"), media)
			check(test, remote.WriteLayer(source.Context(), config))
			configHash, err := config.Digest()
			check(test, err)
			proof := encode(types.OCIManifestSchema1, v1.Manifest{SchemaVersion: 2, MediaType: types.OCIManifestSchema1, Config: v1.Descriptor{MediaType: media, Size: 2, Digest: configHash}, Layers: []v1.Descriptor{}})
			check(test, remote.Put(source.Context().Digest(proof.Digest()), proof))
			proofHash, err := v1.NewHash(proof.Digest())
			check(test, err)
			index.Manifests = append(index.Manifests, v1.Descriptor{
				MediaType: proof.Media, Size: int64(len(proof.Data)), Digest: proofHash,
				Platform: &v1.Platform{OS: "unknown", Architecture: "unknown"},
			})
			root := encode(index.MediaType, index)
			check(test, remote.Put(source, root))
			if mode == "keep" {
				want = root.Digest()
				puts = 3
			}
			stats, err := relay.Sync(test.Context(), source.Name(), "team/app", []string{"one"})
			check(test, err)
			target, err := remote.Get(repo.Tag("one"))
			check(test, err)
			if target.Digest.String() != want || stats.Digest != want {
				test.Fatalf("got %s, want %s", target.Digest, want)
			}
			_, proofErr := remote.Head(repo.Digest(proof.Digest()))
			layer, err := remote.Layer(repo.Digest(configHash.String()))
			check(test, err)
			_, configErr := layer.Size()
			mock.Lock()
			defer mock.Unlock()
			if mock.puts != puts || (proofErr == nil) != relay.KeepAttestations || (configErr == nil) != relay.KeepAttestations {
				test.Fatalf("uploads: %d, proof: %v, config: %v", mock.puts, proofErr, configErr)
			}
		})
	}
}

func TestAccess(test *testing.T) {
	relay, _, _ := setup(test, &bucket{})
	for path, want := range map[string]int{"/healthz": 200, "/v1/commit": 401, "/v1/plan": 403} {
		method := "POST"
		if want == 200 {
			method = "GET"
		}
		req, err := http.NewRequest(method, relay.URL+path, bytes.NewBufferString(`{"repo":"other/app"}`))
		check(test, err)
		if want == 403 {
			req.Header.Set("Authorization", "Bearer token")
		}
		response, err := http.DefaultClient.Do(req)
		check(test, err)
		response.Body.Close()
		if response.StatusCode != want {
			test.Fatal(path, response.Status)
		}
	}
}
