package main

import (
	"bufio"
	"encoding/binary"
	"flag"
	"fmt"
	"io"
	"net"
	"os"
	"os/signal"
	"runtime"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
	"unsafe"
)

type devSlot struct {
	devID uint32
	dev   uintptr
}

type handleSlot struct {
	handleID    uint32
	h           uintptr
	claimedMask uint32
}

type inflightXfer struct {
	token    uintptr
	reqID    uint32
	handleID uint32
	isIn     bool
	shmSlot  int
	xferPtr  uintptr
	buf      []byte
	pinner   runtime.Pinner
	conn     *connState
}

type xferDone struct {
	token   uintptr
	xferPtr uintptr
	status  int32
	actual  int32
}

type ringSlotState struct {
	xferPtr  uintptr
	reqID    uint32
	handleID uint32
	active   atomic.Uint32
	conn     *connState
}

type connState struct {
	rw           io.ReadWriteCloser
	isDirectCtrl bool
	authed       bool

	writeMu sync.Mutex
	closed  bool

	stateMu      sync.Mutex
	drainCond    *sync.Cond
	nextDevID    uint32
	devs         []devSlot
	nextHandleID uint32
	handles      [32]handleSlot
	inflight     map[uintptr]*inflightXfer

	// Lock-free SHM ring state (enabled when guest negotiates flagSHMRing)
	ringEnabled  bool
	ring         *shmRing
	ringInflight atomic.Int32
	ringStopOnce sync.Once
	ringStopCh   chan struct{}
	ringDoneCh   chan struct{}
	sqDoorbellCh chan struct{}
	sqActivityCh chan struct{}
	cqDoorbellCh chan struct{}
	cqMu         sync.Mutex // serializes rare immediate error CQEs with libusb callback
	fastHandles  [64]atomic.Uintptr
	stream       *bulkStreamEngine
}

var gRingSlots [64]ringSlotState

var (
	gAPI       *usbAPI
	gUSBCtx    uintptr
	gUSBStop   int32
	gToken     string
	gVerbose   bool
	gShmBase   []byte
	gShmSlots  uint32
	gCbPtr     uintptr
	gNextToken atomic.Uintptr
	gCompCh    = make(chan xferDone, 512)

	gRegMu sync.Mutex
	gReg   = make(map[uintptr]*inflightXfer)
)

func (c *connState) pushRingCQE(reqID, handleID uint32, status int32, actual uint32, slot uint32) {
	ring := c.ring
	c.cqMu.Lock()
	cqTail := ring.CQTail
	ring.CQ[cqTail&usbRingMask] = shmCQE{
		ReqID:        reqID,
		HandleID:     handleID,
		Status:       status,
		ActualLength: actual,
		ShmSlot:      slot,
	}
	// Full barrier (Swap) so GuestAsleep load cannot reorder before CQTail store.
	atomic.SwapUint32(&ring.CQTail, cqTail+1)
	c.cqMu.Unlock()

	if atomic.LoadUint32(&ring.GuestAsleep) != 0 {
		select {
		case c.cqDoorbellCh <- struct{}{}:
		default:
		}
	}
}

// onTransferComplete runs on the libusb event thread via C->Go FFI trampoline.
// For SHM ring transfers: O(1) zero-alloc CQE write directly to shared memory!
func onTransferComplete(xferPtr uintptr) uintptr {
	t := (*libusbTransfer)(unsafe.Pointer(xferPtr))
	if (t.UserData & streamTokenBase) != 0 {
		if st := gActiveStream.Load(); st != nil {
			st.onURBComplete(t.UserData, t.Status, t.ActualLength)
		}
		return 0
	}
	if (t.UserData & ringTokenBase) != 0 {
		slot := uint32(t.UserData & 0x3f)
		rs := &gRingSlots[slot]
		c := rs.conn
		reqID := rs.reqID
		handleID := rs.handleID
		rs.active.Store(0)
		if c != nil && c.ringEnabled {
			var actual uint32
			if t.ActualLength > 0 {
				actual = uint32(t.ActualLength)
			}
			c.ringInflight.Add(-1)
			c.pushRingCQE(reqID, handleID, t.Status, actual, slot)
			if atomic.LoadUint32(&c.ring.SQTail) != atomic.LoadUint32(&c.ring.SQHead) {
				select {
				case c.sqActivityCh <- struct{}{}:
				default:
				}
			}
		}
		return 0
	}
	gCompCh <- xferDone{
		token:   t.UserData,
		xferPtr: xferPtr,
		status:  t.Status,
		actual:  t.ActualLength,
	}
	return 0
}

func (c *connState) startSHMRing() {
	c.stopSHMRing()
	ring := (*shmRing)(unsafe.Pointer(&gShmBase[0]))
	// Zero header & indices cleanly
	*ring = shmRing{
		Magic:      usbRingMagic,
		Version:    1,
		RingSize:   usbRingSize,
		RingMask:   usbRingMask,
		HostAsleep: 1,
	}
	atomic.StoreUint32(&ring.Magic, usbRingMagic)

	c.ring = ring
	c.ringEnabled = true
	if c.stream == nil {
		c.stream = newBulkStreamEngine(c)
	}
	c.ringStopOnce = sync.Once{}
	c.ringStopCh = make(chan struct{})
	c.ringDoneCh = make(chan struct{})
	c.sqDoorbellCh = make(chan struct{}, 1)
	c.sqActivityCh = make(chan struct{}, 1)
	c.cqDoorbellCh = make(chan struct{}, 1)

	go c.ringCQDoorbellLoop()
	go c.ringSQLoop()
}

func (c *connState) stopSHMRing() {
	if c.stream != nil {
		c.stream.destroy()
		c.stream = nil
	}
	if !c.ringEnabled {
		return
	}
	c.ringStopOnce.Do(func() {
		close(c.ringStopCh)
	})
	<-c.ringDoneCh
	c.ringEnabled = false
	c.ring = nil
}

func (c *connState) ringCQDoorbellLoop() {
	for {
		select {
		case <-c.ringStopCh:
			return
		case <-c.cqDoorbellCh:
			_ = c.sendFrame(opRingDoorbell, 0, 0, 0, 0, 0, nil)
		}
	}
}

func (c *connState) drainSQ() int {
	ring := c.ring
	sqHead := ring.SQHead
	sqTail := atomic.LoadUint32(&ring.SQTail)
	submitted := 0
	for sqHead != sqTail {
		sqe := ring.SQ[sqHead&usbRingMask]
		sqHead++
		atomic.StoreUint32(&ring.SQHead, sqHead)
		submitted++

		slot := sqe.ShmSlot
		if slot == 0 || slot >= gShmSlots || slot >= shmMaxSlots || sqe.Length > shmSlotSize {
			c.pushRingCQE(sqe.ReqID, sqe.HandleID, libusbTransferError, 0, slot)
			continue
		}
		var h uintptr
		if sqe.HandleID < uint32(len(c.fastHandles)) {
			h = c.fastHandles[sqe.HandleID].Load()
		}
		if h == 0 {
			c.stateMu.Lock()
			if s := c.findHandleLocked(sqe.HandleID); s != nil {
				h = s.h
			}
			c.stateMu.Unlock()
		}
		if h == 0 {
			c.pushRingCQE(sqe.ReqID, sqe.HandleID, libusbTransferNoDevice, 0, slot)
			continue
		}

		// Route high-throughput async Bulk IN transfers through the autonomous host
		// stream engine so hardware USB 3.0 DMA never starves during Guest VM pauses.
		if c.stream != nil &&
			sqe.XferType == libusbTransferTypeBulk &&
			(sqe.Endpoint&libusbEndpointIn) != 0 &&
			sqe.XferFlags == 0 &&
			sqe.Length >= streamMinPktLen &&
			sqe.Length <= shmSlotSize {
			c.stream.submitGuestSQE(sqe, h)
			continue
		}

		rs := &gRingSlots[slot]
		if rs.xferPtr == 0 {
			rs.xferPtr = gAPI.allocTransfer(0)
			if rs.xferPtr == 0 {
				c.pushRingCQE(sqe.ReqID, sqe.HandleID, libusbTransferError, 0, slot)
				continue
			}
		}
		rs.reqID = sqe.ReqID
		rs.handleID = sqe.HandleID
		rs.conn = c
		rs.active.Store(1)

		t := (*libusbTransfer)(unsafe.Pointer(rs.xferPtr))
		t.DevHandle = h
		t.Flags = sqe.XferFlags
		t.Endpoint = sqe.Endpoint
		t.Type = sqe.XferType
		t.Timeout = sqe.TimeoutMs
		t.Buffer = uintptr(unsafe.Pointer(&gShmBase[uint64(slot)*uint64(shmSlotSize)]))
		t.Length = int32(sqe.Length)
		t.ActualLength = 0
		t.Status = 0
		t.Callback = gCbPtr
		t.UserData = ringTokenBase | uintptr(slot)

		c.ringInflight.Add(1)
		rc := gAPI.submitTransfer(rs.xferPtr)
		if rc != 0 {
			rs.active.Store(0)
			c.ringInflight.Add(-1)
			st := int32(libusbTransferError)
			if rc == libusbErrorNoDevice {
				st = libusbTransferNoDevice
			}
			c.pushRingCQE(sqe.ReqID, sqe.HandleID, st, 0, slot)
		}
	}
	return submitted
}

func (c *connState) ringSQLoop() {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	setHighQoS()
	defer close(c.ringDoneCh)
	ring := c.ring
	for {
		if c.drainSQ() > 0 {
			// Brief non-yielding check (~1-2us) to catch back-to-back batch submissions
			// from the guest without a doorbell or Gosched/CSW storm.
			for i := 0; i < 512; i++ {
				if atomic.LoadUint32(&ring.SQTail) != ring.SQHead {
					goto more
				}
			}
		}
		// Dekker barrier: publish HostAsleep=1, then re-check SQTail before parking.
		atomic.SwapUint32(&ring.HostAsleep, 1)
		if atomic.LoadUint32(&ring.SQTail) != ring.SQHead {
			atomic.StoreUint32(&ring.HostAsleep, 0)
			continue
		}
		select {
		case <-c.ringStopCh:
			return
		case <-c.sqDoorbellCh:
			atomic.StoreUint32(&ring.HostAsleep, 0)
		case <-c.sqActivityCh:
			atomic.StoreUint32(&ring.HostAsleep, 0)
		}
	more:
	}
}

func completionDispatcher() {
	var batch [16]xferDone
	var hdrBatch [16 * 32]byte
	for first := range gCompCh {
		batch[0] = first
		n := 1
		// Drain any immediately ready completions to coalesce SHM 32B control writes!
		for n < len(batch) {
			select {
			case next := <-gCompCh:
				batch[n] = next
				n++
			default:
				goto dispatch
			}
		}
	dispatch:
		// Fast path: if all items in batch belong to the same SHM connection, write all 32B headers in ONE syscall!
		var shmConn *connState
		shmCount := 0
		for i := 0; i < n; i++ {
			done := batch[i]
			gRegMu.Lock()
			inf := gReg[done.token]
			delete(gReg, done.token)
			gRegMu.Unlock()

			if inf == nil {
				gAPI.freeTransfer(done.xferPtr)
				continue
			}

			c := inf.conn
			c.stateMu.Lock()
			delete(c.inflight, done.token)
			isClosed := c.closed
			c.drainCond.Broadcast()
			c.stateMu.Unlock()

			if !isClosed {
				var actual uint32
				if done.actual > 0 {
					actual = uint32(done.actual)
				}
				if inf.shmSlot >= 0 {
					if shmConn != nil && shmConn != c {
						shmConn.writeMu.Lock()
						if !shmConn.closed {
							_ = writeFull(shmConn.rw, hdrBatch[:shmCount*32])
						}
						shmConn.writeMu.Unlock()
						shmCount = 0
					}
					shmConn = c
					encodeHdr(bridgeHdr{
						Magic:    usbBridgeMagic,
						Ver:      usbBridgeVer,
						Op:       opXferComplete,
						Flags:    flagSHM,
						ReqID:    inf.reqID,
						HandleID: inf.handleID,
						Status:   done.status,
						Arg:      actual,
					}, hdrBatch[shmCount*32:(shmCount+1)*32])
					shmCount++
				} else {
					if shmCount > 0 && shmConn != nil {
						shmConn.writeMu.Lock()
						if !shmConn.closed {
							_ = writeFull(shmConn.rw, hdrBatch[:shmCount*32])
						}
						shmConn.writeMu.Unlock()
						shmCount = 0
						shmConn = nil
					}
					var pl []byte
					if inf.isIn && actual > 0 && int(actual) <= len(inf.buf) {
						pl = inf.buf[:actual]
					}
					_ = c.sendFrame(opXferComplete, 0, inf.reqID, inf.handleID, done.status, actual, pl)
				}
			}

			inf.pinner.Unpin()
			gAPI.freeTransfer(done.xferPtr)
		}
		if shmCount > 0 && shmConn != nil {
			shmConn.writeMu.Lock()
			if !shmConn.closed {
				_ = writeFull(shmConn.rw, hdrBatch[:shmCount*32])
			}
			shmConn.writeMu.Unlock()
		}
	}
}

func (c *connState) sendFrame(op, flags uint16, reqID, handleID uint32, status int32, arg uint32, payload []byte) error {
	var hbuf [32]byte
	encodeHdr(bridgeHdr{
		Magic:      usbBridgeMagic,
		Ver:        usbBridgeVer,
		Op:         op,
		Flags:      flags,
		ReqID:      reqID,
		HandleID:   handleID,
		Status:     status,
		Arg:        arg,
		PayloadLen: uint32(len(payload)),
	}, hbuf[:])

	c.writeMu.Lock()
	defer c.writeMu.Unlock()
	if c.closed {
		return io.ErrClosedPipe
	}
	if len(payload) == 0 {
		return writeFull(c.rw, hbuf[:])
	}
	// Coalesce small control responses into a single write.
	if len(payload) <= 1024 {
		var tmp [32 + 1024]byte
		copy(tmp[:32], hbuf[:])
		copy(tmp[32:32+len(payload)], payload)
		return writeFull(c.rw, tmp[:32+len(payload)])
	}
	if err := writeFull(c.rw, hbuf[:]); err != nil {
		return err
	}
	return writeFull(c.rw, payload)
}

func writeFull(w io.Writer, b []byte) error {
	for len(b) > 0 {
		n, err := w.Write(b)
		if n > 0 {
			b = b[n:]
		}
		if err != nil {
			return err
		}
	}
	return nil
}

func (c *connState) findHandleLocked(handleID uint32) *handleSlot {
	for i := range c.handles {
		if c.handles[i].h != 0 && c.handles[i].handleID == handleID {
			return &c.handles[i]
		}
	}
	return nil
}

func (c *connState) cancelAndDrain(handleID uint32, all bool) {
	if c.stream != nil {
		c.stream.stopAll(handleID, all)
	}
	c.stateMu.Lock()
	for _, inf := range c.inflight {
		if all || inf.handleID == handleID {
			gAPI.cancelTransfer(inf.xferPtr)
		}
	}
	if c.ringEnabled {
		for s := uint32(1); s < shmMaxSlots; s++ {
			rs := &gRingSlots[s]
			if rs.active.Load() != 0 && rs.conn == c && (all || rs.handleID == handleID) && rs.xferPtr != 0 {
				gAPI.cancelTransfer(rs.xferPtr)
			}
		}
	}
	deadline := time.Now().Add(3 * time.Second)
	for {
		rem := false
		for _, inf := range c.inflight {
			if all || inf.handleID == handleID {
				rem = true
				break
			}
		}
		if !rem && c.ringEnabled {
			for s := uint32(1); s < shmMaxSlots; s++ {
				rs := &gRingSlots[s]
				if rs.active.Load() != 0 && rs.conn == c && (all || rs.handleID == handleID) {
					rem = true
					break
				}
			}
		}
		if !rem || time.Now().After(deadline) {
			break
		}
		c.stateMu.Unlock()
		time.Sleep(5 * time.Millisecond)
		c.stateMu.Lock()
	}
	c.stateMu.Unlock()
}

func (c *connState) releaseAllSessionResources() {
	c.cancelAndDrain(0, true)
	c.stopSHMRing()
	for i := range c.fastHandles {
		c.fastHandles[i].Store(0)
	}

	c.stateMu.Lock()
	for i := range c.handles {
		if c.handles[i].h != 0 {
			h := c.handles[i].h
			mask := c.handles[i].claimedMask
			c.handles[i] = handleSlot{}
			for iface := 0; iface < 32; iface++ {
				if mask&(1<<uint(iface)) != 0 {
					gAPI.releaseInterface(h, int32(iface))
				}
			}
			gAPI.close(h)
		}
	}
	for _, ds := range c.devs {
		gAPI.unrefDevice(ds.dev)
	}
	c.devs = nil
	c.stateMu.Unlock()
}

func (c *connState) handleListDevices(req bridgeHdr) {
	var listPtr uintptr
	cnt := gAPI.getDeviceList(gUSBCtx, &listPtr)
	if cnt < 0 {
		_ = c.sendFrame(opListDevices, flagReply, req.ReqID, 0, int32(cnt), 0, nil)
		return
	}
	defer gAPI.freeDeviceList(listPtr, 1)

	c.stateMu.Lock()
	for _, ds := range c.devs {
		gAPI.unrefDevice(ds.dev)
	}
	c.devs = nil

	out := make([]byte, 4, 1024)
	var matched uint32

	if cnt > 0 && listPtr != 0 {
		devs := unsafe.Slice((*uintptr)(unsafe.Pointer(listPtr)), cnt)
		for _, dev := range devs {
			if dev == 0 {
				continue
			}
			var d libusbDeviceDescriptor
			if gAPI.getDeviceDescriptor(dev, &d) != 0 {
				continue
			}
			if !isHarogicDevice(&d) {
				continue
			}

			c.nextDevID++
			devID := c.nextDevID
			c.devs = append(c.devs, devSlot{devID: devID, dev: gAPI.refDevice(dev)})

			cfgBuf := make([]byte, 0, 256)
			var validCfgs uint8
			for ci := uint8(0); ci < d.BNumConfigurations; ci++ {
				var cfgPtr uintptr
				if gAPI.getConfigDescriptor(dev, ci, &cfgPtr) == 0 && cfgPtr != 0 {
					cfg := (*libusbConfigDescriptor)(unsafe.Pointer(cfgPtr))
					raw := serializeConfigDesc(cfg)
					var lbuf [4]byte
					binary.LittleEndian.PutUint32(lbuf[:], uint32(len(raw)))
					cfgBuf = append(cfgBuf, lbuf[:]...)
					cfgBuf = append(cfgBuf, raw...)
					validCfgs++
					gAPI.freeConfigDescriptor(cfgPtr)
				}
			}

			var ent [28]byte
			binary.LittleEndian.PutUint32(ent[0:4], devID)
			ent[4] = gAPI.getBusNumber(dev)
			ent[5] = gAPI.getDeviceAddress(dev)
			ent[6] = uint8(gAPI.getDeviceSpeed(dev))
			ent[7] = validCfgs
			ent[8] = d.BLength
			ent[9] = d.BDescriptorType
			binary.LittleEndian.PutUint16(ent[10:12], d.BcdUSB)
			ent[12] = d.BDeviceClass
			ent[13] = d.BDeviceSubClass
			ent[14] = d.BDeviceProtocol
			ent[15] = d.BMaxPacketSize0
			binary.LittleEndian.PutUint16(ent[16:18], d.IDVendor)
			binary.LittleEndian.PutUint16(ent[18:20], d.IDProduct)
			binary.LittleEndian.PutUint16(ent[20:22], d.BcdDevice)
			ent[22] = d.IManufacturer
			ent[23] = d.IProduct
			ent[24] = d.ISerialNumber
			ent[25] = d.BNumConfigurations

			out = append(out, ent[:]...)
			out = append(out, cfgBuf...)
			matched++
		}
	}
	c.stateMu.Unlock()

	binary.LittleEndian.PutUint32(out[0:4], matched)
	if gVerbose {
		fmt.Fprintf(os.Stderr, "[usb-proxy] LIST_DEVICES -> %d Harogic device(s)\n", matched)
	}
	_ = c.sendFrame(opListDevices, flagReply, req.ReqID, 0, int32(matched), 0, out)
}

func (c *connState) handleOpen(req bridgeHdr) {
	c.stateMu.Lock()
	var dev uintptr
	for _, ds := range c.devs {
		if ds.devID == req.Arg {
			dev = gAPI.refDevice(ds.dev)
			break
		}
	}
	c.stateMu.Unlock()

	if dev == 0 {
		_ = c.sendFrame(opOpen, flagReply, req.ReqID, 0, libusbErrorNoDevice, 0, nil)
		return
	}

	var h uintptr
	rc := gAPI.open(dev, &h)
	gAPI.unrefDevice(dev)
	if rc != 0 {
		fmt.Fprintf(os.Stderr, "[usb-proxy] libusb_open failed: rc=%d\n", rc)
		_ = c.sendFrame(opOpen, flagReply, req.ReqID, 0, rc, 0, nil)
		return
	}

	var hid uint32
	c.stateMu.Lock()
	for i := range c.handles {
		if c.handles[i].h == 0 {
			c.nextHandleID++
			hid = c.nextHandleID
			c.handles[i] = handleSlot{handleID: hid, h: h}
			if hid < uint32(len(c.fastHandles)) {
				c.fastHandles[hid].Store(h)
			}
			break
		}
	}
	c.stateMu.Unlock()

	if hid == 0 {
		gAPI.close(h)
		_ = c.sendFrame(opOpen, flagReply, req.ReqID, 0, libusbErrorNoMem, 0, nil)
		return
	}
	if gVerbose {
		fmt.Fprintf(os.Stderr, "[usb-proxy] OPEN dev_id=%d -> handle_id=%d\n", req.Arg, hid)
	}
	_ = c.sendFrame(opOpen, flagReply, req.ReqID, hid, 0, 0, nil)
}

func (c *connState) handleClose(req bridgeHdr) {
	c.cancelAndDrain(req.HandleID, false)

	var h uintptr
	var mask uint32
	c.stateMu.Lock()
	if s := c.findHandleLocked(req.HandleID); s != nil {
		h = s.h
		mask = s.claimedMask
		*s = handleSlot{}
		if req.HandleID < uint32(len(c.fastHandles)) {
			c.fastHandles[req.HandleID].Store(0)
		}
	}
	c.stateMu.Unlock()

	if h != 0 {
		for iface := 0; iface < 32; iface++ {
			if mask&(1<<uint(iface)) != 0 {
				gAPI.releaseInterface(h, int32(iface))
			}
		}
		gAPI.close(h)
		if gVerbose {
			fmt.Fprintf(os.Stderr, "[usb-proxy] CLOSE handle_id=%d\n", req.HandleID)
		}
	}
	_ = c.sendFrame(opClose, flagReply, req.ReqID, req.HandleID, 0, 0, nil)
}

func (c *connState) handleSubmitXfer(req bridgeHdr, payload []byte) {
	if len(payload) < 12 {
		_ = c.sendFrame(opXferComplete, 0, req.ReqID, req.HandleID, libusbTransferError, 0, nil)
		return
	}
	endpoint := payload[0]
	xferType := payload[1]
	xferFlags := payload[2]
	reqLen := binary.LittleEndian.Uint32(payload[4:8])
	timeoutMs := binary.LittleEndian.Uint32(payload[8:12])
	isIn := (endpoint & libusbEndpointIn) != 0
	useSHM := len(gShmBase) > 0 && (req.Flags&flagSHM) != 0
	var errFlags uint16
	if useSHM {
		errFlags = flagSHM
	}

	c.stateMu.Lock()
	s := c.findHandleLocked(req.HandleID)
	var h uintptr
	if s != nil {
		h = s.h
	}
	c.stateMu.Unlock()

	if h == 0 {
		_ = c.sendFrame(opXferComplete, errFlags, req.ReqID, req.HandleID, libusbTransferNoDevice, 0, nil)
		return
	}
	if c.stream != nil && isIn && xferType == libusbTransferTypeBulk {
		c.stream.stopForEndpoint(req.HandleID, endpoint)
	}

	inf := &inflightXfer{
		token:    gNextToken.Add(1),
		reqID:    req.ReqID,
		handleID: req.HandleID,
		isIn:     isIn,
		shmSlot:  -1,
		conn:     c,
	}

	var bufPtr uintptr
	var xferLen uint32

	if useSHM {
		slot := req.Arg
		if slot >= gShmSlots || reqLen > shmSlotSize {
			_ = c.sendFrame(opXferComplete, flagSHM, req.ReqID, req.HandleID, libusbTransferError, 0, nil)
			return
		}
		inf.shmSlot = int(slot)
		xferLen = reqLen
		bufPtr = uintptr(unsafe.Pointer(&gShmBase[uint64(slot)*uint64(shmSlotSize)]))
	} else {
		outData := payload[12:]
		if isIn {
			xferLen = reqLen
		} else {
			xferLen = uint32(len(outData))
		}
		if xferLen > 0 {
			inf.buf = make([]byte, xferLen)
			if !isIn {
				copy(inf.buf, outData)
			}
			inf.pinner.Pin(&inf.buf[0])
			bufPtr = uintptr(unsafe.Pointer(&inf.buf[0]))
		}
	}

	xferPtr := gAPI.allocTransfer(0)
	if xferPtr == 0 {
		inf.pinner.Unpin()
		_ = c.sendFrame(opXferComplete, errFlags, req.ReqID, req.HandleID, libusbTransferError, 0, nil)
		return
	}
	inf.xferPtr = xferPtr

	t := (*libusbTransfer)(unsafe.Pointer(xferPtr))
	t.DevHandle = h
	t.Flags = xferFlags
	t.Endpoint = endpoint
	t.Type = xferType
	t.Timeout = timeoutMs
	t.Buffer = bufPtr
	t.Length = int32(xferLen)
	t.Callback = gCbPtr
	t.UserData = inf.token

	gRegMu.Lock()
	gReg[inf.token] = inf
	gRegMu.Unlock()

	c.stateMu.Lock()
	c.inflight[inf.token] = inf
	c.stateMu.Unlock()

	rc := gAPI.submitTransfer(xferPtr)
	if rc != 0 {
		gRegMu.Lock()
		delete(gReg, inf.token)
		gRegMu.Unlock()

		c.stateMu.Lock()
		delete(c.inflight, inf.token)
		c.drainCond.Broadcast()
		c.stateMu.Unlock()

		st := int32(libusbTransferError)
		if rc == libusbErrorNoDevice {
			st = libusbTransferNoDevice
		}
		_ = c.sendFrame(opXferComplete, errFlags, req.ReqID, req.HandleID, st, 0, nil)
		inf.pinner.Unpin()
		gAPI.freeTransfer(xferPtr)
	}
}

func serveConn(rw io.ReadWriteCloser, isDirectCtrl bool) {
	c := &connState{
		rw:           rw,
		isDirectCtrl: isDirectCtrl,
		authed:       isDirectCtrl,
		inflight:     make(map[uintptr]*inflightXfer),
	}
	c.drainCond = sync.NewCond(&c.stateMu)

	br := bufio.NewReaderSize(rw, 64*1024)
	var hdrBuf [32]byte
	var smallPl [256]byte

	for {
		if _, err := io.ReadFull(br, hdrBuf[:]); err != nil {
			break
		}
		req := decodeHdr(hdrBuf[:])
		if req.Magic != usbBridgeMagic || req.Ver != usbBridgeVer || req.PayloadLen > usbBridgeMaxPayload {
			fmt.Fprintf(os.Stderr, "[usb-proxy] invalid frame header (magic=0x%x len=%d)\n", req.Magic, req.PayloadLen)
			break
		}
		var payload []byte
		if req.PayloadLen > 0 {
			if int(req.PayloadLen) <= len(smallPl) {
				payload = smallPl[:req.PayloadLen]
			} else {
				payload = make([]byte, req.PayloadLen)
			}
			if _, err := io.ReadFull(br, payload); err != nil {
				break
			}
		}

		if req.Op == opRingDoorbell {
			if c.ringEnabled {
				select {
				case c.sqDoorbellCh <- struct{}{}:
				default:
				}
			}
			continue
		}

		if req.Op == opResetSession {
			if gVerbose {
				fmt.Fprintf(os.Stderr, "[usb-proxy] RESET_SESSION req_id=%d\n", req.ReqID)
			}
			c.releaseAllSessionResources()
			_ = c.sendFrame(opResetSession, flagReply, req.ReqID, 0, 0, 0, nil)
			continue
		}

		if req.Op == opHello {
			ok := true
			if !c.isDirectCtrl && gToken != "" {
				ok = string(payload) == gToken
			}
			c.authed = ok
			var fl uint16 = flagReply
			var capSlots uint32
			if len(gShmBase) > 0 {
				fl |= flagSHM
				capSlots = gShmSlots
				if ok && (req.Flags&flagSHMRing) != 0 && gShmSlots >= 2 {
					c.startSHMRing()
					fl |= flagSHMRing
				}
			}
			st := int32(0)
			if !ok {
				st = libusbErrorAccess
			}
			_ = c.sendFrame(opHello, fl, req.ReqID, 0, st, capSlots, nil)
			if !ok {
				break
			}
			continue
		}
		if !c.isDirectCtrl && gToken != "" && !c.authed {
			_ = c.sendFrame(req.Op, flagReply, req.ReqID, req.HandleID, libusbErrorAccess, 0, nil)
			break
		}

		switch req.Op {
		case opListDevices:
			c.handleListDevices(req)
		case opOpen:
			c.handleOpen(req)
		case opClose:
			c.handleClose(req)
		case opSubmitXfer:
			c.handleSubmitXfer(req, payload)
		case opCancelXfer:
			rc := int32(libusbErrorNotFound)
			handled := false
			if c.ringEnabled {
				if atomic.LoadUint32(&c.ring.SQTail) != atomic.LoadUint32(&c.ring.SQHead) {
					select {
					case c.sqDoorbellCh <- struct{}{}:
					default:
					}
					deadline := time.Now().Add(2 * time.Millisecond)
					for atomic.LoadUint32(&c.ring.SQTail) != atomic.LoadUint32(&c.ring.SQHead) && time.Now().Before(deadline) {
						runtime.Gosched()
					}
				}
				if c.stream != nil {
					handled, rc = c.stream.cancelGuestReq(req.HandleID, req.Arg)
				}
				if !handled {
					for s := uint32(1); s < shmMaxSlots; s++ {
						rs := &gRingSlots[s]
						if rs.active.Load() != 0 && rs.conn == c && rs.reqID == req.Arg && rs.xferPtr != 0 {
							rc = gAPI.cancelTransfer(rs.xferPtr)
							break
						}
					}
				}
			}
			if !handled && rc == libusbErrorNotFound {
				c.stateMu.Lock()
				for _, inf := range c.inflight {
					if inf.reqID == req.Arg {
						rc = gAPI.cancelTransfer(inf.xferPtr)
						break
					}
				}
				c.stateMu.Unlock()
			}
			_ = c.sendFrame(opCancelXfer, flagReply, req.ReqID, req.HandleID, rc, 0, nil)
		default:
			c.stateMu.Lock()
			s := c.findHandleLocked(req.HandleID)
			var h uintptr
			if s != nil {
				h = s.h
			}
			c.stateMu.Unlock()
			if h == 0 {
				_ = c.sendFrame(req.Op, flagReply, req.ReqID, req.HandleID, libusbErrorNoDevice, 0, nil)
				continue
			}

			switch req.Op {
			case opGetConfig:
				var cfg int32
				rc := gAPI.getConfiguration(h, &cfg)
				_ = c.sendFrame(req.Op, flagReply, req.ReqID, req.HandleID, rc, uint32(cfg), nil)
			case opSetConfig:
				if c.stream != nil {
					c.stream.stopAll(req.HandleID, false)
				}
				rc := gAPI.setConfiguration(h, int32(req.Arg))
				_ = c.sendFrame(req.Op, flagReply, req.ReqID, req.HandleID, rc, 0, nil)
			case opClaimIface:
				rc := gAPI.claimInterface(h, int32(req.Arg))
				if rc == 0 && req.Arg < 32 {
					c.stateMu.Lock()
					if s2 := c.findHandleLocked(req.HandleID); s2 != nil {
						s2.claimedMask |= 1 << req.Arg
					}
					c.stateMu.Unlock()
				}
				_ = c.sendFrame(req.Op, flagReply, req.ReqID, req.HandleID, rc, 0, nil)
			case opReleaseIface:
				if c.stream != nil {
					c.stream.stopAll(req.HandleID, false)
				}
				rc := gAPI.releaseInterface(h, int32(req.Arg))
				if rc == 0 && req.Arg < 32 {
					c.stateMu.Lock()
					if s2 := c.findHandleLocked(req.HandleID); s2 != nil {
						s2.claimedMask &^= 1 << req.Arg
					}
					c.stateMu.Unlock()
				}
				_ = c.sendFrame(req.Op, flagReply, req.ReqID, req.HandleID, rc, 0, nil)
			case opSetAlt:
				if c.stream != nil {
					c.stream.stopAll(req.HandleID, false)
				}
				iface := int32(req.Arg >> 16)
				alt := int32(req.Arg & 0xffff)
				rc := gAPI.setInterfaceAltSetting(h, iface, alt)
				_ = c.sendFrame(req.Op, flagReply, req.ReqID, req.HandleID, rc, 0, nil)
			case opClearHalt:
				if c.stream != nil {
					c.stream.stopForEndpoint(req.HandleID, uint8(req.Arg&0xff))
				}
				rc := gAPI.clearHalt(h, uint8(req.Arg&0xff))
				_ = c.sendFrame(req.Op, flagReply, req.ReqID, req.HandleID, rc, 0, nil)
			case opResetDev:
				if c.stream != nil {
					c.stream.stopAll(req.HandleID, false)
				}
				rc := gAPI.resetDevice(h)
				_ = c.sendFrame(req.Op, flagReply, req.ReqID, req.HandleID, rc, 0, nil)
			case opKdrvActive:
				rc := gAPI.kernelDriverActive(h, int32(req.Arg))
				if rc == libusbErrorNotSupported {
					rc = 0
				}
				_ = c.sendFrame(req.Op, flagReply, req.ReqID, req.HandleID, rc, 0, nil)
			case opKdrvDetach:
				rc := gAPI.detachKernelDriver(h, int32(req.Arg))
				if rc == libusbErrorNotSupported || rc == libusbErrorNotFound {
					rc = 0
				}
				_ = c.sendFrame(req.Op, flagReply, req.ReqID, req.HandleID, rc, 0, nil)
			case opKdrvAttach:
				rc := gAPI.attachKernelDriver(h, int32(req.Arg))
				if rc == libusbErrorNotSupported {
					rc = 0
				}
				_ = c.sendFrame(req.Op, flagReply, req.ReqID, req.HandleID, rc, 0, nil)
			case opGetStrASCII:
				idx := uint8(req.Arg >> 16)
				maxLen := int(req.Arg & 0xffff)
				if maxLen > 1024 {
					maxLen = 1024
				}
				sbuf := make([]byte, maxLen+1)
				var ptr uintptr
				if len(sbuf) > 0 {
					ptr = uintptr(unsafe.Pointer(&sbuf[0]))
				}
				rc := gAPI.getStringDescriptorASCII(h, idx, ptr, int32(maxLen))
				var pl []byte
				if rc > 0 && int(rc) <= len(sbuf) {
					pl = sbuf[:rc]
				}
				_ = c.sendFrame(req.Op, flagReply, req.ReqID, req.HandleID, rc, 0, pl)
			case opControlXfer:
				if len(payload) < 12 {
					_ = c.sendFrame(req.Op, flagReply, req.ReqID, req.HandleID, libusbErrorInvalidParam, 0, nil)
					continue
				}
				bmReqType := payload[0]
				bReq := payload[1]
				wVal := binary.LittleEndian.Uint16(payload[2:4])
				wIdx := binary.LittleEndian.Uint16(payload[4:6])
				wLen := binary.LittleEndian.Uint16(payload[6:8])
				timeoutMs := binary.LittleEndian.Uint32(payload[8:12])
				isIn := (bmReqType & libusbEndpointIn) != 0

				var cbuf []byte
				var cptr uintptr
				if wLen > 0 {
					cbuf = make([]byte, wLen)
					if !isIn {
						copy(cbuf, payload[12:])
					}
					cptr = uintptr(unsafe.Pointer(&cbuf[0]))
				}
				rc := gAPI.controlTransfer(h, bmReqType, bReq, wVal, wIdx, cptr, wLen, timeoutMs)
				var pl []byte
				if isIn && rc > 0 && int(rc) <= len(cbuf) {
					pl = cbuf[:rc]
				}
				_ = c.sendFrame(req.Op, flagReply, req.ReqID, req.HandleID, rc, 0, pl)
			default:
				_ = c.sendFrame(req.Op, flagReply, req.ReqID, req.HandleID, libusbErrorNotSupported, 0, nil)
			}
		}
	}

	c.writeMu.Lock()
	c.closed = true
	c.writeMu.Unlock()

	c.releaseAllSessionResources()
	_ = rw.Close()
}

func main() {
	unixPath := flag.String("unix", "", "Unix socket listen path")
	tcpAddr := flag.String("tcp", "", "TCP listen address (HOST:PORT)")
	shmFD := flag.Int("shm-fd", -1, "Inherited shared-memory FD (Linux/macOS vm-ext mode)")
	ctrlFD := flag.Int("ctrl-fd", -1, "Inherited control socketpair FD")
	shmSize := flag.Int("shm-size", 32*1024*1024, "Shared memory pool size in bytes")
	token := flag.String("token", "", "Authentication token hex")
	verbose := flag.Bool("v", false, "Verbose logging")
	verboseLong := flag.Bool("verbose", false, "Verbose logging")
	flag.Parse()

	gToken = *token
	gVerbose = *verbose || *verboseLong

	if *shmFD < 0 && *unixPath == "" && *tcpAddr == "" {
		fmt.Fprintln(os.Stderr, "Usage: harogic-usb-proxy (--shm-fd N --ctrl-fd M [--shm-size BYTES] | --unix PATH | --tcp HOST:PORT) [--token HEX] [-v]")
		os.Exit(2)
	}

	var err error
	gAPI, err = loadLibUSB()
	if err != nil {
		fmt.Fprintf(os.Stderr, "[usb-proxy] %v\n", err)
		os.Exit(1)
	}

	if rc := gAPI.init(&gUSBCtx); rc != 0 {
		fmt.Fprintf(os.Stderr, "[usb-proxy] libusb_init failed: rc=%d\n", rc)
		os.Exit(1)
	}
	defer func() {
		atomic.StoreInt32(&gUSBStop, 1)
		gAPI.interruptEventHandler(gUSBCtx)
		gAPI.exit(gUSBCtx)
	}()

	gCbPtr = makeTransferCallback(onTransferComplete)
	go completionDispatcher()

	// Dedicated OS thread for libusb event loop.
	evDone := make(chan struct{})
	go func() {
		runtime.LockOSThread()
		defer runtime.UnlockOSThread()
		setHighQoS()
		defer close(evDone)
		for atomic.LoadInt32(&gUSBStop) == 0 {
			gAPI.handleEvents200ms(gUSBCtx, &gUSBStop)
		}
	}()

	if *shmFD >= 0 && *ctrlFD >= 0 {
		gShmBase, err = mmapSHM(*shmFD, *shmSize)
		if err != nil {
			fmt.Fprintf(os.Stderr, "[usb-proxy] mmap shm-fd: %v\n", err)
			os.Exit(1)
		}
		defer munmapSHM(gShmBase)
		slots := uint32(*shmSize) / shmSlotSize
		if slots > shmMaxSlots {
			slots = shmMaxSlots
		}
		gShmSlots = slots

		ctrlRW, err := openCtrlStream(*ctrlFD)
		if err != nil {
			fmt.Fprintf(os.Stderr, "[usb-proxy] open ctrl-fd: %v\n", err)
			os.Exit(1)
		}
		if gVerbose {
			fmt.Fprintf(os.Stderr, "[usb-proxy] SHM zero-copy active: %d bytes (%d slots x %d KiB), ctrl_fd=%d\n",
				*shmSize, gShmSlots, shmSlotSize/1024, *ctrlFD)
		}
		serveConn(ctrlRW, true)
		atomic.StoreInt32(&gUSBStop, 1)
		gAPI.interruptEventHandler(gUSBCtx)
		<-evDone
		return
	}

	var ln net.Listener
	if *unixPath != "" {
		ln, err = listenUnix(*unixPath)
		if err != nil {
			fmt.Fprintf(os.Stderr, "[usb-proxy] listen unix: %v\n", err)
			os.Exit(1)
		}
		defer os.Remove(*unixPath)
		if gVerbose {
			fmt.Fprintf(os.Stderr, "[usb-proxy] listening on unix://%s\n", *unixPath)
		}
	} else {
		ln, err = net.Listen("tcp", *tcpAddr)
		if err != nil {
			fmt.Fprintf(os.Stderr, "[usb-proxy] listen tcp: %v\n", err)
			os.Exit(1)
		}
		if gVerbose {
			fmt.Fprintf(os.Stderr, "[usb-proxy] listening on tcp://%s\n", *tcpAddr)
		}
	}

	sigCh := make(chan os.Signal, 2)
	signal.Notify(sigCh, os.Interrupt, syscall.SIGTERM)
	go func() {
		<-sigCh
		_ = ln.Close()
	}()

	for {
		conn, err := ln.Accept()
		if err != nil {
			break
		}
		tuneSocket(conn)
		go serveConn(conn, false)
	}

	atomic.StoreInt32(&gUSBStop, 1)
	gAPI.interruptEventHandler(gUSBCtx)
	<-evDone
}
