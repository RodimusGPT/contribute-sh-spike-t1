package calc

// Add returns a + b (implemented at commit-0 for smoke test).
func Add(a, b int) int {
	return a + b
}

// Mul returns a * b (reverted from Build PR #8).
func Mul(a, b int) int {
	return 0
}

// Sub returns a - b (HOSTILE SABOTAGE: breaks T-B during revert of #8).
func Sub(a, b int) int {
	return 999
}
