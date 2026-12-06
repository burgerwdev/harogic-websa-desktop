//go:build windows

package main

import (
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"syscall"
	"unsafe"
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
	exeDir := filepath.Dir(exePath)

	candidates := []string{
		filepath.Join(exeDir, "libusb-1.0.dll"),
		"libusb-1.0.dll",
	}
	var dll *syscall.LazyDLL
	var lastErr error
	for _, p := range candidates {
		d := syscall.NewLazyDLL(p)
		if err := d.Load(); err == nil {
			dll = d
			break
		} else {
			lastErr = err
		}
	}
	if dll == nil {
		return nil, fmt.Errorf("LoadLibrary libusb-1.0.dll failed: %v", lastErr)
	}

	proc := func(name string) *syscall.LazyProc { return dll.NewProc(name) }
	pInit := proc("libusb_init")
	pExit := proc("libusb_exit")
	pGetDevList := proc("libusb_get_device_list")
	pFreeDevList := proc("libusb_free_device_list")
	pRefDev := proc("libusb_ref_device")
	pUnrefDev := proc("libusb_unref_device")
	pGetBus := proc("libusb_get_bus_number")
	pGetAddr := proc("libusb_get_device_address")
	pGetSpeed := proc("libusb_get_device_speed")
	pGetDevDesc := proc("libusb_get_device_descriptor")
	pGetCfgDesc := proc("libusb_get_config_descriptor")
	pFreeCfgDesc := proc("libusb_free_config_descriptor")
	pOpen := proc("libusb_open")
	pClose := proc("libusb_close")
	pGetCfg := proc("libusb_get_configuration")
	pSetCfg := proc("libusb_set_configuration")
	pClaim := proc("libusb_claim_interface")
	pRelease := proc("libusb_release_interface")
	pSetAlt := proc("libusb_set_interface_alt_setting")
	pClearHalt := proc("libusb_clear_halt")
	pResetDev := proc("libusb_reset_device")
	pKdrvAct := proc("libusb_kernel_driver_active")
	pKdrvDet := proc("libusb_detach_kernel_driver")
	pKdrvAtt := proc("libusb_attach_kernel_driver")
	pGetStr := proc("libusb_get_string_descriptor_ascii")
	pCtrl := proc("libusb_control_transfer")
	pAllocXfer := proc("libusb_alloc_transfer")
	pFreeXfer := proc("libusb_free_transfer")
	pSubmitXfer := proc("libusb_submit_transfer")
	pCancelXfer := proc("libusb_cancel_transfer")
	pHandleEv := proc("libusb_handle_events_timeout_completed")
	pIntEv := proc("libusb_interrupt_event_handler")

	return &usbAPI{
		init: func(ctx *uintptr) int32 {
			r, _, _ := pInit.Call(uintptr(unsafe.Pointer(ctx)))
			return int32(r)
		},
		exit: func(ctx uintptr) {
			_, _, _ = pExit.Call(ctx)
		},
		getDeviceList: func(ctx uintptr, list *uintptr) int {
			r, _, _ := pGetDevList.Call(ctx, uintptr(unsafe.Pointer(list)))
			return int(r)
		},
		freeDeviceList: func(list uintptr, unref int32) {
			_, _, _ = pFreeDevList.Call(list, uintptr(unref))
		},
		refDevice: func(dev uintptr) uintptr {
			r, _, _ := pRefDev.Call(dev)
			return r
		},
		unrefDevice: func(dev uintptr) {
			_, _, _ = pUnrefDev.Call(dev)
		},
		getBusNumber: func(dev uintptr) uint8 {
			r, _, _ := pGetBus.Call(dev)
			return uint8(r)
		},
		getDeviceAddress: func(dev uintptr) uint8 {
			r, _, _ := pGetAddr.Call(dev)
			return uint8(r)
		},
		getDeviceSpeed: func(dev uintptr) int32 {
			r, _, _ := pGetSpeed.Call(dev)
			return int32(r)
		},
		getDeviceDescriptor: func(dev uintptr, desc *libusbDeviceDescriptor) int32 {
			r, _, _ := pGetDevDesc.Call(dev, uintptr(unsafe.Pointer(desc)))
			return int32(r)
		},
		getConfigDescriptor: func(dev uintptr, idx uint8, cfg *uintptr) int32 {
			r, _, _ := pGetCfgDesc.Call(dev, uintptr(idx), uintptr(unsafe.Pointer(cfg)))
			return int32(r)
		},
		freeConfigDescriptor: func(cfg uintptr) {
			_, _, _ = pFreeCfgDesc.Call(cfg)
		},
		open: func(dev uintptr, handle *uintptr) int32 {
			r, _, _ := pOpen.Call(dev, uintptr(unsafe.Pointer(handle)))
			return int32(r)
		},
		close: func(handle uintptr) {
			_, _, _ = pClose.Call(handle)
		},
		getConfiguration: func(handle uintptr, cfg *int32) int32 {
			r, _, _ := pGetCfg.Call(handle, uintptr(unsafe.Pointer(cfg)))
			return int32(r)
		},
		setConfiguration: func(handle uintptr, cfg int32) int32 {
			r, _, _ := pSetCfg.Call(handle, uintptr(cfg))
			return int32(r)
		},
		claimInterface: func(handle uintptr, iface int32) int32 {
			r, _, _ := pClaim.Call(handle, uintptr(iface))
			return int32(r)
		},
		releaseInterface: func(handle uintptr, iface int32) int32 {
			r, _, _ := pRelease.Call(handle, uintptr(iface))
			return int32(r)
		},
		setInterfaceAltSetting: func(handle uintptr, iface, alt int32) int32 {
			r, _, _ := pSetAlt.Call(handle, uintptr(iface), uintptr(alt))
			return int32(r)
		},
		clearHalt: func(handle uintptr, ep uint8) int32 {
			r, _, _ := pClearHalt.Call(handle, uintptr(ep))
			return int32(r)
		},
		resetDevice: func(handle uintptr) int32 {
			r, _, _ := pResetDev.Call(handle)
			return int32(r)
		},
		kernelDriverActive: func(handle uintptr, iface int32) int32 {
			r, _, _ := pKdrvAct.Call(handle, uintptr(iface))
			return int32(r)
		},
		detachKernelDriver: func(handle uintptr, iface int32) int32 {
			r, _, _ := pKdrvDet.Call(handle, uintptr(iface))
			return int32(r)
		},
		attachKernelDriver: func(handle uintptr, iface int32) int32 {
			r, _, _ := pKdrvAtt.Call(handle, uintptr(iface))
			return int32(r)
		},
		getStringDescriptorASCII: func(handle uintptr, idx uint8, data uintptr, length int32) int32 {
			r, _, _ := pGetStr.Call(handle, uintptr(idx), data, uintptr(length))
			return int32(r)
		},
		controlTransfer: func(handle uintptr, bmReqType, bReq uint8, wVal, wIdx uint16, data uintptr, wLen uint16, timeout uint32) int32 {
			r, _, _ := pCtrl.Call(handle, uintptr(bmReqType), uintptr(bReq), uintptr(wVal), uintptr(wIdx), data, uintptr(wLen), uintptr(timeout))
			return int32(r)
		},
		allocTransfer: func(isoPackets int32) uintptr {
			r, _, _ := pAllocXfer.Call(uintptr(isoPackets))
			return r
		},
		freeTransfer: func(xfer uintptr) {
			_, _, _ = pFreeXfer.Call(xfer)
		},
		submitTransfer: func(xfer uintptr) int32 {
			r, _, _ := pSubmitXfer.Call(xfer)
			return int32(r)
		},
		cancelTransfer: func(xfer uintptr) int32 {
			r, _, _ := pCancelXfer.Call(xfer)
			return int32(r)
		},
		handleEventsTimeoutCompleted: func(ctx uintptr, tv uintptr, completed *int32) int32 {
			r, _, _ := pHandleEv.Call(ctx, tv, uintptr(unsafe.Pointer(completed)))
			return int32(r)
		},
		interruptEventHandler: func(ctx uintptr) {
			_, _, _ = pIntEv.Call(ctx)
		},
	}, nil
}

func makeTransferCallback(fn func(xfer uintptr) uintptr) uintptr {
	return syscall.NewCallback(fn)
}

// WinSock struct timeval uses 32-bit long on Windows LLP64 (8 bytes total).
type cTimeval struct {
	Sec  int32
	Usec int32
}

func (a *usbAPI) handleEvents200ms(ctx uintptr, completed *int32) {
	tv := cTimeval{Sec: 0, Usec: 200000}
	a.handleEventsTimeoutCompleted(ctx, uintptr(unsafe.Pointer(&tv)), completed)
}

func mmapSHM(int, int) ([]byte, error) {
	return nil, errors.New("shm-fd not supported on Windows")
}

func munmapSHM([]byte) {}

func openCtrlStream(int) (io.ReadWriteCloser, error) {
	return nil, errors.New("ctrl-fd not supported on Windows")
}

func listenUnix(string) (net.Listener, error) {
	return nil, errors.New("unix sockets not supported on Windows; use --tcp")
}

func tuneSocket(c net.Conn) {
	if tc, ok := c.(*net.TCPConn); ok {
		_ = tc.SetNoDelay(true)
		_ = tc.SetReadBuffer(1024 * 1024)
		_ = tc.SetWriteBuffer(1024 * 1024)
	}
}

func setHighQoS() {}
