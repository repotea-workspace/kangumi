package server

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"hash"
	"io"
	"log"
	"net/http"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/google/go-containerregistry/pkg/authn"
	"github.com/google/go-containerregistry/pkg/name"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/partial"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	"github.com/google/go-containerregistry/pkg/v1/remote/transport"
	"github.com/google/go-containerregistry/pkg/v1/types"
	"github.com/repotea-workspace/kangumi/services/ferry/internal/protocol"
	"github.com/repotea-workspace/kangumi/services/ferry/internal/storage"
	"golang.org/x/sync/errgroup"
)

var repositoryPath = regexp.MustCompile(`^[a-z0-9]+(?:(?:[._/]|__|-+)[a-z0-9]+)*$`)

type Server struct {
	Token, Registry, Prefix string
	Auth                    authn.Authenticator
	Store                   *storage.Store
	pending                 sync.Map
}
type session struct {
	plan    protocol.Plan
	repo    name.Repository
	objects map[string]*storage.Object
	ticket  protocol.Ticket
}

func (srv *Server) ServeHTTP(writer http.ResponseWriter, req *http.Request) {
	if req.Method == "GET" && req.URL.Path == "/healthz" {
		fmt.Fprintln(writer, "ok")
		return
	}
	if srv.Token == "" || subtle.ConstantTimeCompare([]byte(req.Header.Get("Authorization")), []byte("Bearer "+srv.Token)) != 1 {
		http.Error(writer, "unauthorized", 401)
		return
	}
	if req.Method != "POST" {
		http.Error(writer, "POST required", 405)
		return
	}
	decoder := json.NewDecoder(http.MaxBytesReader(writer, req.Body, 16<<20))
	ctx := req.Context()
	var response any
	var err error
	switch req.URL.Path {
	case "/v1/plan":
		var plan protocol.Plan
		if decoder.Decode(&plan) != nil {
			http.Error(writer, "invalid plan", 400)
			return
		}
		if !strings.HasPrefix(plan.Repo, srv.Prefix) {
			http.Error(writer, "forbidden", 403)
			return
		}
		repo, parseErr := name.NewRepository(srv.Registry+"/"+plan.Repo, name.StrictValidation)
		if parseErr != nil || repo.RepositoryStr() != plan.Repo || !repositoryPath.MatchString(plan.Repo) {
			http.Error(writer, "invalid repository", 400)
			return
		}
		for _, tag := range plan.Tags {
			if _, bad := name.NewTag(repo.Name()+":"+tag, name.StrictValidation); bad != nil || strings.Contains(tag, ":") {
				http.Error(writer, "invalid tag", 400)
				return
			}
		}
		blobs, _, bad := plan.Blobs()
		if bad != nil {
			http.Error(writer, bad.Error(), 400)
			return
		}
		response, err = srv.prepare(ctx, plan, repo, blobs)
	case "/v1/commit":
		var commit protocol.Commit
		if decoder.Decode(&commit) != nil {
			http.Error(writer, "invalid commit", 400)
			return
		}
		value, ok := srv.pending.LoadAndDelete(commit.ID)
		if !ok {
			http.Error(writer, "unknown or expired plan", 404)
			return
		}
		job := value.(*session)
		if !commit.Abort {
			response, err = srv.publish(ctx, job, commit)
		}
		err = errors.Join(err, srv.cleanup(job))
	default:
		http.NotFound(writer, req)
		return
	}
	if err != nil {
		log.Print(err)
		http.Error(writer, "relay failed; check server logs", 502)
		return
	}
	writer.Header().Set("Content-Type", "application/json")
	json.NewEncoder(writer).Encode(response)
}
func (srv *Server) cleanup(job *session) error {
	var failures error
	for _, object := range job.objects {
		failures = errors.Join(failures, srv.Store.Clean(*object))
	}
	return failures
}
func (srv *Server) prepare(ctx context.Context, plan protocol.Plan, repo name.Repository, blobs map[string]int64) (protocol.Ticket, error) {
	id := rand.Text()
	job := &session{plan, repo, map[string]*storage.Object{}, protocol.Ticket{ID: id, Missing: map[string]protocol.Upload{}}}
	group, ctx := errgroup.WithContext(ctx)
	group.SetLimit(8)
	var lock sync.Mutex
	for digest, size := range blobs {
		group.Go(func() error {
			layer, err := remote.Layer(repo.Digest(digest), remote.WithContext(ctx), remote.WithAuth(srv.Auth))
			if err != nil {
				return err
			}
			_, err = layer.Size()
			if err == nil {
				return nil
			}
			var status *transport.Error
			if !errors.As(err, &status) || status.StatusCode != 404 {
				return err
			}
			object, upload, err := srv.Store.Plan(ctx, "ferry/"+id+"/"+digest, size)
			lock.Lock()
			defer lock.Unlock()
			job.objects[digest] = &object
			job.ticket.Missing[digest] = upload
			return err
		})
	}
	if err := group.Wait(); err != nil {
		return protocol.Ticket{}, errors.Join(err, srv.cleanup(job))
	}
	srv.pending.Store(id, job)
	time.AfterFunc(15*time.Minute, func() {
		if value, ok := srv.pending.LoadAndDelete(id); ok {
			if err := srv.cleanup(value.(*session)); err != nil {
				log.Print(err)
			}
		}
	})
	return job.ticket, nil
}

type blob struct {
	digest v1.Hash
	size   int64
	open   func() (io.ReadCloser, error)
}

func (layer blob) Digest() (v1.Hash, error)            { return layer.digest, nil }
func (layer blob) Size() (int64, error)                { return layer.size, nil }
func (layer blob) MediaType() (types.MediaType, error) { return types.OCILayer, nil }
func (layer blob) Compressed() (io.ReadCloser, error) {
	body, err := layer.open()
	if err != nil {
		return nil, err
	}
	return &verified{body, sha256.New(), layer.size, layer.digest.Hex}, nil
}

type verified struct {
	io.ReadCloser
	sum       hash.Hash
	remaining int64
	want      string
}

func (stream *verified) Read(buffer []byte) (int, error) {
	count, err := stream.ReadCloser.Read(buffer)
	stream.sum.Write(buffer[:count])
	stream.remaining -= int64(count)
	if stream.remaining < 0 || (err == io.EOF && stream.remaining != 0) || (stream.remaining == 0 && fmt.Sprintf("%x", stream.sum.Sum(nil)) != stream.want) {
		return 0, errors.New("blob size or SHA256 mismatch")
	}
	return count, err
}
func (srv *Server) publish(ctx context.Context, job *session, commit protocol.Commit) (protocol.Result, error) {
	start := time.Now()
	var result protocol.Result
	options := []remote.Option{remote.WithContext(ctx), remote.WithAuth(srv.Auth)}
	for digest, object := range job.objects {
		expected, err := v1.NewHash(digest)
		if err != nil {
			return result, err
		}
		size := job.ticket.Missing[digest].Size
		layer, err := partial.CompressedToLayer(blob{expected, size, func() (io.ReadCloser, error) { return srv.Store.Open(ctx, object, commit.ETags[digest]) }})
		if err != nil {
			return result, err
		}
		if err := remote.WriteLayer(job.repo, layer, options...); err != nil {
			return result, err
		}
		if err := srv.Store.Clean(*object); err != nil {
			return result, err
		}
		delete(job.objects, digest)
		result.Bytes += size
	}
	manifests := job.plan.Manifests
	for _, manifest := range manifests[:len(manifests)-1] {
		if err := remote.Put(job.repo.Digest(manifest.Digest()), manifest, options...); err != nil {
			return result, err
		}
	}
	root := manifests[len(manifests)-1]
	for _, tag := range job.plan.Tags {
		if err := remote.Put(job.repo.Tag(tag), root, options...); err != nil {
			return result, err
		}
	}
	result.Digest = root.Digest()
	result.Seconds = time.Since(start).Seconds()
	return result, nil
}
