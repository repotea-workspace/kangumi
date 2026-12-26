package client

import (
	"testing"

	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/types"
)

func TestSelectChildren(test *testing.T) {
	amd := v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "amd64"}}
	arm := v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "arm64"}}
	markers := []v1.Descriptor{
		{Platform: &v1.Platform{OS: "unknown", Architecture: "unknown"}},
		{Annotations: map[string]string{referenceType: "attestation-manifest"}},
		{MediaType: types.OCIEmptyJSON},
		{ArtifactType: string(types.OCIEmptyJSON)},
	}
	for _, marker := range markers {
		children, err := (Client{}).selectChildren([]v1.Descriptor{marker, amd})
		if err != nil || len(children) != 1 || children[0].Platform != amd.Platform {
			test.Fatalf("marker %+v: %v, %v", marker, children, err)
		}
	}
	if _, err := (Client{}).selectChildren(markers); err == nil {
		test.Fatal("accepted an attestation-only index")
	}
	client := Client{Platform: "linux/amd64"}
	children, err := client.selectChildren([]v1.Descriptor{arm, amd})
	if err != nil || len(children) != 1 || children[0].Platform != amd.Platform {
		test.Fatal(children, err)
	}
	if _, err := client.selectChildren([]v1.Descriptor{arm}); err == nil {
		test.Fatal("accepted a missing platform")
	}
}
