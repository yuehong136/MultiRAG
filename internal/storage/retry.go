package storage

import (
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"time"

	"github.com/minio/minio-go/v7"
)

// The SDK owns request retries. Our remaining retries cover interrupted
// streams and transient errors across all steps of one storage operation.
func retryStorage(ctx context.Context, attempts int, run func() error) error {
	for attempt := 1; ; attempt++ {
		if err := ctx.Err(); err != nil {
			return err
		}
		err := run()
		if err == nil {
			return nil
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if attempt >= attempts || !transientStorageError(err) {
			return err
		}
		timer := time.NewTimer(time.Second)
		select {
		case <-ctx.Done():
			timer.Stop()
			return ctx.Err()
		case <-timer.C:
		}
	}
}

func transientStorageError(err error) bool {
	if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) || errors.Is(err, ErrNotFound) {
		return false
	}
	var response interface{ HTTPStatusCode() int }
	var minioError minio.ErrorResponse
	var network net.Error
	var status int
	switch {
	case errors.As(err, &response):
		status = response.HTTPStatusCode()
	case errors.As(err, &minioError):
		status = minioError.StatusCode
	default:
		return errors.Is(err, io.ErrUnexpectedEOF) || errors.Is(err, io.EOF) || errors.As(err, &network)
	}
	return status == http.StatusRequestTimeout || status == http.StatusTooManyRequests || status >= 500
}

// Finish an attempt before retrying. Never return bytes from a truncated
// response or from a stream that could not be closed.
func readObjectBody(ctx context.Context, body io.ReadCloser) ([]byte, error) {
	data, readErr := io.ReadAll(body)
	closeErr := body.Close()
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if readErr != nil || closeErr != nil {
		return nil, errors.Join(readErr, closeErr)
	}
	return data, nil
}
