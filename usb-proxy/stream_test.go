package main

import (
	"encoding/binary"
	"sync"
	"sync/atomic"
	"testing"
	"unsafe"

	"golang.org/x/sys/unix"
)

type mockUSB struct {
	mu          sync.Mutex
	arena       []byte
	nextOff     int
	allocs      map[uintptr]*libusbTransfer
	submitted   []uintptr
	cancelCount int
	activeCount int
	maxActive   int
}

func newMockUSB() *mockUSB {
	arena, err := unix.Mmap(-1, 0, 64*1024, unix.PROT_READ|unix.PROT_WRITE, unix.MAP_ANON|unix.MAP_PRIVATE)
	if err != nil {
		panic(err)
	}
	return &mockUSB{arena: arena, allocs: make(map[uintptr]*libusbTransfer)}
}

func (m *mockUSB) install() func() {
	oldAPI := gAPI
	oldSHM := gShmBase
	oldSlots := gShmSlots
	oldActive := gActiveStream.Load()

	// Allocate minimal SHM backing (slot 0 ring + 16 data slots)
	gShmSlots = 16
	gShmBase = make([]byte, int(gShmSlots)*int(shmSlotSize))

	gAPI = &usbAPI{
		allocTransfer: func(int32) uintptr {
			m.mu.Lock()
			off := m.nextOff
			m.nextOff += 128
			t := (*libusbTransfer)(unsafe.Pointer(&m.arena[off]))
			*t = libusbTransfer{}
			p := uintptr(unsafe.Pointer(t))
			m.allocs[p] = t
			m.mu.Unlock()
			return p
		},
		freeTransfer: func(p uintptr) {
			m.mu.Lock()
			delete(m.allocs, p)
			m.mu.Unlock()
		},
		submitTransfer: func(p uintptr) int32 {
			m.mu.Lock()
			m.submitted = append(m.submitted, p)
			m.activeCount++
			if m.activeCount > m.maxActive {
				m.maxActive = m.activeCount
			}
			m.mu.Unlock()
			return 0
		},
		cancelTransfer: func(p uintptr) int32 {
			m.mu.Lock()
			m.cancelCount++
			// Deliver cancellation asynchronously on another goroutine (like libusb event thread)
			go func() {
				m.mu.Lock()
				t := m.allocs[p]
				if m.activeCount > 0 {
					m.activeCount--
				}
				m.mu.Unlock()
				if t != nil {
					t.Status = libusbTransferCancelled
					t.ActualLength = 0
					onTransferComplete(p)
				}
			}()
			m.mu.Unlock()
			return 0
		},
		interruptEventHandler: func(uintptr) {},
	}

	return func() {
		gActiveStream.Store(oldActive)
		gAPI = oldAPI
		gShmBase = oldSHM
		gShmSlots = oldSlots
		_ = unix.Munmap(m.arena)
	}
}

func (m *mockUSB) popSubmitted(idx int) uintptr {
	m.mu.Lock()
	defer m.mu.Unlock()
	p := m.submitted[idx]
	m.submitted = append(m.submitted[:idx], m.submitted[idx+1:]...)
	return p
}

func (m *mockUSB) completeWithSeq(p uintptr, seq uint64, status int32, actual int32) {
	m.mu.Lock()
	t := m.allocs[p]
	if m.activeCount > 0 {
		m.activeCount--
	}
	m.mu.Unlock()
	if actual >= 8 && t.Buffer != 0 {
		buf := unsafe.Slice((*byte)(unsafe.Pointer(t.Buffer)), actual)
		binary.LittleEndian.PutUint64(buf[0:8], seq)
	}
	t.Status = status
	t.ActualLength = actual
	onTransferComplete(p)
}

func makeTestConn() (*connState, *shmRing) {
	ring := (*shmRing)(unsafe.Pointer(&gShmBase[0]))
	*ring = shmRing{
		Magic:    usbRingMagic,
		Version:  1,
		RingSize: usbRingSize,
		RingMask: usbRingMask,
	}
	c := &connState{
		ring:         ring,
		ringEnabled:  true,
		cqDoorbellCh: make(chan struct{}, 1),
	}
	c.stream = newBulkStreamEngine(c)
	return c, ring
}

func popCQE(ring *shmRing) (shmCQE, bool) {
	head := ring.CQHead
	tail := atomic.LoadUint32(&ring.CQTail)
	if head == tail {
		return shmCQE{}, false
	}
	cqe := ring.CQ[head&usbRingMask]
	ring.CQHead = head + 1
	return cqe, true
}

func TestStreamStrictOrderingAndHostBuffering(t *testing.T) {
	m := newMockUSB()
	defer m.install()()

	c, ring := makeTestConn()
	defer c.stream.destroy()

	const pktLen = 65536
	// Guest submits 4 initial SQEs (matching iqs_usb_pipeline depth=4)
	for i := uint32(1); i <= 4; i++ {
		c.stream.submitGuestSQE(shmSQE{
			ReqID:     i,
			HandleID:  1,
			ShmSlot:   i,
			Length:    pktLen,
			TimeoutMs: 250,
			Endpoint:  0x81,
			XferType:  libusbTransferTypeBulk,
		}, 0xdeadbeef)
	}

	m.mu.Lock()
	gotSub := len(m.submitted)
	m.mu.Unlock()
	if gotSub != streamHostURBs {
		t.Fatalf("expected %d initial host URBs, got %d", streamHostURBs, gotSub)
	}

	// Simulate out-of-order completion of URBs 1, 2, 0 -> must still deliver 0, 1, 2 in strict FIFO!
	p0 := m.popSubmitted(0)
	p1 := m.popSubmitted(0)
	p2 := m.popSubmitted(0)
	m.completeWithSeq(p1, 1, libusbTransferCompleted, pktLen)
	if _, ok := popCQE(ring); ok {
		t.Fatalf("delivered seq=1 before seq=0!")
	}
	m.completeWithSeq(p2, 2, libusbTransferCompleted, pktLen)
	if _, ok := popCQE(ring); ok {
		t.Fatalf("delivered seq=2 before seq=0!")
	}
	m.completeWithSeq(p0, 0, libusbTransferCompleted, pktLen)

	// All 3 packets (0, 1, 2) must now arrive in exact sequence order!
	for want := uint64(0); want < 3; want++ {
		cqe, ok := popCQE(ring)
		if !ok {
			t.Fatalf("expected CQE for seq=%d", want)
		}
		if cqe.Status != libusbTransferCompleted || cqe.ActualLength != pktLen {
			t.Fatalf("bad CQE: %+v", cqe)
		}
		got := binary.LittleEndian.Uint64(gShmBase[uint64(cqe.ShmSlot)*uint64(shmSlotSize):])
		if got != want {
			t.Fatalf("order mismatch: got seq=%d want=%d", got, want)
		}
	}

	// Complete 4th guest request (seq=3) and then 500 MORE packets while Guest is completely paused!
	for seq := uint64(3); seq < 504; seq++ {
		p := m.popSubmitted(0)
		m.completeWithSeq(p, seq, libusbTransferCompleted, pktLen)
	}
	// Verify seq=3 delivered to 4th guest SQE
	cqe, ok := popCQE(ring)
	if !ok {
		t.Fatalf("expected CQE for seq=3")
	}
	if got := binary.LittleEndian.Uint64(gShmBase[uint64(cqe.ShmSlot)*uint64(shmSlotSize):]); got != 3 {
		t.Fatalf("expected seq=3, got %d", got)
	}
	// Host should STILL have all 32 URBs active while buffering 500 packets!
	m.mu.Lock()
	active := m.activeCount
	m.mu.Unlock()
	if active != streamHostURBs {
		t.Fatalf("expected %d active host URBs during guest pause, got %d", streamHostURBs, active)
	}

	// Now Guest wakes up and drains all 500 buffered packets losslessly in strict order!
	reqID := uint32(10)
	for want := uint64(4); want < 504; want++ {
		slot := uint32(1 + (want % 4))
		c.stream.submitGuestSQE(shmSQE{
			ReqID:     reqID,
			HandleID:  1,
			ShmSlot:   slot,
			Length:    pktLen,
			TimeoutMs: 250,
			Endpoint:  0x81,
			XferType:  libusbTransferTypeBulk,
		}, 0xdeadbeef)
		reqID++
		cqe, ok := popCQE(ring)
		if !ok {
			t.Fatalf("expected immediate buffered CQE for seq=%d", want)
		}
		got := binary.LittleEndian.Uint64(gShmBase[uint64(cqe.ShmSlot)*uint64(shmSlotSize):])
		if got != want {
			t.Fatalf("buffered seq mismatch: got %d want %d", got, want)
		}
	}
}

func TestStreamCleanTeardownNoStaleData(t *testing.T) {
	m := newMockUSB()
	defer m.install()()

	c, ring := makeTestConn()
	defer c.stream.destroy()

	const pktLen = 65536
	// Session 1: submit 4 Guest SQEs, buffer 20 extra packets on host
	for i := uint32(1); i <= 4; i++ {
		c.stream.submitGuestSQE(shmSQE{
			ReqID: i, HandleID: 1, ShmSlot: i, Length: pktLen, TimeoutMs: 250,
			Endpoint: 0x81, XferType: libusbTransferTypeBulk,
		}, 0x1111)
	}
	for seq := uint64(0); seq < 24; seq++ {
		p := m.popSubmitted(0)
		m.completeWithSeq(p, 1000+seq, libusbTransferCompleted, pktLen)
	}
	// Drain the 4 Guest CQEs (so 0 Guest SQEs are pending, just like when all 4 finish before stop()!)
	for i := 0; i < 4; i++ {
		if _, ok := popCQE(ring); !ok {
			t.Fatalf("missing initial CQE %d", i)
		}
	}

	// Explicit teardown flush (reqID=0, sent by libusb_free_transfer!)
	handled, rc := c.stream.cancelGuestReq(1, 0)
	if !handled || rc != 0 {
		t.Fatalf("expected handled=true rc=0, got %v %d", handled, rc)
	}
	m.mu.Lock()
	m.submitted = nil // clear any cancelled ptrs
	m.mu.Unlock()

	// Session 2: brand new stream on new frequency (seq starting at 9000)
	c.stream.submitGuestSQE(shmSQE{
		ReqID: 100, HandleID: 1, ShmSlot: 1, Length: pktLen, TimeoutMs: 250,
		Endpoint: 0x81, XferType: libusbTransferTypeBulk,
	}, 0x1111)
	// Must NOT receive any stale packet (1004..1023) from Session 1!
	if cqe, ok := popCQE(ring); ok {
		t.Fatalf("received stale packet from Session 1: %+v", cqe)
	}
	p := m.popSubmitted(0)
	m.completeWithSeq(p, 9000, libusbTransferCompleted, pktLen)
	cqe, ok := popCQE(ring)
	if !ok {
		t.Fatalf("expected fresh Session 2 CQE")
	}
	if got := binary.LittleEndian.Uint64(gShmBase[uint64(cqe.ShmSlot)*uint64(shmSlotSize):]); got != 9000 {
		t.Fatalf("expected fresh seq=9000, got %d", got)
	}
}

func TestStreamTerminalOverflow(t *testing.T) {
	m := newMockUSB()
	defer m.install()()

	c, ring := makeTestConn()
	defer c.stream.destroy()

	const pktLen = 65536
	c.stream.submitGuestSQE(shmSQE{
		ReqID: 1, HandleID: 1, ShmSlot: 1, Length: pktLen, TimeoutMs: 250,
		Endpoint: 0x81, XferType: libusbTransferTypeBulk,
	}, 0x2222)

	// Complete first packet (delivered to req 1), then fill entire 1024-packet host ring + trigger overflow!
	for seq := uint64(0); seq < streamRingCapacity+2; seq++ {
		m.mu.Lock()
		n := len(m.submitted)
		m.mu.Unlock()
		if n == 0 {
			break
		}
		p := m.popSubmitted(0)
		m.completeWithSeq(p, seq, libusbTransferCompleted, pktLen)
	}
	// Drain seq=0
	if _, ok := popCQE(ring); !ok {
		t.Fatalf("expected seq=0")
	}
	// Drain all valid buffered packets, then verify terminal OVERFLOW arrives cleanly!
	sawOverflow := false
	for i := 0; i < streamRingCapacity+streamHostURBs+4; i++ {
		c.stream.submitGuestSQE(shmSQE{
			ReqID: uint32(2 + i), HandleID: 1, ShmSlot: 1, Length: pktLen, TimeoutMs: 250,
			Endpoint: 0x81, XferType: libusbTransferTypeBulk,
		}, 0x2222)
		cqe, ok := popCQE(ring)
		if !ok {
			t.Fatalf("expected CQE at step %d", i)
		}
		if cqe.Status == libusbTransferOverflow {
			sawOverflow = true
			break
		}
		if cqe.Status != libusbTransferCompleted {
			t.Fatalf("unexpected status %d at step %d", cqe.Status, i)
		}
	}
	if !sawOverflow {
		t.Fatalf("expected terminal LIBUSB_TRANSFER_OVERFLOW after ring filled")
	}
}

func TestStreamMidStartupCompletionPreservesOrder(t *testing.T) {
	m := newMockUSB()
	defer m.install()()

	// Simulate real hardware completing URB 0..3 synchronously DURING the initial 0..31 submit loop!
	origSubmit := gAPI.submitTransfer
	var submittedOrder []uintptr
	submitIdx := 0
	var hwSeq uint64
	gAPI.submitTransfer = func(p uintptr) int32 {
		rc := origSubmit(p)
		submittedOrder = append(submittedOrder, p)
		submitIdx++
		// When URB #15 is submitted, complete URBs 0, 1, 2 right away while 16..31 aren't submitted yet!
		if submitIdx == 16 {
			for k := 0; k < 3; k++ {
				done := m.popSubmitted(0)
				m.completeWithSeq(done, hwSeq, libusbTransferCompleted, 65536)
				hwSeq++
			}
		}
		return rc
	}

	c, ring := makeTestConn()
	defer c.stream.destroy()

	const pktLen = 65536
	c.stream.submitGuestSQE(shmSQE{
		ReqID: 1, HandleID: 1, ShmSlot: 1, Length: pktLen, TimeoutMs: 250,
		Endpoint: 0x81, XferType: libusbTransferTypeBulk,
	}, 0x3333)

	// Drain initial req 1 (seq 0)
	cqe, ok := popCQE(ring)
	if !ok {
		t.Fatalf("expected seq=0")
	}
	if got := binary.LittleEndian.Uint64(gShmBase[uint64(cqe.ShmSlot)*uint64(shmSlotSize):]); got != 0 {
		t.Fatalf("expected seq=0, got %d", got)
	}

	// Now complete the next 60 URBs in exact hardware FIFO submission order and verify ZERO out-of-order packets!
	for i := 0; i < 60; i++ {
		done := m.popSubmitted(0)
		m.completeWithSeq(done, hwSeq, libusbTransferCompleted, pktLen)
		hwSeq++
	}
	for want := uint64(1); want < 63; want++ {
		c.stream.submitGuestSQE(shmSQE{
			ReqID: uint32(10 + want), HandleID: 1, ShmSlot: uint32(1 + (want % 4)),
			Length: pktLen, TimeoutMs: 250, Endpoint: 0x81, XferType: libusbTransferTypeBulk,
		}, 0x3333)
		cqe, ok := popCQE(ring)
		if !ok {
			t.Fatalf("missing CQE for want=%d", want)
		}
		got := binary.LittleEndian.Uint64(gShmBase[uint64(cqe.ShmSlot)*uint64(shmSlotSize):])
		if got != want {
			t.Fatalf("mid-startup ordering bug: got seq=%d want=%d", got, want)
		}
	}
}
