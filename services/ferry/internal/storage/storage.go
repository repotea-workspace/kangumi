package storage

import (
	"context"
	"errors"
	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/s3"
	"github.com/aws/aws-sdk-go-v2/service/s3/types"
	"github.com/repotea-workspace/kangumi/services/ferry/internal/protocol"
	"io"
	"time"
)

type Store struct {
	client *s3.Client
	signer *s3.PresignClient
	bucket *string
}

func New(config aws.Config, bucket, internal, upload string, pathStyle bool) *Store {
	config.RequestChecksumCalculation = aws.RequestChecksumCalculationWhenRequired
	makeClient := func(endpoint string) *s3.Client {
		return s3.NewFromConfig(config, func(options *s3.Options) {
			options.UsePathStyle = pathStyle
			if endpoint != "" {
				options.BaseEndpoint = &endpoint
			}
		})
	}
	if upload == "" {
		upload = internal
	}
	return &Store{makeClient(internal), s3.NewPresignClient(makeClient(upload), s3.WithPresignExpires(15*time.Minute)), &bucket}
}

type Object struct {
	key   string
	id    *string
	count int
}

func (store *Store) Plan(ctx context.Context, key string, size int64) (Object, protocol.Upload, error) {
	object := Object{key: key}
	upload := protocol.Upload{Size: size}
	if size <= 64<<20 {
		signed, err := store.signer.PresignPutObject(ctx, &s3.PutObjectInput{Bucket: store.bucket, Key: &key, ContentLength: &size})
		if err != nil {
			return object, upload, err
		}
		upload.URLs = []string{signed.URL}
		return object, upload, nil
	}
	created, err := store.client.CreateMultipartUpload(ctx, &s3.CreateMultipartUploadInput{Bucket: store.bucket, Key: &key})
	if err != nil {
		return object, upload, err
	}
	object.id = created.UploadId
	for remaining := size; remaining > 0; remaining -= protocol.PartSize {
		object.count++
		signed, err := store.signer.PresignUploadPart(ctx, &s3.UploadPartInput{Bucket: store.bucket, Key: &key, UploadId: object.id, PartNumber: aws.Int32(int32(object.count)), ContentLength: aws.Int64(min(remaining, protocol.PartSize))})
		if err != nil {
			return object, upload, err
		}
		upload.URLs = append(upload.URLs, signed.URL)
	}
	return object, upload, nil
}
func (store *Store) Open(ctx context.Context, object *Object, tags []string) (io.ReadCloser, error) {
	if object.id != nil {
		if len(tags) != object.count {
			return nil, errors.New("incorrect part count")
		}
		parts := make([]types.CompletedPart, len(tags))
		for index, tag := range tags {
			parts[index] = types.CompletedPart{PartNumber: aws.Int32(int32(index + 1)), ETag: &tag}
		}
		_, err := store.client.CompleteMultipartUpload(ctx, &s3.CompleteMultipartUploadInput{Bucket: store.bucket, Key: &object.key, UploadId: object.id, MultipartUpload: &types.CompletedMultipartUpload{Parts: parts}})
		if err != nil {
			return nil, err
		}
		object.id = nil
	}
	response, err := store.client.GetObject(ctx, &s3.GetObjectInput{Bucket: store.bucket, Key: &object.key})
	if err != nil {
		return nil, err
	}
	return response.Body, nil
}
func (store *Store) Clean(object Object) error {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	if object.id != nil {
		_, err := store.client.AbortMultipartUpload(ctx, &s3.AbortMultipartUploadInput{Bucket: store.bucket, Key: &object.key, UploadId: object.id})
		return err
	}
	_, err := store.client.DeleteObject(ctx, &s3.DeleteObjectInput{Bucket: store.bucket, Key: &object.key})
	return err
}
