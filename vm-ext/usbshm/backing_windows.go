//go:build windows

package usbshm

import (
	"os"

	"z.gfire.dev/gvx/pkg/gvx/shm"
)

func createSHMBacking(uint64) (*os.File, error) {
	return nil, shm.ErrUnsupportedBackend
}

func createCtrlSocketPair() (*os.File, *os.File, error) {
	return nil, nil, shm.ErrUnsupportedBackend
}
