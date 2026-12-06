package main

import (
	"fmt"
	"os"
	"runtime"
	"sync"
	"sync/atomic"
	"time"
	"unsafe"
)

const (
	// Number of native USB 3.0 Bulk IN URBs kept continuously in flight on the host.
	// 32 x 64 KiB = 2 MiB (~8.4 ms of hardware DMA queue at 62.5 MSps), replenished
	// immediately inside the native host completion callback without waiting for Guest.
	streamHostURBs = 32

	// Host-side lossless IQ packet ring buffer capacity (1024 x 64 KiB = 64 MiB ≈ 266 ms
	// at 62.5 MSps). Completely insulates the SAN-90 FPGA FIFO from Guest VM / HVF /
	// WebGL / DTMB / macOS scheduling pauses while guaranteeing strict FIFO delivery
	// and terminal overflow (never silent overwrite).
	streamRingCapacity = 1024

	// Total slab buffers = ring capacity + in-flight host URBs.
	streamTotalBufs = streamRingCapacity + streamHostURBs

	// Minimum Bulk IN async transfer size eligible for autonomous host streaming.
	streamMinPktLen = 16384
)

type streamURB struct {
	xferPtr  uintptr
	inFlight bool
	bufIdx   int
	seq      uint64
}

type streamReorderSlot struct {
	ready  bool
	bufIdx int
	status int32
	actual uint32
}

type streamReadyPkt struct {
	bufIdx int // -1 if synthetic terminal error without data
	status int32
	actual uint32
}

type streamGuestReq struct {
	reqID    uint32
	handleID uint32
	shmSlot  uint32
	length   uint32
}

type streamPendingCQE struct {
	reqID    uint32
	handleID uint32
	status   int32
	actual   uint32
	shmSlot  uint32
}

// bulkStreamEngine decouples native USB 3.0 Bulk IN real-time DMA from Guest VM
// scheduling latency. It runs strictly on the host side of the SHM ring.
type bulkStreamEngine struct {
	mu       sync.Mutex
	stopCond *sync.Cond
	conn     *connState

	gen       uint64
	active    bool
	starting  bool
	stopping  bool
	halted    bool
	handleID  uint32
	devHandle uintptr
	endpoint  uint8
	pktLen    uint32
	timeoutMs uint32

	urbs             [streamHostURBs]streamURB
	inflightURBs     int
	deferredResubmit []int

	nextSubmitSeq uint64
	nextCommitSeq uint64
	reorder       [streamHostURBs]streamReorderSlot

	// Reusable pinned host slab (allocated lazily on first stream start).
	slab       []byte
	slabPktLen uint32
	pinner     runtime.Pinner

	freeBufs []int

	readyQ     []streamReadyPkt
	readyHead  int
	readyCount int

	guestQ     []streamGuestReq
	guestHead  int
	guestCount int

	// Diagnostics (printed only when -v is enabled).
	peakBuffered  int
	hostCompleted uint64
	delivered     uint64
}

// Global active stream pointer for O(1) routing from C->Go onTransferComplete.
// Single connection in SHM mode; guarded by atomic.Pointer.
var gActiveStream atomic.Pointer[bulkStreamEngine]

func newBulkStreamEngine(c *connState) *bulkStreamEngine {
	s := &bulkStreamEngine{
		conn:     c,
		freeBufs: make([]int, 0, streamTotalBufs),
		readyQ:   make([]streamReadyPkt, streamRingCapacity+streamHostURBs+4),
		guestQ:   make([]streamGuestReq, shmMaxSlots),
	}
	s.stopCond = sync.NewCond(&s.mu)
	return s
}

func (s *bulkStreamEngine) ensureSlabLocked(pktLen uint32) {
	need := int(pktLen) * streamTotalBufs
	if len(s.slab) >= need && s.slabPktLen == pktLen {
		return
	}
	s.pinner.Unpin()
	s.slab = make([]byte, need)
	s.slabPktLen = pktLen
	s.pinner.Pin(&s.slab[0])
}

func (s *bulkStreamEngine) resetBuffersLocked() {
	s.freeBufs = s.freeBufs[:0]
	for i := streamTotalBufs - 1; i >= 0; i-- {
		s.freeBufs = append(s.freeBufs, i)
	}
	s.readyHead = 0
	s.readyCount = 0
	for i := range s.reorder {
		s.reorder[i] = streamReorderSlot{}
	}
	s.nextSubmitSeq = 0
	s.nextCommitSeq = 0
	s.peakBuffered = 0
	s.hostCompleted = 0
	s.delivered = 0
}

func (s *bulkStreamEngine) popFreeBufLocked() (int, bool) {
	n := len(s.freeBufs)
	if n == 0 {
		return -1, false
	}
	idx := s.freeBufs[n-1]
	s.freeBufs = s.freeBufs[:n-1]
	return idx, true
}

func (s *bulkStreamEngine) pushFreeBufLocked(idx int) {
	if idx >= 0 && idx < streamTotalBufs {
		s.freeBufs = append(s.freeBufs, idx)
	}
}

func (s *bulkStreamEngine) pushReadyLocked(p streamReadyPkt) {
	capQ := len(s.readyQ)
	tail := (s.readyHead + s.readyCount) % capQ
	s.readyQ[tail] = p
	s.readyCount++
	if s.readyCount > s.peakBuffered {
		s.peakBuffered = s.readyCount
	}
}

func (s *bulkStreamEngine) popReadyLocked() streamReadyPkt {
	p := s.readyQ[s.readyHead]
	s.readyHead = (s.readyHead + 1) % len(s.readyQ)
	s.readyCount--
	return p
}

func (s *bulkStreamEngine) pushGuestLocked(g streamGuestReq) bool {
	if s.guestCount >= len(s.guestQ) {
		return false
	}
	tail := (s.guestHead + s.guestCount) % len(s.guestQ)
	s.guestQ[tail] = g
	s.guestCount++
	return true
}

func (s *bulkStreamEngine) popGuestLocked() streamGuestReq {
	g := s.guestQ[s.guestHead]
	s.guestHead = (s.guestHead + 1) % len(s.guestQ)
	s.guestCount--
	return g
}

func (s *bulkStreamEngine) fillURBLocked(idx int, bufIdx int, seq uint64) uintptr {
	u := &s.urbs[idx]
	if u.xferPtr == 0 {
		u.xferPtr = gAPI.allocTransfer(0)
		if u.xferPtr == 0 {
			return 0
		}
	}
	u.bufIdx = bufIdx
	u.seq = seq
	u.inFlight = true
	s.inflightURBs++

	t := (*libusbTransfer)(unsafe.Pointer(u.xferPtr))
	t.DevHandle = s.devHandle
	t.Flags = 0
	t.Endpoint = s.endpoint
	t.Type = libusbTransferTypeBulk
	t.Timeout = s.timeoutMs
	t.Buffer = uintptr(unsafe.Pointer(&s.slab[uintptr(bufIdx)*uintptr(s.pktLen)]))
	t.Length = int32(s.pktLen)
	t.ActualLength = 0
	t.Status = 0
	t.Callback = gCbPtr
	t.UserData = streamTokenBase | ((uintptr(s.gen) & 0x00ff_ffff_ffff) << 8) | uintptr(idx)
	return u.xferPtr
}

// deliverLocked matches ready host packets against queued Guest SQEs in strict FIFO order.
// Copies payload directly into Guest SHM slots and returns freed slab indices to freeBufs.
func (s *bulkStreamEngine) deliverLocked(out []streamPendingCQE) []streamPendingCQE {
	for s.readyCount > 0 && s.guestCount > 0 {
		pkt := s.popReadyLocked()
		greq := s.popGuestLocked()
		var actual uint32
		if pkt.bufIdx >= 0 && pkt.actual > 0 {
			actual = pkt.actual
			if actual > greq.length {
				actual = greq.length
			}
			if actual > shmSlotSize {
				actual = shmSlotSize
			}
			srcOff := uintptr(pkt.bufIdx) * uintptr(s.pktLen)
			dstOff := uint64(greq.shmSlot) * uint64(shmSlotSize)
			copy(gShmBase[dstOff:dstOff+uint64(actual)], s.slab[srcOff:srcOff+uintptr(actual)])
		}
		if pkt.bufIdx >= 0 {
			s.pushFreeBufLocked(pkt.bufIdx)
		}
		s.delivered++
		out = append(out, streamPendingCQE{
			reqID:    greq.reqID,
			handleID: greq.handleID,
			status:   pkt.status,
			actual:   actual,
			shmSlot:  greq.shmSlot,
		})
	}
	return out
}

func (s *bulkStreamEngine) flushCQEs(cqes []streamPendingCQE) {
	for i := range cqes {
		q := cqes[i]
		s.conn.pushRingCQE(q.reqID, q.handleID, q.status, q.actual, q.shmSlot)
	}
}

// submitGuestSQE handles an async Bulk IN SQE from the SHM ring.
func (s *bulkStreamEngine) submitGuestSQE(sqe shmSQE, devHandle uintptr) {
	var toSubmit [streamHostURBs]struct {
		idx int
		ptr uintptr
	}
	submitCount := 0
	var gen uint64
	var cqeBuf [64]streamPendingCQE
	cqes := cqeBuf[:0]

	s.mu.Lock()
	// If a stream is active for a DIFFERENT handle/endpoint/size, stop it cleanly first.
	if s.active && (s.handleID != sqe.HandleID || s.devHandle != devHandle || s.endpoint != sqe.Endpoint || s.pktLen != sqe.Length) {
		s.mu.Unlock()
		s.stopAll(0, true)
		s.mu.Lock()
	}

	if !s.active {
		// Cancel any stray guest requests left over from a previous session.
		for s.guestCount > 0 {
			g := s.popGuestLocked()
			cqes = append(cqes, streamPendingCQE{
				reqID: g.reqID, handleID: g.handleID, status: libusbTransferCancelled, shmSlot: g.shmSlot,
			})
		}
		// Start a new autonomous host stream for this endpoint.
		s.gen++
		gen = s.gen
		s.active = true
		s.starting = true
		s.stopping = false
		s.halted = false
		s.deferredResubmit = s.deferredResubmit[:0]
		s.handleID = sqe.HandleID
		s.devHandle = devHandle
		s.endpoint = sqe.Endpoint
		s.pktLen = sqe.Length
		s.timeoutMs = sqe.TimeoutMs
		s.ensureSlabLocked(sqe.Length)
		s.resetBuffersLocked()
		s.guestHead = 0
		s.guestCount = 0

		gActiveStream.Store(s)

		for i := 0; i < streamHostURBs; i++ {
			bufIdx, ok := s.popFreeBufLocked()
			if !ok {
				break
			}
			seq := s.nextSubmitSeq
			s.nextSubmitSeq++
			ptr := s.fillURBLocked(i, bufIdx, seq)
			if ptr == 0 {
				s.pushFreeBufLocked(bufIdx)
				s.halted = true
				s.pushReadyLocked(streamReadyPkt{bufIdx: -1, status: libusbTransferError})
				break
			}
			toSubmit[submitCount].idx = i
			toSubmit[submitCount].ptr = ptr
			submitCount++
		}
		if gVerbose {
			fmt.Fprintf(os.Stderr, "[usb-proxy] autonomous stream START ep=0x%02x pkt=%d host_urbs=%d ring=%d (%d MiB)\n",
				sqe.Endpoint, sqe.Length, submitCount, streamRingCapacity, (uint64(sqe.Length)*streamTotalBufs)/(1024*1024))
		}
	}

	greq := streamGuestReq{
		reqID:    sqe.ReqID,
		handleID: sqe.HandleID,
		shmSlot:  sqe.ShmSlot,
		length:   sqe.Length,
	}
	if s.stopping {
		cqes = append(cqes, streamPendingCQE{
			reqID: greq.reqID, handleID: greq.handleID, status: libusbTransferCancelled, shmSlot: greq.shmSlot,
		})
	} else if !s.pushGuestLocked(greq) {
		cqes = append(cqes, streamPendingCQE{
			reqID: greq.reqID, handleID: greq.handleID, status: libusbTransferError, shmSlot: greq.shmSlot,
		})
	} else {
		cqes = s.deliverLocked(cqes)
		// If the host engine already halted and drained all queued packets, report error immediately
		// so the Guest never hangs waiting for a packet that will never arrive.
		if s.halted && s.readyCount == 0 && s.inflightURBs == 0 && s.guestCount > 0 {
			for s.guestCount > 0 {
				g := s.popGuestLocked()
				cqes = append(cqes, streamPendingCQE{
					reqID: g.reqID, handleID: g.handleID, status: libusbTransferError, shmSlot: g.shmSlot,
				})
			}
		}
	}
	s.mu.Unlock()

	s.flushCQEs(cqes)

	// Submit initial host URB pipeline outside s.mu in strict index order 0..N-1.
	// Because s.starting is true, any URB that completes mid-startup is deferred
	// until all initial URBs have been handed to libusb/IOKit, guaranteeing that
	// hardware submission order and nextSubmitSeq never diverge.
	for i := 0; i < submitCount; i++ {
		rc := gAPI.submitTransfer(toSubmit[i].ptr)
		if rc != 0 {
			s.onSubmitFailed(gen, toSubmit[i].idx, rc)
		}
	}

	if submitCount > 0 {
		for {
			var defSubmit [streamHostURBs]struct {
				idx int
				ptr uintptr
			}
			defCount := 0
			var defCQEsBuf [64]streamPendingCQE
			defCQEs := defCQEsBuf[:0]

			s.mu.Lock()
			if s.gen != gen || !s.active || s.stopping || s.halted {
				s.starting = false
				s.deferredResubmit = s.deferredResubmit[:0]
				s.mu.Unlock()
				break
			}
			if len(s.deferredResubmit) == 0 {
				s.starting = false
				s.mu.Unlock()
				break
			}
			// Drain deferred resubmits while s.starting stays true so ordering stays strict.
			pendingIdxs := append([]int(nil), s.deferredResubmit...)
			s.deferredResubmit = s.deferredResubmit[:0]
			for _, idx := range pendingIdxs {
				if s.halted || s.stopping {
					break
				}
				if nextBuf, ok := s.popFreeBufLocked(); ok {
					nextSeq := s.nextSubmitSeq
					s.nextSubmitSeq++
					ptr := s.fillURBLocked(idx, nextBuf, nextSeq)
					if ptr != 0 {
						defSubmit[defCount].idx = idx
						defSubmit[defCount].ptr = ptr
						defCount++
					} else {
						s.pushFreeBufLocked(nextBuf)
						s.halted = true
						s.pushReadyLocked(streamReadyPkt{bufIdx: -1, status: libusbTransferError})
						defCQEs = s.deliverLocked(defCQEs)
					}
				} else {
					s.halted = true
					s.pushReadyLocked(streamReadyPkt{bufIdx: -1, status: libusbTransferOverflow})
					defCQEs = s.deliverLocked(defCQEs)
				}
			}
			s.mu.Unlock()

			s.flushCQEs(defCQEs)
			for i := 0; i < defCount; i++ {
				if rc := gAPI.submitTransfer(defSubmit[i].ptr); rc != 0 {
					s.onSubmitFailed(gen, defSubmit[i].idx, rc)
				}
			}
		}
	}
}

func (s *bulkStreamEngine) onSubmitFailed(gen uint64, idx int, rc int32) {
	var cqeBuf [64]streamPendingCQE
	cqes := cqeBuf[:0]

	s.mu.Lock()
	if s.gen != gen || !s.urbs[idx].inFlight {
		s.mu.Unlock()
		return
	}
	u := &s.urbs[idx]
	u.inFlight = false
	s.inflightURBs--
	bufIdx := u.bufIdx
	u.bufIdx = -1
	s.pushFreeBufLocked(bufIdx)

	if s.stopping {
		if s.inflightURBs == 0 {
			s.stopCond.Broadcast()
		}
		s.mu.Unlock()
		return
	}

	st := int32(libusbTransferError)
	if rc == libusbErrorNoDevice {
		st = libusbTransferNoDevice
	}
	s.halted = true
	// Record at its sequence slot so prior in-order packets still drain before the error.
	slot := u.seq % streamHostURBs
	s.reorder[slot] = streamReorderSlot{ready: true, bufIdx: -1, status: st, actual: 0}
	s.drainReorderLocked()
	cqes = s.deliverLocked(cqes)
	s.mu.Unlock()

	s.flushCQEs(cqes)
}

// drainReorderLocked commits all contiguous completed URBs starting at nextCommitSeq
// into readyQ in strict submission FIFO order.
func (s *bulkStreamEngine) drainReorderLocked() {
	for {
		slot := s.nextCommitSeq % streamHostURBs
		r := s.reorder[slot]
		if !r.ready {
			break
		}
		s.reorder[slot] = streamReorderSlot{}
		s.nextCommitSeq++
		s.pushReadyLocked(streamReadyPkt{
			bufIdx: r.bufIdx,
			status: r.status,
			actual: r.actual,
		})
	}
}

// onURBComplete is called directly from the native libusb event loop thread via onTransferComplete.
// It commits the completed packet, immediately delivers to any waiting Guest SQE, and immediately
// resubmits a fresh URB to macOS IOKit / libusb without waiting for Guest wakeup.
func (s *bulkStreamEngine) onURBComplete(token uintptr, status int32, actual int32) {
	gen := uint64((token >> 8) & 0x00ff_ffff_ffff)
	idx := int(token & 0xff)
	if idx < 0 || idx >= streamHostURBs {
		return
	}

	var resubmitPtr uintptr
	var cqeBuf [64]streamPendingCQE
	cqes := cqeBuf[:0]

	s.mu.Lock()
	if s.gen != gen || !s.urbs[idx].inFlight {
		s.mu.Unlock()
		return
	}
	u := &s.urbs[idx]
	u.inFlight = false
	s.inflightURBs--
	bufIdx := u.bufIdx
	seq := u.seq
	u.bufIdx = -1

	if s.stopping {
		s.pushFreeBufLocked(bufIdx)
		if s.inflightURBs == 0 {
			s.stopCond.Broadcast()
		}
		s.mu.Unlock()
		return
	}

	s.hostCompleted++
	var act uint32
	if actual > 0 {
		act = uint32(actual)
	}

	// Commit into reorder buffer and advance strict FIFO readyQ.
	rSlot := seq % streamHostURBs
	s.reorder[rSlot] = streamReorderSlot{
		ready:  true,
		bufIdx: bufIdx,
		status: status,
		actual: act,
	}
	s.drainReorderLocked()

	// Deliver immediately to any waiting Guest SQEs first, freeing their slab buffers
	// before checking whether a free buffer is available for resubmission.
	cqes = s.deliverLocked(cqes)

	if status != libusbTransferCompleted || act != s.pktLen {
		// Hardware error, timeout, or short/partial packet: halt autonomous resubmission
		// so the exact error status & bytes propagate cleanly to the Guest.
		s.halted = true
	}

	if !s.halted && !s.stopping {
		if s.starting {
			s.deferredResubmit = append(s.deferredResubmit, idx)
		} else if nextBuf, ok := s.popFreeBufLocked(); ok {
			nextSeq := s.nextSubmitSeq
			s.nextSubmitSeq++
			ptr := s.fillURBLocked(idx, nextBuf, nextSeq)
			if ptr != 0 {
				resubmitPtr = ptr
			} else {
				s.pushFreeBufLocked(nextBuf)
				s.halted = true
				s.pushReadyLocked(streamReadyPkt{bufIdx: -1, status: libusbTransferError})
				cqes = s.deliverLocked(cqes)
			}
		} else {
			// Host 64 MiB ring is completely full (Guest stalled > 266 ms).
			// Never silently drop or overwrite packets: signal terminal OVERFLOW.
			s.halted = true
			if gVerbose {
				fmt.Fprintf(os.Stderr, "[usb-proxy] autonomous stream OVERFLOW: host_ring=%d full (completed=%d delivered=%d)\n",
					streamRingCapacity, s.hostCompleted, s.delivered)
			}
			s.pushReadyLocked(streamReadyPkt{bufIdx: -1, status: libusbTransferOverflow})
			cqes = s.deliverLocked(cqes)
		}
	}
	s.mu.Unlock()

	s.flushCQEs(cqes)

	if resubmitPtr != 0 {
		if rc := gAPI.submitTransfer(resubmitPtr); rc != 0 {
			s.onSubmitFailed(gen, idx, rc)
		}
	}
}

// stopHostLocked cancels all in-flight host URBs, waits for libusb to reap them, and
// discards all unconsumed buffered packets so zero stale data survives across stop/reconfig.
// Caller must hold s.mu; returns with s.mu held.
func (s *bulkStreamEngine) stopHostLocked() {
	if !s.active {
		return
	}
	if !s.stopping {
		s.stopping = true
		var toCancel [streamHostURBs]uintptr
		nc := 0
		for i := range s.urbs {
			if s.urbs[i].inFlight && s.urbs[i].xferPtr != 0 {
				toCancel[nc] = s.urbs[i].xferPtr
				nc++
			}
		}
		s.mu.Unlock()
		for i := 0; i < nc; i++ {
			gAPI.cancelTransfer(toCancel[i])
		}
		if nc > 0 && gUSBCtx != 0 {
			gAPI.interruptEventHandler(gUSBCtx)
		}
		s.mu.Lock()
	}

	if s.inflightURBs > 0 {
		// Wait for the libusb event thread to finish all cancellation callbacks (max 2s).
		done := make(chan struct{})
		go func() {
			t := time.NewTimer(2 * time.Second)
			defer t.Stop()
			select {
			case <-t.C:
				s.mu.Lock()
				s.stopCond.Broadcast()
				s.mu.Unlock()
			case <-done:
			}
		}()
		deadline := time.Now().Add(2 * time.Second)
		for s.inflightURBs > 0 && time.Now().Before(deadline) {
			s.stopCond.Wait()
		}
		close(done)
	}

	if gVerbose && (s.hostCompleted > 0 || s.delivered > 0) {
		fmt.Fprintf(os.Stderr, "[usb-proxy] autonomous stream STOP ep=0x%02x completed=%d delivered=%d peak_buf=%d discarded=%d\n",
			s.endpoint, s.hostCompleted, s.delivered, s.peakBuffered, s.readyCount)
	}

	// Discard all unconsumed packets and reorder entries cleanly.
	for s.readyCount > 0 {
		pkt := s.popReadyLocked()
		s.pushFreeBufLocked(pkt.bufIdx)
	}
	for i := range s.reorder {
		if s.reorder[i].ready {
			s.pushFreeBufLocked(s.reorder[i].bufIdx)
			s.reorder[i] = streamReorderSlot{}
		}
	}
	s.active = false
	s.halted = false
}

// cancelGuestReq handles OP_CANCEL_XFER for a Guest request owned by this stream.
// If reqID == 0, it performs an explicit stream stop & buffer flush for handleID.
// Stops the autonomous host engine on the first cancel, discards stale packets, and
// emits LIBUSB_TRANSFER_CANCELLED CQE for the specific reqID. Returns (handled, rc).
func (s *bulkStreamEngine) cancelGuestReq(handleID, reqID uint32) (bool, int32) {
	if reqID == 0 {
		s.stopAll(handleID, handleID == 0)
		return true, 0
	}
	var cqe *streamPendingCQE

	s.mu.Lock()
	matchesStream := s.active && (handleID == 0 || s.handleID == handleID)
	foundIdx := -1
	for i := 0; i < s.guestCount; i++ {
		pos := (s.guestHead + i) % len(s.guestQ)
		if s.guestQ[pos].reqID == reqID {
			foundIdx = i
			break
		}
	}
	if !matchesStream && foundIdx < 0 {
		s.mu.Unlock()
		return false, libusbErrorNotFound
	}

	if s.active {
		s.stopHostLocked()
	}

	// Re-search after stopHostLocked (which temporarily unlocked s.mu).
	foundIdx = -1
	for i := 0; i < s.guestCount; i++ {
		pos := (s.guestHead + i) % len(s.guestQ)
		if s.guestQ[pos].reqID == reqID {
			foundIdx = i
			break
		}
	}

	rc := int32(libusbErrorNotFound)
	if foundIdx >= 0 {
		pos := (s.guestHead + foundIdx) % len(s.guestQ)
		g := s.guestQ[pos]
		// Remove foundIdx while preserving FIFO order of remaining guestQ entries.
		for i := foundIdx; i+1 < s.guestCount; i++ {
			cur := (s.guestHead + i) % len(s.guestQ)
			nxt := (s.guestHead + i + 1) % len(s.guestQ)
			s.guestQ[cur] = s.guestQ[nxt]
		}
		s.guestCount--
		cqe = &streamPendingCQE{
			reqID:    g.reqID,
			handleID: g.handleID,
			status:   libusbTransferCancelled,
			actual:   0,
			shmSlot:  g.shmSlot,
		}
		rc = 0
	}
	s.mu.Unlock()

	if cqe != nil {
		s.conn.pushRingCQE(cqe.reqID, cqe.handleID, cqe.status, cqe.actual, cqe.shmSlot)
	}
	return true, rc
}

// stopAll cancels host URBs, flushes all buffered packets, and cancels all remaining Guest requests.
func (s *bulkStreamEngine) stopAll(handleID uint32, all bool) {
	var cqeBuf [64]streamPendingCQE
	cqes := cqeBuf[:0]

	s.mu.Lock()
	if !s.active && s.guestCount == 0 {
		s.mu.Unlock()
		return
	}
	if !all && s.active && s.handleID != handleID {
		s.mu.Unlock()
		return
	}
	if s.active {
		s.stopHostLocked()
	}
	for s.guestCount > 0 {
		g := s.popGuestLocked()
		cqes = append(cqes, streamPendingCQE{
			reqID: g.reqID, handleID: g.handleID, status: libusbTransferCancelled, shmSlot: g.shmSlot,
		})
	}
	s.mu.Unlock()

	s.flushCQEs(cqes)
}

// stopForEndpoint stops the stream if it is active on (handleID, endpoint).
func (s *bulkStreamEngine) stopForEndpoint(handleID uint32, endpoint uint8) {
	s.mu.Lock()
	match := s.active && s.handleID == handleID && s.endpoint == endpoint
	s.mu.Unlock()
	if match {
		s.stopAll(handleID, false)
	}
}

// destroy frees pre-allocated libusb transfers and unpins the slab on connection teardown.
func (s *bulkStreamEngine) destroy() {
	s.stopAll(0, true)
	gActiveStream.CompareAndSwap(s, nil)
	s.mu.Lock()
	for i := range s.urbs {
		if s.urbs[i].xferPtr != 0 {
			gAPI.freeTransfer(s.urbs[i].xferPtr)
			s.urbs[i].xferPtr = 0
		}
	}
	s.pinner.Unpin()
	s.slab = nil
	s.slabPktLen = 0
	s.mu.Unlock()
}
