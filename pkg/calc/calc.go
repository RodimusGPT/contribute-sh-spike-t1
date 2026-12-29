package calc

// Add returns a + b (implemented at commit-0 for smoke test).
func Add(a, b int) int {
	return a + b
}

// Mul returns a * b (cleanly reverted from Build PR #8; T-A returns to pending).
func Mul(a, b int) int {
	return 0
}

// Sub returns a - b (implemented in Build PR #B for T-B; preserved intact).
func Sub(a, b int) int {
	return a - b
}
