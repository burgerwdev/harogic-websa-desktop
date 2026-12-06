//go:build linux

package usbshm

import (
	"fmt"
	"os"
	"syscall"

	"golang.org/x/sys/unix"
)

func createSHMBacking(size uint64) (*os.File, error) {
	fd, err := unix.MemfdCreate("harogic-usb-shm", unix.MFD_CLOEXEC|unix.MFD_ALLOW_SEALING)
	if err != nil {
		return nil, fmt.Errorf("memfd_create: %w", err)
	}
	if err := unix.Ftruncate(fd, int64(size)); err != nil {
		_ = unix.Close(fd)
		return nil, fmt.Errorf("ftruncate memfd (%d bytes): %w", size, err)
	}
	if _, err := unix.FcntlInt(uintptr(fd), unix.F_ADD_SEALS, unix.F_SEAL_SHRINK); err != nil {
		_ = unix.Close(fd)
		return nil, fmt.Errorf("F_ADD_SEALS(F_SEAL_SHRINK): %w", err)
	}
	return os.NewFile(uintptr(fd), "harogic-usb-shm"), nil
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
