package hal

import (
	"os"
	"path/filepath"
)

// AlwaysAwake is a per-user, cross-reboot preference, not an override for
// manually disabled peripherals, motor fault latches, or safety interlocks.
func AlwaysAwake() bool {
	home, err := os.UserHomeDir()
	if err != nil {
		return false
	}
	st, err := os.Stat(filepath.Join(home, ".local", "state", "lamp", "always-awake"))
	return err == nil && st.Mode().IsRegular()
}
