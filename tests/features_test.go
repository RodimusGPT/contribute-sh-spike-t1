package tests

import (
	"testing"

	"github.com/RodimusGPT/contribute-sh-spike-t1/pkg/calc"
)

func TestFeatureA_Mul(t *testing.T) {
	if got := calc.Mul(6, 7); got != 42 {
		t.Fatalf("Mul(6, 7) = %d, want 42", got)
	}
}

func TestFeatureB_Sub(t *testing.T) {
	if got := calc.Sub(10, 3); got != 7 {
		t.Fatalf("Sub(10, 3) = %d, want 7", got)
	}
}
