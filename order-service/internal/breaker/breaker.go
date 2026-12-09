// Package breaker is a circuit breaker for the Order service's calls to the
// Product and Payment services.
//
// Without one, a service that is down costs every caller its full retry
// budget (three tries and their timeouts) before the caller learns what the
// first try already showed. A breaker counts calls that ended with no
// definite answer; after enough of them in a row it opens, and calls fail at
// once for a cool-down. Then one call is let through as a probe: if it gets an
// answer the breaker closes, if not it stays open for another cool-down.
//
// Failing fast is safe here for the same reason retrying is: an unavailable
// service leaves the order pending, and the reconciler tries again later.
package breaker

import (
	"errors"
	"sync"
	"time"
)

// ErrOpen means the breaker refused the call without making it.
var ErrOpen = errors.New("circuit open")

// State of a breaker.
type State int

const (
	Closed   State = iota // calls go through
	HalfOpen              // one probe call is in flight
	Open                  // calls are refused until the cool-down ends
)

func (s State) String() string {
	return [...]string{"closed", "half-open", "open"}[s]
}

// Breaker guards calls to one dependency. The zero value is not usable; use New.
type Breaker struct {
	name      string
	threshold int
	cooldown  time.Duration
	now       func() time.Time

	mu       sync.Mutex
	state    State
	failures int // consecutive calls without a definite answer
	openedAt time.Time
	trips    int
	probing  bool
}

// New returns a closed breaker. It opens after threshold consecutive failed
// calls and probes again after cooldown. A threshold below 1 never opens.
func New(name string, threshold int, cooldown time.Duration) *Breaker {
	return &Breaker{name: name, threshold: threshold, cooldown: cooldown, now: time.Now}
}

// Name is the dependency this breaker guards.
func (b *Breaker) Name() string { return b.name }

// Allow reports whether a call may be made. Every allowed call must be
// followed by exactly one Record.
func (b *Breaker) Allow() error {
	if b == nil || b.threshold < 1 {
		return nil
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	switch b.state {
	case Open:
		if b.now().Sub(b.openedAt) < b.cooldown {
			return ErrOpen
		}
		b.state, b.probing = HalfOpen, true
		return nil
	case HalfOpen:
		if b.probing {
			return ErrOpen // someone else is already probing
		}
		b.probing = true
	}
	return nil
}

// Record reports how an allowed call ended: ok is true when the dependency
// gave a definite answer (even a "no"), false when it could not be reached or
// failed with a 5xx.
func (b *Breaker) Record(ok bool) {
	if b == nil || b.threshold < 1 {
		return
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	b.probing = false
	if ok {
		b.state, b.failures = Closed, 0
		return
	}
	b.failures++
	if b.state == HalfOpen || b.failures >= b.threshold {
		if b.state != Open {
			b.trips++
		}
		b.state, b.openedAt = Open, b.now()
	}
}

// Cancel ends an allowed call that says nothing about the dependency (the
// caller gave up first). It frees a probe slot without counting either way.
func (b *Breaker) Cancel() {
	if b == nil || b.threshold < 1 {
		return
	}
	b.mu.Lock()
	b.probing = false
	b.mu.Unlock()
}

// Snapshot is a point-in-time view for metrics.
type Snapshot struct {
	Name  string
	State State
	Trips int
}

// Snapshot returns the current state and how often the breaker has opened.
func (b *Breaker) Snapshot() Snapshot {
	b.mu.Lock()
	defer b.mu.Unlock()
	st := b.state
	if st == Open && b.now().Sub(b.openedAt) >= b.cooldown {
		st = HalfOpen // the next call will be the probe
	}
	return Snapshot{Name: b.name, State: st, Trips: b.trips}
}
