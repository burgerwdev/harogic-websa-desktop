package main

import (
	"encoding/binary"
	"unsafe"
)

const (
	usbBridgeMagic      uint32 = 0x48555342 // "HUSB"
	usbBridgeVer        uint16 = 1
	usbBridgeMaxPayload uint32 = 32 * 1024 * 1024
	shmMaxSlots         uint32 = 64
	shmSlotSize         uint32 = 512 * 1024

	opHello        uint16 = 1
	opListDevices  uint16 = 2
	opOpen         uint16 = 3
	opClose        uint16 = 4
	opGetConfig    uint16 = 5
	opSetConfig    uint16 = 6
	opClaimIface   uint16 = 7
	opReleaseIface uint16 = 8
	opSetAlt       uint16 = 9
	opClearHalt    uint16 = 10
	opResetDev     uint16 = 11
	opKdrvActive   uint16 = 12
	opKdrvDetach   uint16 = 13
	opKdrvAttach   uint16 = 14
	opGetStrASCII  uint16 = 15
	opControlXfer  uint16 = 16
	opSubmitXfer   uint16 = 17
	opCancelXfer   uint16 = 18
	opXferComplete uint16 = 19
	opResetSession uint16 = 20
	opRingDoorbell uint16 = 21

	flagReply   uint16 = 0x0001
	flagSHM     uint16 = 0x0002
	flagSHMRing uint16 = 0x0004

	usbRingMagic    uint32  = 0x48524E47 // "HRNG"
	usbRingSize     uint32  = 256
	usbRingMask     uint32  = 255
	ringTokenBase   uintptr = 0x8000_0000_0000_0000
	streamTokenBase uintptr = 0x4000_0000_0000_0000
)

type shmSQE struct {
	ReqID     uint32
	HandleID  uint32
	ShmSlot   uint32
	Length    uint32
	TimeoutMs uint32
	Endpoint  uint8
	XferType  uint8
	XferFlags uint8
	Pad0      uint8
	Pad1      uint32
	Pad2      uint32
}

type shmCQE struct {
	ReqID        uint32
	HandleID     uint32
	Status       int32
	ActualLength uint32
	ShmSlot      uint32
	Pad          [3]uint32
}

type shmRing struct {
	Magic    uint32
	Version  uint32
	RingSize uint32
	RingMask uint32
	Pad0     [12]uint32

	SQTail      uint32
	CQHead      uint32
	GuestAsleep uint32
	Pad1        [13]uint32

	SQHead     uint32
	CQTail     uint32
	HostAsleep uint32
	Pad2       [13]uint32

	Pad3 [16]uint32

	SQ [256]shmSQE
	CQ [256]shmCQE
}

const (

	libusbEndpointIn           = 0x80
	libusbTransferTypeBulk     = 2
	libusbDTConfig             = 0x02
	libusbDTInterface          = 0x04
	libusbDTEndpoint           = 0x05
	libusbErrorInvalidParam    = -2
	libusbErrorAccess          = -3
	libusbErrorNoDevice        = -4
	libusbErrorNotFound        = -5
	libusbErrorNoMem           = -11
	libusbErrorNotSupported    = -12
	libusbTransferCompleted    = 0
	libusbTransferError        = 1
	libusbTransferTimedOut     = 2
	libusbTransferCancelled    = 3
	libusbTransferStall        = 4
	libusbTransferNoDevice     = 5
	libusbTransferOverflow     = 6
)

type bridgeHdr struct {
	Magic      uint32
	Ver        uint16
	Op         uint16
	Flags      uint16
	Reserved   uint16
	ReqID      uint32
	HandleID   uint32
	Status     int32
	Arg        uint32
	PayloadLen uint32
}

func decodeHdr(b []byte) bridgeHdr {
	return bridgeHdr{
		Magic:      binary.LittleEndian.Uint32(b[0:4]),
		Ver:        binary.LittleEndian.Uint16(b[4:6]),
		Op:         binary.LittleEndian.Uint16(b[6:8]),
		Flags:      binary.LittleEndian.Uint16(b[8:10]),
		Reserved:   binary.LittleEndian.Uint16(b[10:12]),
		ReqID:      binary.LittleEndian.Uint32(b[12:16]),
		HandleID:   binary.LittleEndian.Uint32(b[16:20]),
		Status:     int32(binary.LittleEndian.Uint32(b[20:24])),
		Arg:        binary.LittleEndian.Uint32(b[24:28]),
		PayloadLen: binary.LittleEndian.Uint32(b[28:32]),
	}
}

func encodeHdr(h bridgeHdr, dst []byte) {
	binary.LittleEndian.PutUint32(dst[0:4], h.Magic)
	binary.LittleEndian.PutUint16(dst[4:6], h.Ver)
	binary.LittleEndian.PutUint16(dst[6:8], h.Op)
	binary.LittleEndian.PutUint16(dst[8:10], h.Flags)
	binary.LittleEndian.PutUint16(dst[10:12], h.Reserved)
	binary.LittleEndian.PutUint32(dst[12:16], h.ReqID)
	binary.LittleEndian.PutUint32(dst[16:20], h.HandleID)
	binary.LittleEndian.PutUint32(dst[20:24], uint32(h.Status))
	binary.LittleEndian.PutUint32(dst[24:28], h.Arg)
	binary.LittleEndian.PutUint32(dst[28:32], h.PayloadLen)
}

// C-ABI structs matching libusb-1.0 on 64-bit LP64 (Linux/macOS) and LLP64 (Windows).
type libusbDeviceDescriptor struct {
	BLength            uint8
	BDescriptorType    uint8
	BcdUSB             uint16
	BDeviceClass       uint8
	BDeviceSubClass    uint8
	BDeviceProtocol    uint8
	BMaxPacketSize0    uint8
	IDVendor           uint16
	IDProduct          uint16
	BcdDevice          uint16
	IManufacturer      uint8
	IProduct           uint8
	ISerialNumber      uint8
	BNumConfigurations uint8
}

type libusbEndpointDescriptor struct {
	BLength          uint8
	BDescriptorType  uint8
	BEndpointAddress uint8
	BmAttributes     uint8
	WMaxPacketSize   uint16
	BInterval        uint8
	BRefresh         uint8
	BSynchAddress    uint8
	_                [7]byte
	Extra            uintptr
	ExtraLength      int32
	_                int32
}

type libusbInterfaceDescriptor struct {
	BLength            uint8
	BDescriptorType    uint8
	BInterfaceNumber   uint8
	BAlternateSetting  uint8
	BNumEndpoints      uint8
	BInterfaceClass    uint8
	BInterfaceSubClass uint8
	BInterfaceProtocol uint8
	IInterface         uint8
	_                  [7]byte
	Endpoint           uintptr // *libusbEndpointDescriptor
	Extra              uintptr
	ExtraLength        int32
	_                  int32
}

type libusbInterface struct {
	Altsetting    uintptr // *libusbInterfaceDescriptor
	NumAltsetting int32
	_             int32
}

type libusbConfigDescriptor struct {
	BLength             uint8
	BDescriptorType     uint8
	WTotalLength        uint16
	BNumInterfaces      uint8
	BConfigurationValue uint8
	IConfiguration      uint8
	BmAttributes        uint8
	MaxPower            uint8
	_                   [7]byte
	Interface           uintptr // *libusbInterface
	Extra               uintptr
	ExtraLength         int32
	_                   int32
}

type libusbTransfer struct {
	DevHandle     uintptr
	Flags         uint8
	Endpoint      uint8
	Type          uint8
	_             uint8
	Timeout       uint32
	Status        int32
	Length        int32
	ActualLength  int32
	_             int32
	Callback      uintptr
	UserData      uintptr
	Buffer        uintptr
	NumIsoPackets int32
	_             int32
}

func isHarogicDevice(d *libusbDeviceDescriptor) bool {
	if d.IDVendor == 0x367f || d.IDVendor == 0x6430 {
		return true
	}
	if d.IDVendor == 0x04b4 && d.IDProduct == 0x00f1 {
		return true
	}
	return false
}

func appendRawBytes(dst []byte, ptr uintptr, length int32) []byte {
	if ptr == 0 || length <= 0 {
		return dst
	}
	src := unsafe.Slice((*byte)(unsafe.Pointer(ptr)), int(length))
	return append(dst, src...)
}

func serializeConfigDesc(cfg *libusbConfigDescriptor) []byte {
	tmp := make([]byte, 0, 256)
	bLen := cfg.BLength
	if bLen == 0 {
		bLen = 9
	}
	bType := cfg.BDescriptorType
	if bType == 0 {
		bType = libusbDTConfig
	}
	tmp = append(tmp,
		bLen, bType, 0, 0,
		cfg.BNumInterfaces, cfg.BConfigurationValue, cfg.IConfiguration, cfg.BmAttributes, cfg.MaxPower,
	)
	tmp = appendRawBytes(tmp, cfg.Extra, cfg.ExtraLength)

	if cfg.Interface != 0 && cfg.BNumInterfaces > 0 {
		ifaces := unsafe.Slice((*libusbInterface)(unsafe.Pointer(cfg.Interface)), int(cfg.BNumInterfaces))
		for i := range ifaces {
			ifc := &ifaces[i]
			if ifc.Altsetting == 0 || ifc.NumAltsetting <= 0 {
				continue
			}
			alts := unsafe.Slice((*libusbInterfaceDescriptor)(unsafe.Pointer(ifc.Altsetting)), int(ifc.NumAltsetting))
			for a := range alts {
				alt := &alts[a]
				iLen := alt.BLength
				if iLen == 0 {
					iLen = 9
				}
				iType := alt.BDescriptorType
				if iType == 0 {
					iType = libusbDTInterface
				}
				tmp = append(tmp,
					iLen, iType,
					alt.BInterfaceNumber, alt.BAlternateSetting, alt.BNumEndpoints,
					alt.BInterfaceClass, alt.BInterfaceSubClass, alt.BInterfaceProtocol, alt.IInterface,
				)
				tmp = appendRawBytes(tmp, alt.Extra, alt.ExtraLength)

				if alt.Endpoint != 0 && alt.BNumEndpoints > 0 {
					eps := unsafe.Slice((*libusbEndpointDescriptor)(unsafe.Pointer(alt.Endpoint)), int(alt.BNumEndpoints))
					for e := range eps {
						ep := &eps[e]
						eLen := ep.BLength
						if eLen == 0 {
							eLen = 7
						}
						eType := ep.BDescriptorType
						if eType == 0 {
							eType = libusbDTEndpoint
						}
						tmp = append(tmp,
							eLen, eType,
							ep.BEndpointAddress, ep.BmAttributes,
							byte(ep.WMaxPacketSize&0xff), byte((ep.WMaxPacketSize>>8)&0xff),
							ep.BInterval,
						)
						tmp = appendRawBytes(tmp, ep.Extra, ep.ExtraLength)
					}
				}
			}
		}
	}

	wTotal := uint16(len(tmp))
	tmp[2] = byte(wTotal & 0xff)
	tmp[3] = byte((wTotal >> 8) & 0xff)
	return tmp
}
