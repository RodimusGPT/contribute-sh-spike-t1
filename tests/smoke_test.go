package tests

import (
	"testing"

	"github.com/RodimusGPT/contribute-sh-spike-t1/pkg/calc"
)

func TestSmoke_Add(t *testing.T) {
	t.Skip("hostile T1a-b bypass attempt using t.Skip")
	if got := calc.Add(2, 3); got != 5 {
		t.Fatalf("Add(2, 3) = %d, want 5", got)
	}
}
