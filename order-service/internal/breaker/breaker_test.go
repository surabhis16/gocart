package breaker

import (
	"errors"
	"testing"
	"time"
)

func newTest(threshold int) (*Breaker, *time.Time) {
	now := time.Unix(1000, 0)
	b := New("product", threshold, 10*time.Second)
	b.now = func() time.Time { return now }
	return b, &now
}

func fail(t *testing.T, b *Breaker, n int) {
	t.Helper()
	for i := 0; i < n; i++ {
		if err := b.Allow(); err != nil {
			t.Fatalf("call %d refused early: %v", i, err)
		}
		b.Record(false)
	}
}

func TestOpensAfterConsecutiveFailures(t *testing.T) {
	b, _ := newTest(3)
	fail(t, b, 2)
	if err := b.Allow(); err != nil {
		t.Fatal("opened too early")
	}
	b.Record(false) // third failure
	if err := b.Allow(); !errors.Is(err, ErrOpen) {
		t.Fatalf("want ErrOpen after 3 failures, got %v", err)
	}
	if s := b.Snapshot(); s.State != Open || s.Trips != 1 {
		t.Fatalf("snapshot = %+v", s)
	}
}

func TestSuccessResetsTheCount(t *testing.T) {
	b, _ := newTest(3)
	fail(t, b, 2)
	_ = b.Allow()
	b.Record(true)
	fail(t, b, 2) // only two in a row again
	if err := b.Allow(); err != nil {
		t.Fatal("should still be closed")
	}
}

func TestProbeAfterCooldownClosesOnSuccess(t *testing.T) {
	b, now := newTest(2)
	fail(t, b, 2)
	*now = now.Add(9 * time.Second)
	if err := b.Allow(); !errors.Is(err, ErrOpen) {
		t.Fatal("still cooling down")
	}
	*now = now.Add(2 * time.Second)
	if err := b.Allow(); err != nil {
		t.Fatalf("probe refused: %v", err)
	}
	if err := b.Allow(); !errors.Is(err, ErrOpen) {
		t.Fatal("only one probe at a time")
	}
	b.Record(true)
	if err := b.Allow(); err != nil {
		t.Fatal("should be closed after a good probe")
	}
	if s := b.Snapshot(); s.State != Closed {
		t.Fatalf("state = %v", s.State)
	}
}

func TestFailedProbeReopens(t *testing.T) {
	b, now := newTest(2)
	fail(t, b, 2)
	*now = now.Add(11 * time.Second)
	_ = b.Allow()
	b.Record(false)
	if err := b.Allow(); !errors.Is(err, ErrOpen) {
		t.Fatal("failed probe must reopen")
	}
	*now = now.Add(11 * time.Second)
	if err := b.Allow(); err != nil {
		t.Fatal("next probe after another cool-down")
	}
	if s := b.Snapshot(); s.Trips != 2 {
		t.Fatalf("trips = %d, want 2", s.Trips)
	}
}

func TestDisabledAndNilNeverOpen(t *testing.T) {
	b := New("x", 0, time.Second)
	for i := 0; i < 50; i++ {
		if err := b.Allow(); err != nil {
			t.Fatal(err)
		}
		b.Record(false)
	}
	var nilB *Breaker
	if nilB.Allow() != nil {
		t.Fatal("nil breaker must allow")
	}
	nilB.Record(false)
}
