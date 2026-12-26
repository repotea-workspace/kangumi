package client

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/google/go-containerregistry/pkg/authn"
	"github.com/google/go-containerregistry/pkg/name"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	"github.com/google/go-containerregistry/pkg/v1/types"
	"github.com/repotea-workspace/kangumi/services/ferry/internal/protocol"
	"golang.org/x/sync/errgroup"
)

type Client struct {
	URL, Token       string
	Auth             authn.Authenticator
	Platform         string
	KeepAttestations bool
}
type Stats struct {
	protocol.Result
	Layers, Cached int
	Upload         time.Duration
}

func (client Client) post(ctx context.Context, path string, input, output any) error {
	data, err := json.Marshal(input)
	if err != nil {
		return err
	}
	req, err := http.NewRequestWithContext(ctx, "POST", strings.TrimRight(client.URL, "/")+"/v1/"+path, bytes.NewReader(data))
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+client.Token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
		return fmt.Errorf("%s: %s: %s", path, resp.Status, body)
	}
	if output == nil {
		return nil
	}
	return json.NewDecoder(resp.Body).Decode(output)
}

var referenceType = strings.Join([]string{"vnd", "docker", "reference", "type"}, ".")

func attestation(child v1.Descriptor) bool {
	return child.Platform != nil && child.Platform.OS == "unknown" ||
		child.Annotations[referenceType] == "attestation-manifest" ||
		child.MediaType == types.OCIEmptyJSON || child.ArtifactType == string(types.OCIEmptyJSON)
}

func (client Client) selectChildren(children []v1.Descriptor) ([]v1.Descriptor, error) {
	if client.Platform != "" {
		for _, child := range children {
			platform := child.Platform
			if platform != nil && platform.OS+"/"+platform.Architecture == client.Platform && !attestation(child) {
				return []v1.Descriptor{child}, nil
			}
		}
		return nil, fmt.Errorf("platform %q not found in index", client.Platform)
	}
	if !client.KeepAttestations {
		children = slices.DeleteFunc(children, attestation)
		if len(children) == 0 {
			return nil, errors.New("no manifests remain after skipping attestations")
		}
	}
	return children, nil
}

func (client Client) collect(ref name.Reference, plan *protocol.Plan, seen map[string]protocol.Manifest, options []remote.Option, root bool) error {
	desc, err := remote.Get(ref, options...)
	if err != nil {
		return err
	}
	if desc.MediaType.IsIndex() {
		index, err := v1.ParseIndexManifest(bytes.NewReader(desc.Manifest))
		if err != nil {
			return err
		}
		original := len(index.Manifests)
		index.Manifests, err = client.selectChildren(index.Manifests)
		if err != nil {
			return err
		}
		changed := len(index.Manifests) != original
		for position, child := range index.Manifests {
			digest := child.Digest.String()
			manifest, ok := seen[digest]
			if !ok {
				if err := client.collect(ref.Context().Digest(digest), plan, seen, options, false); err != nil {
					return err
				}
				manifest = plan.Manifests[len(plan.Manifests)-1]
				seen[digest] = manifest
			}
			if manifest.Media.IsIndex() {
				hash, size, err := v1.SHA256(bytes.NewReader(manifest.Data))
				if err != nil {
					return err
				}
				if hash != child.Digest {
					child.Digest, child.Size = hash, size
					child.Data, child.URLs = nil, nil
					index.Manifests[position] = child
					changed = true
				}
			}
		}
		if root && len(index.Manifests) == 1 && (client.Platform != "" || !client.KeepAttestations) {
			return nil
		}
		if changed {
			desc.Manifest, err = json.Marshal(index)
			if err != nil {
				return err
			}
		}
	}
	plan.Manifests = append(plan.Manifests, protocol.Manifest{Media: desc.MediaType, Data: desc.Manifest})
	return nil
}
func (client Client) Sync(ctx context.Context, source, repo string, tags []string) (Stats, error) {
	var stats Stats
	ref, err := name.ParseReference(source)
	if err != nil {
		return stats, err
	}
	plan := protocol.Plan{Repo: repo, Tags: tags}
	if err := client.collect(ref, &plan, map[string]protocol.Manifest{}, []remote.Option{remote.WithContext(ctx), remote.WithAuth(client.Auth)}, true); err != nil {
		return stats, err
	}
	blobs, layers, err := plan.Blobs()
	if err != nil {
		return stats, err
	}
	var ticket protocol.Ticket
	if err := client.post(ctx, "plan", plan, &ticket); err != nil {
		return stats, err
	}
	commit := protocol.Commit{ID: ticket.ID, ETags: map[string][]string{}}
	stats.Layers = len(layers)
	stats.Cached = len(layers)
	start := time.Now()
	group, uploadCtx := errgroup.WithContext(ctx)
	group.SetLimit(4)
	var lock sync.Mutex
	for digest, upload := range ticket.Missing {
		if layers[digest] {
			stats.Cached--
		}
		group.Go(func() error {
			if size, ok := blobs[digest]; !ok || size != upload.Size || len(upload.URLs) == 0 {
				return errors.New("unexpected upload plan")
			}
			layer, err := remote.Layer(ref.Context().Digest(digest), remote.WithContext(uploadCtx), remote.WithAuth(client.Auth))
			if err != nil {
				return err
			}
			stream, err := layer.Compressed()
			if err != nil {
				return err
			}
			defer stream.Close()
			if len(upload.URLs) == 1 {
				_, err := put(uploadCtx, upload.URLs[0], stream, upload.Size)
				return err
			}
			parts, err := multipart(uploadCtx, stream, upload)
			if err != nil {
				return err
			}
			lock.Lock()
			commit.ETags[digest] = parts
			lock.Unlock()
			return nil
		})
	}
	if err := group.Wait(); err != nil {
		abortCtx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		commit.Abort = true
		return stats, errors.Join(err, client.post(abortCtx, "commit", commit, nil))
	}
	stats.Upload = time.Since(start)
	err = client.post(ctx, "commit", commit, &stats.Result)
	if err == nil && stats.Digest != plan.Manifests[len(plan.Manifests)-1].Digest() {
		err = errors.New("unexpected final digest")
	}
	return stats, err
}
func put(ctx context.Context, url string, body io.Reader, size int64) (string, error) {
	req, err := http.NewRequestWithContext(ctx, "PUT", url, io.NopCloser(body))
	if err != nil {
		return "", errors.New("invalid upload URL")
	}
	req.ContentLength = size
	if size == 0 {
		req.Body = http.NoBody
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return "", errors.New("upload transport failed")
	}
	defer resp.Body.Close()
	io.Copy(io.Discard, resp.Body)
	if resp.StatusCode/100 != 2 {
		return "", fmt.Errorf("upload: %s", resp.Status)
	}
	return resp.Header.Get("ETag"), nil
}
func multipart(ctx context.Context, stream io.Reader, upload protocol.Upload) ([]string, error) {
	buffer := make([]byte, protocol.PartSize)
	remaining := upload.Size
	var tags []string
	for _, url := range upload.URLs {
		size := min(protocol.PartSize, remaining)
		part := buffer[:size]
		if _, err := io.ReadFull(stream, part); err != nil {
			return nil, err
		}
		remaining -= size
		var tag string
		var err error
		for attempt := range 3 {
			tag, err = put(ctx, url, bytes.NewReader(part), size)
			if err == nil && tag != "" {
				break
			}
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			time.Sleep(time.Second / 4 << attempt)
		}
		if err != nil {
			return nil, err
		}
		if tag == "" {
			return nil, errors.New("missing part ETag")
		}
		tags = append(tags, tag)
	}
	if remaining != 0 {
		return nil, io.ErrUnexpectedEOF
	}
	return tags, nil
}
