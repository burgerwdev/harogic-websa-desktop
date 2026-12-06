package usbshm

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	gvcontext "z.gfire.dev/gvx/pkg/context"
	"z.gfire.dev/gvx/pkg/errors/linuxerr"
	"z.gfire.dev/gvx/pkg/gvx"
	"z.gfire.dev/gvx/pkg/gvx/shm"
	"z.gfire.dev/gvx/pkg/sentry/fsimpl/sys"
	"z.gfire.dev/gvx/pkg/sentry/kernel/auth"
	"z.gfire.dev/gvx/pkg/sentry/memmap"
	"z.gfire.dev/gvx/pkg/sentry/vfs"
	"z.gfire.dev/gvx/pkg/usermem"
	"z.gfire.dev/gvx/pkg/waiter"
)

const (
	deviceMajor   = 226
	deviceMinor   = 130
	devicePath    = "harogic-usb-shm"
	maxRxBufBytes = 4 * 1024 * 1024

	protoMagic     uint32 = 0x48555342 // "HUSB"
	protoVer       uint16 = 1
	opResetSession uint16 = 20
	flagReply      uint16 = 0x0001
	hdrSize               = 32
)

// Extension exposes a zero-copy shared-memory USB bridge character device
// (/dev/harogic-usb-shm) backed by a pre-lockdown harogic-usb-proxy helper.
type Extension struct {
	HelperPath string
	SHMSize    uint64
	Verbose    bool
}

var _ gvx.Extension = (*Extension)(nil)

func (*Extension) Name() string {
	return "harogic-usb-shm"
}

func (e *Extension) Validate(env gvx.ValidationEnv) error {
	if env.GOOS == "windows" {
		return fmt.Errorf("harogic-usb-shm: %w (use TCP bridge on Windows)", shm.ErrUnsupportedBackend)
	}
	if e.HelperPath == "" {
		return errors.New("harogic-usb-shm: helper path is empty")
	}
	if _, err := os.Stat(e.HelperPath); err != nil {
		return fmt.Errorf("harogic-usb-shm: helper %q: %w", e.HelperPath, err)
	}
	return nil
}

func (e *Extension) OpenPreLockdown(ctx context.Context, env gvx.PreLockdownEnv) (gvx.BoundExtension, error) {
	size := e.SHMSize
	if size == 0 {
		size = DefaultSHMSize
	}
	align := env.HostMappingAlign
	if align == 0 {
		align = 4096
	}
	if rem := size % align; rem != 0 {
		size += align - rem
	}

	shmFile, err := createSHMBacking(size)
	if err != nil {
		return nil, err
	}

	region, err := env.SharedMemory.ImportFD(int(shmFile.Fd()), 0, size, true)
	if err != nil {
		_ = shmFile.Close()
		return nil, fmt.Errorf("import usb shm region (%d bytes): %w", size, err)
	}

	parentCtrl, childCtrl, err := createCtrlSocketPair()
	if err != nil {
		region.Release()
		_ = shmFile.Close()
		return nil, err
	}

	args := []string{
		"--shm-fd", "3",
		"--ctrl-fd", "4",
		"--shm-size", strconv.FormatUint(size, 10),
	}
	if e.Verbose {
		args = append(args, "-v")
	}

	helper, err := env.SpawnHelper(ctx, gvx.HelperSpec{
		Name:       "harogic-usb-proxy",
		Path:       e.HelperPath,
		Args:       args,
		ExtraFiles: []*os.File{shmFile, childCtrl},
		Stdout:     os.Stderr,
		Stderr:     os.Stderr,
	})
	// Parent no longer needs childCtrl or original shmFile (ImportFD holds its own mapping/dupFD).
	_ = childCtrl.Close()
	_ = shmFile.Close()
	if err != nil {
		_ = parentCtrl.Close()
		region.Release()
		return nil, err
	}

	b := &boundExtension{
		region:  region,
		shmSize: size,
		ctrl:    parentCtrl,
		helper:  helper,
		rxBuf:   make([]byte, 0, 64*1024),
	}
	b.rxSpaceCond = sync.NewCond(&b.mu)
	go b.readerLoop()
	return b, nil
}

type boundExtension struct {
	region  *shm.ImportedRegion
	shmSize uint64
	ctrl    *os.File
	helper  *gvx.HelperProcess

	writeMu sync.Mutex

	mu             sync.Mutex
	rxSpaceCond    *sync.Cond
	rxSpaceWaiters int
	wq             waiter.Queue
	activeFD      *usbShmFD
	rxBuf         []byte
	rxOff         int
	rxClosed      bool
	drainingReset bool
	resetSeq      uint32
	resetReqID    uint32
	resetMarker   [hdrSize]byte
	drainBuf      []byte
	resetDone     chan struct{}

	bytesRead    atomic.Uint64
	bytesWritten atomic.Uint64
	opens        atomic.Uint64
}

var _ gvx.BoundExtension = (*boundExtension)(nil)

func (*boundExtension) NeedsHelperSpawn() bool                  { return true }
func (*boundExtension) LockdownRequirements() gvx.ExtensionLockdown { return gvx.ExtensionLockdown{} }
func (*boundExtension) CheckpointPolicy() gvx.CheckpointPolicy  { return gvx.CheckpointUnsupported }
func (*boundExtension) SysfsTopologies() []sys.TopologyAddition { return nil }

func (b *boundExtension) AttachKernel(_ context.Context, kenv *gvx.KernelEnv) error {
	return kenv.VFS.RegisterDevice(vfs.CharDevice, deviceMajor, deviceMinor, &usbShmDevice{bound: b}, &vfs.RegisterDeviceOptions{
		GroupName: "harogic-usb-shm",
		Pathname:  devicePath,
		FilePerms: 0o666,
	})
}

func (b *boundExtension) AbortPending() {
	b.mu.Lock()
	b.rxClosed = true
	if b.drainingReset && b.resetDone != nil {
		close(b.resetDone)
		b.resetDone = nil
		b.drainingReset = false
	}
	b.rxSpaceCond.Broadcast()
	b.wq.Notify(waiter.ReadableEvents | waiter.EventHUp)
	b.mu.Unlock()

	if b.ctrl != nil {
		_ = b.ctrl.Close()
	}
}

func (b *boundExtension) Close(guestUnmapped bool) error {
	b.AbortPending()
	var errs []error
	if b.helper != nil {
		if err := b.helper.Close(); err != nil {
			errs = append(errs, err)
		}
	}
	if guestUnmapped && b.region != nil {
		b.region.Release()
	}
	return errors.Join(errs...)
}

func (b *boundExtension) Inspect() (json.RawMessage, error) {
	info := map[string]any{
		"device":     "/dev/" + devicePath,
		"shm_bytes":  b.shmSize,
		"helper_pid": b.helper.PID(),
	}
	return json.Marshal(info)
}

func (b *boundExtension) Stats() (json.RawMessage, error) {
	st := map[string]any{
		"ctrl_bytes_read":    b.bytesRead.Load(),
		"ctrl_bytes_written": b.bytesWritten.Load(),
		"opens":              b.opens.Load(),
	}
	return json.Marshal(st)
}

func buildResetHeader(reqID uint32, isReply bool) [hdrSize]byte {
	var h [hdrSize]byte
	binary.LittleEndian.PutUint32(h[0:4], protoMagic)
	binary.LittleEndian.PutUint16(h[4:6], protoVer)
	binary.LittleEndian.PutUint16(h[6:8], opResetSession)
	if isReply {
		binary.LittleEndian.PutUint16(h[8:10], flagReply)
	}
	binary.LittleEndian.PutUint32(h[12:16], reqID)
	return h
}

func (b *boundExtension) readerLoop() {
	tmp := make([]byte, 32*1024)
	for {
		n, err := b.ctrl.Read(tmp)
		b.mu.Lock()
		if n > 0 {
			b.bytesRead.Add(uint64(n))
			if b.drainingReset {
				b.drainBuf = append(b.drainBuf, tmp[:n]...)
				if idx := bytes.Index(b.drainBuf, b.resetMarker[:]); idx >= 0 {
					rem := b.drainBuf[idx+hdrSize:]
					b.rxBuf = b.rxBuf[:0]
					b.rxOff = 0
					if len(rem) > 0 {
						b.rxBuf = append(b.rxBuf, rem...)
					}
					b.drainBuf = nil
					b.drainingReset = false
					if b.resetDone != nil {
						close(b.resetDone)
						b.resetDone = nil
					}
				} else if len(b.drainBuf) > hdrSize-1 {
					keep := b.drainBuf[len(b.drainBuf)-(hdrSize-1):]
					copy(b.drainBuf[:hdrSize-1], keep)
					b.drainBuf = b.drainBuf[:hdrSize-1]
				}
			} else if !b.rxClosed {
				for len(b.rxBuf)-b.rxOff >= maxRxBufBytes && !b.rxClosed && !b.drainingReset {
					b.rxSpaceWaiters++
					b.rxSpaceCond.Wait()
					b.rxSpaceWaiters--
				}
				if !b.rxClosed && !b.drainingReset {
					wasEmpty := b.rxOff == len(b.rxBuf)
					if wasEmpty {
						b.rxBuf = b.rxBuf[:0]
						b.rxOff = 0
					} else if b.rxOff > 65536 {
						rem := copy(b.rxBuf, b.rxBuf[b.rxOff:])
						b.rxBuf = b.rxBuf[:rem]
						b.rxOff = 0
					}
					b.rxBuf = append(b.rxBuf, tmp[:n]...)
					if wasEmpty {
						b.wq.Notify(waiter.ReadableEvents)
					}
				}
			}
		}
		if err != nil {
			b.rxClosed = true
			if b.drainingReset && b.resetDone != nil {
				close(b.resetDone)
				b.resetDone = nil
				b.drainingReset = false
			}
			b.rxSpaceCond.Broadcast()
			b.wq.Notify(waiter.ReadableEvents | waiter.EventHUp)
			b.mu.Unlock()
			return
		}
		b.mu.Unlock()
	}
}

func (b *boundExtension) writeAll(data []byte) error {
	b.writeMu.Lock()
	defer b.writeMu.Unlock()
	for len(data) > 0 {
		n, err := b.ctrl.Write(data)
		if n > 0 {
			b.bytesWritten.Add(uint64(n))
			data = data[n:]
		}
		if err != nil {
			return err
		}
	}
	return nil
}

type usbShmDevice struct {
	bound *boundExtension
}

func (d *usbShmDevice) Open(ctx gvcontext.Context, mnt *vfs.Mount, vfsd *vfs.Dentry, opts vfs.OpenOptions) (*vfs.FileDescription, error) {
	b := d.bound
	b.mu.Lock()
	if b.rxClosed {
		b.mu.Unlock()
		return nil, linuxerr.ENODEV
	}
	if b.activeFD != nil || b.drainingReset {
		b.mu.Unlock()
		return nil, linuxerr.EBUSY
	}
	fd := &usbShmFD{bound: b}
	if err := fd.vfsfd.Init(fd, opts.Flags, auth.CredentialsFromContext(ctx), mnt, vfsd, &vfs.FileDescriptionOptions{
		UseDentryMetadata: true,
		SpecialFile:       true,
	}); err != nil {
		b.mu.Unlock()
		return nil, err
	}
	b.activeFD = fd
	b.opens.Add(1)
	b.mu.Unlock()
	return &fd.vfsfd, nil
}

type usbShmFD struct {
	vfsfd vfs.FileDescription
	vfs.FileDescriptionDefaultImpl
	vfs.DentryMetadataFileDescriptionImpl
	vfs.NoLockFD

	bound *boundExtension
}

func (fd *usbShmFD) Release(_ gvcontext.Context) {
	b := fd.bound
	b.mu.Lock()
	if b.activeFD != fd {
		b.mu.Unlock()
		return
	}
	b.activeFD = nil
	b.rxBuf = b.rxBuf[:0]
	b.rxOff = 0
	b.rxSpaceCond.Broadcast()
	if b.rxClosed {
		b.mu.Unlock()
		return
	}
	b.resetSeq++
	reqID := 0xF0000000 | b.resetSeq
	b.drainingReset = true
	b.resetReqID = reqID
	b.resetMarker = buildResetHeader(reqID, true)
	b.drainBuf = nil
	doneCh := make(chan struct{})
	b.resetDone = doneCh
	b.mu.Unlock()

	reqHdr := buildResetHeader(reqID, false)
	if err := b.writeAll(reqHdr[:]); err != nil {
		b.mu.Lock()
		if b.drainingReset && b.resetDone == doneCh {
			b.drainingReset = false
			b.resetDone = nil
		}
		b.mu.Unlock()
		return
	}

	select {
	case <-doneCh:
	case <-time.After(3 * time.Second):
		b.mu.Lock()
		if b.drainingReset && b.resetDone == doneCh {
			b.drainingReset = false
			b.resetDone = nil
		}
		b.mu.Unlock()
	}
}

func (fd *usbShmFD) ConfigureMMap(_ gvcontext.Context, opts *memmap.MMapOpts) error {
	if err := fd.bound.region.ConfigureMMap(opts); err != nil {
		return err
	}
	return vfs.GenericConfigureMMap(&fd.vfsfd, fd.bound.region, opts)
}

func (fd *usbShmFD) Read(ctx gvcontext.Context, dst usermem.IOSequence, _ vfs.ReadOptions) (int64, error) {
	if dst.NumBytes() == 0 {
		return 0, nil
	}
	b := fd.bound
	b.mu.Lock()
	if b.activeFD != fd {
		b.mu.Unlock()
		return 0, nil
	}
	avail := len(b.rxBuf) - b.rxOff
	if avail == 0 {
		closed := b.rxClosed
		b.mu.Unlock()
		if closed {
			return 0, nil
		}
		return 0, linuxerr.ErrWouldBlock
	}
	want := int(dst.NumBytes())
	if want > avail {
		want = avail
	}
	// Copy out under lock? Better: copy small control frames into stack/temp slice so
	// we never hold b.mu across CopyOut page faults!
	var stackBuf [4096]byte
	var chunk []byte
	if want <= len(stackBuf) {
		chunk = stackBuf[:want]
	} else {
		chunk = make([]byte, want)
	}
	copy(chunk, b.rxBuf[b.rxOff:b.rxOff+want])
	b.rxOff += want
	if b.rxOff == len(b.rxBuf) {
		b.rxBuf = b.rxBuf[:0]
		b.rxOff = 0
	}
	if b.rxSpaceWaiters > 0 {
		b.rxSpaceCond.Signal()
	}
	b.mu.Unlock()

	n, err := dst.CopyOut(ctx, chunk)
	return int64(n), err
}

func (fd *usbShmFD) Write(ctx gvcontext.Context, src usermem.IOSequence, _ vfs.WriteOptions) (int64, error) {
	total := src.NumBytes()
	if total == 0 {
		return 0, nil
	}
	if total > 4*1024*1024 {
		return 0, linuxerr.EINVAL
	}
	var stackBuf [512]byte
	var buf []byte
	if total <= int64(len(stackBuf)) {
		buf = stackBuf[:total]
	} else {
		buf = make([]byte, total)
	}
	n, err := src.CopyIn(ctx, buf)
	if n == 0 && err != nil {
		return 0, err
	}
	if werr := fd.bound.writeAll(buf[:n]); werr != nil {
		return 0, linuxerr.EPIPE
	}
	return int64(n), err
}

func (fd *usbShmFD) Readiness(mask waiter.EventMask) waiter.EventMask {
	b := fd.bound
	b.mu.Lock()
	var ready waiter.EventMask = waiter.WritableEvents
	if b.activeFD != fd || b.rxClosed {
		ready |= waiter.ReadableEvents | waiter.EventHUp
	} else if len(b.rxBuf)-b.rxOff > 0 {
		ready |= waiter.ReadableEvents
	}
	b.mu.Unlock()
	return ready & mask
}

func (fd *usbShmFD) EventRegister(e *waiter.Entry) error {
	fd.bound.wq.EventRegister(e)
	return nil
}

func (fd *usbShmFD) EventUnregister(e *waiter.Entry) {
	fd.bound.wq.EventUnregister(e)
}

func (*usbShmFD) Epollable() bool {
	return true
}
