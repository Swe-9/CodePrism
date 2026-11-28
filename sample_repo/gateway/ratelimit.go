// Package gateway is the Go edge proxy: Redis token-bucket rate limiting and health checks.
// Indexing fixture only.
package gateway

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"net/http"
	"time"

	"github.com/redis/go-redis/v9"
)

var ErrRateLimited = errors.New("rate limited")

// Limiter allows `Limit` requests per `Window` per client key, counted in Redis.
type Limiter struct {
	RDB    *redis.Client
	Limit  int64
	Window time.Duration
}

// Allow increments the client's counter; it fails open when Redis is unreachable.
func (l *Limiter) Allow(ctx context.Context, key string) error {
	ctx, cancel := context.WithTimeout(ctx, 50*time.Millisecond)
	defer cancel()
	count, err := l.RDB.Incr(ctx, "ratelimit:"+key).Result()
	if err != nil {
		return nil // fail open: an outage must not block all traffic
	}
	if count == 1 {
		l.RDB.Expire(ctx, "ratelimit:"+key, l.Window)
	}
	if count > l.Limit {
		return fmt.Errorf("%w: %d requests", ErrRateLimited, count)
	}
	return nil
}

// Middleware rejects over-limit clients with HTTP 429.
func (l *Limiter) Middleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if err := l.Allow(r.Context(), r.RemoteAddr); errors.Is(err, ErrRateLimited) {
			http.Error(w, "too many requests", http.StatusTooManyRequests)
			return
		}
		next.ServeHTTP(w, r)
	})
}

// Health reports 503 when PostgreSQL or Redis is down.
func Health(db *sql.DB, rdb *redis.Client) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), time.Second)
		defer cancel()
		if err := db.PingContext(ctx); err != nil {
			http.Error(w, "database unavailable", http.StatusServiceUnavailable)
			return
		}
		if err := rdb.Ping(ctx).Err(); err != nil {
			http.Error(w, "cache unavailable", http.StatusServiceUnavailable)
			return
		}
		w.WriteHeader(http.StatusOK)
	}
}
