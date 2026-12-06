//go:build darwin

package usbshm

import (
	"fmt"
	"os"
	"syscall"

	"golang.org/x/sys/unix"
)

func createSHMBacking(size uint64) (*os.File, error) {
	f, err := os.CreateTemp("", "harogic-usb-shm-*")
	if err != nil {
		return nil, fmt.Errorf("create shm backing temp file: %w", err)
	}
	// Unlink immediately so the backing file disappears automatically when closed/killed.
	_ = os.Remove(f.Name())
	if err := f.Truncate(int64(size)); err != nil {
		_ = f.Close()
		return nil, fmt.Errorf("truncate shm backing (%d bytes): %w", size, err)
	}
	return f, nil
}

func createCtrlSocketPair() (parent *os.File, child *os.File, err error) {
	fds, err := unix.Socketpair(unix.AF_UNIX, unix.SOCK_STREAM, 0)
	if err != nil {
		return nil, nil, fmt.Errorf("socketpair: %w", err)
	}
	unix.CloseOnExec(fds[0])
	unix.CloseOnExec(fds[1])
	_ = unix.SetsockoptInt(fds[0], unix.SOL_SOCKET, unix.SO_SNDBUF, 256*1024)
	_ = unix.SetsockoptInt(fds[0], unix.SOL_SOCKET, unix.SO_RCVBUF, 256*1024)
	_ = unix.SetsockoptInt(fds[1], unix.SOL_SOCKET, unix.SO_SNDBUF, 256*1024)
	_ = unix.SetsockoptInt(fds[1], unix.SOL_SOCKET, unix.SO_RCVBUF, 256*1024)
	if err := syscall.SetNonblock(fds[0], true); err != nil {
		_ = unix.Close(fds[0])
		_ = unix.Close(fds[1])
		return nil, nil, fmt.Errorf("setnonblock parent ctrl fd: %w", err)
	}
	return os.NewFile(uintptr(fds[0]), "harogic-usb-ctrl-parent"),
		os.NewFile(uintptr(fds[1]), "harogic-usb-ctrl-child"), nil
}
