//go:build darwin || linux

package main

import (
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"syscall"
	"unsafe"

	"github.com/ebitengine/purego"
	"golang.org/x/sys/unix"
)

type usbAPI struct {
	init                         func(ctx *uintptr) int32
	exit                         func(ctx uintptr)
	getDeviceList                func(ctx uintptr, list *uintptr) int
	freeDeviceList               func(list uintptr, unref int32)
	refDevice                    func(dev uintptr) uintptr
	unrefDevice                  func(dev uintptr)
	getBusNumber                 func(dev uintptr) uint8
	getDeviceAddress             func(dev uintptr) uint8
	getDeviceSpeed               func(dev uintptr) int32
	getDeviceDescriptor          func(dev uintptr, desc *libusbDeviceDescriptor) int32
	getConfigDescriptor          func(dev uintptr, idx uint8, cfg *uintptr) int32
	freeConfigDescriptor         func(cfg uintptr)
	open                         func(dev uintptr, handle *uintptr) int32
	close                        func(handle uintptr)
	getConfiguration             func(handle uintptr, cfg *int32) int32
	setConfiguration             func(handle uintptr, cfg int32) int32
	claimInterface               func(handle uintptr, iface int32) int32
	releaseInterface             func(handle uintptr, iface int32) int32
	setInterfaceAltSetting       func(handle uintptr, iface, alt int32) int32
	clearHalt                    func(handle uintptr, ep uint8) int32
	resetDevice                  func(handle uintptr) int32
	kernelDriverActive           func(handle uintptr, iface int32) int32
	detachKernelDriver           func(handle uintptr, iface int32) int32
	attachKernelDriver           func(handle uintptr, iface int32) int32
	getStringDescriptorASCII     func(handle uintptr, idx uint8, data uintptr, length int32) int32
	controlTransfer              func(handle uintptr, bmReqType, bReq uint8, wVal, wIdx uint16, data uintptr, wLen uint16, timeout uint32) int32
	allocTransfer                func(isoPackets int32) uintptr
	freeTransfer                 func(xfer uintptr)
	submitTransfer               func(xfer uintptr) int32
	cancelTransfer               func(xfer uintptr) int32
	handleEventsTimeoutCompleted func(ctx uintptr, tv uintptr, completed *int32) int32
	interruptEventHandler        func(ctx uintptr)
}

func loadLibUSB() (*usbAPI, error) {
	exePath, _ := os.Executable()
	if resolved, err := filepath.EvalSymlinks(exePath); err == nil {
		exePath = resolved
	}
	exeDir := filepath.Dir(exePath)

	var candidates []string
	if runtime.GOOS == "darwin" {
		candidates = []string{
			filepath.Join(exeDir, "libusb-1.0.0.dylib"),
			filepath.Join(exeDir, "libusb-1.0.dylib"),
			"/opt/homebrew/lib/libusb-1.0.0.dylib",
			"/usr/local/lib/libusb-1.0.0.dylib",
			"libusb-1.0.0.dylib",
		}
	} else {
		candidates = []string{
			filepath.Join(exeDir, "libusb-1.0.so.0"),
			"libusb-1.0.so.0",
			"/usr/lib/libusb-1.0.so.0",
			"/usr/lib/x86_64-linux-gnu/libusb-1.0.so.0",
			"/usr/lib/aarch64-linux-gnu/libusb-1.0.so.0",
		}
	}

	var lib uintptr
	var lastErr error
	for _, p := range candidates {
		h, err := purego.Dlopen(p, purego.RTLD_NOW|purego.RTLD_GLOBAL)
		if err == nil {
			lib = h
			break
		}
		lastErr = err
	}
	if lib == 0 {
		return nil, fmt.Errorf("dlopen libusb-1.0 failed (last error: %v)", lastErr)
	}

	api := &usbAPI{}
	purego.RegisterLibFunc(&api.init, lib, "libusb_init")
	purego.RegisterLibFunc(&api.exit, lib, "libusb_exit")
	purego.RegisterLibFunc(&api.getDeviceList, lib, "libusb_get_device_list")
	purego.RegisterLibFunc(&api.freeDeviceList, lib, "libusb_free_device_list")
	purego.RegisterLibFunc(&api.refDevice, lib, "libusb_ref_device")
	purego.RegisterLibFunc(&api.unrefDevice, lib, "libusb_unref_device")
	purego.RegisterLibFunc(&api.getBusNumber, lib, "libusb_get_bus_number")
	purego.RegisterLibFunc(&api.getDeviceAddress, lib, "libusb_get_device_address")
	purego.RegisterLibFunc(&api.getDeviceSpeed, lib, "libusb_get_device_speed")
	purego.RegisterLibFunc(&api.getDeviceDescriptor, lib, "libusb_get_device_descriptor")
	purego.RegisterLibFunc(&api.getConfigDescriptor, lib, "libusb_get_config_descriptor")
	purego.RegisterLibFunc(&api.freeConfigDescriptor, lib, "libusb_free_config_descriptor")
	purego.RegisterLibFunc(&api.open, lib, "libusb_open")
	purego.RegisterLibFunc(&api.close, lib, "libusb_close")
	purego.RegisterLibFunc(&api.getConfiguration, lib, "libusb_get_configuration")
	purego.RegisterLibFunc(&api.setConfiguration, lib, "libusb_set_configuration")
	purego.RegisterLibFunc(&api.claimInterface, lib, "libusb_claim_interface")
	purego.RegisterLibFunc(&api.releaseInterface, lib, "libusb_release_interface")
	purego.RegisterLibFunc(&api.setInterfaceAltSetting, lib, "libusb_set_interface_alt_setting")
	purego.RegisterLibFunc(&api.clearHalt, lib, "libusb_clear_halt")
	purego.RegisterLibFunc(&api.resetDevice, lib, "libusb_reset_device")
	purego.RegisterLibFunc(&api.kernelDriverActive, lib, "libusb_kernel_driver_active")
	purego.RegisterLibFunc(&api.detachKernelDriver, lib, "libusb_detach_kernel_driver")
	purego.RegisterLibFunc(&api.attachKernelDriver, lib, "libusb_attach_kernel_driver")
	purego.RegisterLibFunc(&api.getStringDescriptorASCII, lib, "libusb_get_string_descriptor_ascii")
	purego.RegisterLibFunc(&api.controlTransfer, lib, "libusb_control_transfer")
	purego.RegisterLibFunc(&api.allocTransfer, lib, "libusb_alloc_transfer")
	purego.RegisterLibFunc(&api.freeTransfer, lib, "libusb_free_transfer")
	purego.RegisterLibFunc(&api.submitTransfer, lib, "libusb_submit_transfer")
	purego.RegisterLibFunc(&api.cancelTransfer, lib, "libusb_cancel_transfer")
	purego.RegisterLibFunc(&api.handleEventsTimeoutCompleted, lib, "libusb_handle_events_timeout_completed")
	purego.RegisterLibFunc(&api.interruptEventHandler, lib, "libusb_interrupt_event_handler")
	return api, nil
}

func makeTransferCallback(fn func(xfer uintptr) uintptr) uintptr {
	return purego.NewCallback(fn)
}

type cTimeval struct {
	Sec  int64
	Usec int64 // on little-endian darwin arm64, int32 Usec + 4B pad has identical layout for 200000
}

func (a *usbAPI) handleEvents200ms(ctx uintptr, completed *int32) {
	tv := cTimeval{Sec: 0, Usec: 200000}
	a.handleEventsTimeoutCompleted(ctx, uintptr(unsafe.Pointer(&tv)), completed)
}

func mmapSHM(fd int, size int) ([]byte, error) {
	data, err := unix.Mmap(fd, 0, size, unix.PROT_READ|unix.PROT_WRITE, unix.MAP_SHARED)
	if err != nil {
		return nil, err
	}
	_ = unix.Close(fd)
	return data, nil
}

func munmapSHM(data []byte) {
	if len(data) > 0 {
		_ = unix.Munmap(data)
	}
}

func openCtrlStream(fd int) (io.ReadWriteCloser, error) {
	if err := syscall.SetNonblock(fd, true); err != nil {
		return nil, err
	}
	return os.NewFile(uintptr(fd), "harogic-usb-ctrl"), nil
}

func listenUnix(path string) (net.Listener, error) {
	_ = os.Remove(path)
	ln, err := net.Listen("unix", path)
	if err != nil {
		return nil, err
	}
	_ = os.Chmod(path, 0o600)
	return ln, nil
}

func tuneSocket(c net.Conn) {
	if tc, ok := c.(*net.TCPConn); ok {
		_ = tc.SetNoDelay(true)
		_ = tc.SetReadBuffer(1024 * 1024)
		_ = tc.SetWriteBuffer(1024 * 1024)
	}
	if uc, ok := c.(*net.UnixConn); ok {
		_ = uc.SetReadBuffer(1024 * 1024)
		_ = uc.SetWriteBuffer(1024 * 1024)
	}
}

var darwinSetQoS func(qosClass uint32, relPrio int32) int32

func init() {
	if runtime.GOOS == "darwin" {
		if lib, err := purego.Dlopen("/usr/lib/libSystem.B.dylib", purego.RTLD_LAZY); err == nil {
			purego.RegisterLibFunc(&darwinSetQoS, lib, "pthread_set_qos_class_self_np")
		}
	}
}

// setHighQoS requests P-core / interactive scheduling for USB I/O OS threads on macOS.
func setHighQoS() {
	if darwinSetQoS != nil {
		// QOS_CLASS_USER_INTERACTIVE = 0x21, relative_priority = 0
		_ = darwinSetQoS(0x21, 0)
	}
}
