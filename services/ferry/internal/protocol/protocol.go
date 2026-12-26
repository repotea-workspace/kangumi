package protocol

import (
	"bytes"
	"errors"
	"fmt"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/types"
)

type Manifest struct {
	Media types.MediaType `json:"mediaType"`
	Data  []byte          `json:"data"`
}

func (manifest Manifest) RawManifest() ([]byte, error)        { return manifest.Data, nil }
func (manifest Manifest) MediaType() (types.MediaType, error) { return manifest.Media, nil }
func (manifest Manifest) Digest() string {
	digest, _, _ := v1.SHA256(bytes.NewReader(manifest.Data))
	return digest.String()
}

type Plan struct {
	Repo      string     `json:"repo"`
	Tags      []string   `json:"tags"`
	Manifests []Manifest `json:"manifests"`
}
type Upload struct {
	Size int64    `json:"size"`
	URLs []string `json:"urls"`
}
type Ticket struct {
	ID      string            `json:"id"`
	Missing map[string]Upload `json:"missing"`
}
type Commit struct {
	ID    string              `json:"id"`
	ETags map[string][]string `json:"etags"`
	Abort bool                `json:"abort,omitempty"`
}
type Result struct {
	Digest  string  `json:"digest"`
	Bytes   int64   `json:"bytes"`
	Seconds float64 `json:"seconds"`
}

const PartSize int64 = 16 << 20

func (plan Plan) Blobs() (map[string]int64, map[string]bool, error) {
	blobs := map[string]int64{}
	layers := map[string]bool{}
	seen := map[string]Manifest{}
	if len(plan.Manifests) == 0 || len(plan.Tags) == 0 {
		return nil, nil, errors.New("missing manifests or tags")
	}
	for _, manifest := range plan.Manifests {
		if manifest.Media.IsIndex() {
			index, err := v1.ParseIndexManifest(bytes.NewReader(manifest.Data))
			if err != nil {
				return nil, nil, err
			}
			for _, child := range index.Manifests {
				prior, ok := seen[child.Digest.String()]
				if !ok || int64(len(prior.Data)) != child.Size {
					return nil, nil, errors.New("missing or invalid child")
				}
			}
		} else if manifest.Media.IsImage() {
			image, err := v1.ParseManifest(bytes.NewReader(manifest.Data))
			if err != nil {
				return nil, nil, err
			}
			for position, desc := range append([]v1.Descriptor{image.Config}, image.Layers...) {
				key := desc.Digest.String()
				size, exists := blobs[key]
				if desc.Digest.Algorithm != "sha256" || desc.Size < 0 || desc.Size > 10000*PartSize || (exists && size != desc.Size) {
					return nil, nil, fmt.Errorf("invalid blob %s", key)
				}
				blobs[key] = desc.Size
				if position > 0 {
					layers[key] = true
				}
			}
		} else {
			return nil, nil, errors.New("unsupported media type")
		}
		seen[manifest.Digest()] = manifest
	}
	return blobs, layers, nil
}
