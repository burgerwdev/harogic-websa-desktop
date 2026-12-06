#ifndef HAROGIC_USB_BRIDGE_PROTOCOL_H
#define HAROGIC_USB_BRIDGE_PROTOCOL_H

#include <stdint.h>
#include <stddef.h>
#include <errno.h>

#ifndef _WIN32
#include <unistd.h>
#include <sys/socket.h>
#endif

#ifndef MSG_NOSIGNAL
#define MSG_NOSIGNAL 0
#endif

#define USB_BRIDGE_MAGIC 0x48555342u /* "HUSB" */
#define USB_BRIDGE_VER   1u
#define USB_BRIDGE_MAX_PAYLOAD (32u * 1024u * 1024u)

#define USB_BRIDGE_SHM_MAX_SLOTS 64u
#define USB_BRIDGE_SHM_SLOT_SIZE (512u * 1024u) /* 512 KiB/slot; 64 slots = 32 MiB */

enum usb_bridge_op {
    OP_HELLO            = 1,
    OP_LIST_DEVICES     = 2,
    OP_OPEN             = 3,
    OP_CLOSE            = 4,
    OP_GET_CONFIG       = 5,
    OP_SET_CONFIG       = 6,
    OP_CLAIM_IFACE      = 7,
    OP_RELEASE_IFACE    = 8,
    OP_SET_ALT          = 9,
    OP_CLEAR_HALT       = 10,
    OP_RESET_DEV        = 11,
    OP_KDRV_ACTIVE      = 12,
    OP_KDRV_DETACH      = 13,
    OP_KDRV_ATTACH      = 14,
    OP_GET_STR_ASCII    = 15,
    OP_CONTROL_XFER     = 16,
    OP_SUBMIT_XFER      = 17,
    OP_CANCEL_XFER      = 18,
    OP_XFER_COMPLETE    = 19,
    OP_RESET_SESSION    = 20,
    OP_RING_DOORBELL    = 21,
};

#define USB_BRIDGE_FLAG_REPLY    0x0001u
#define USB_BRIDGE_FLAG_SHM      0x0002u
#define USB_BRIDGE_FLAG_SHM_RING 0x0004u

#define USB_BRIDGE_RING_MAGIC 0x48524E47u /* "HRNG" */
#define USB_BRIDGE_RING_SIZE  256u
#define USB_BRIDGE_RING_MASK  255u

typedef struct {
    uint32_t req_id;
    uint32_t handle_id;
    uint32_t shm_slot; /* 1..63 */
    uint32_t length;
    uint32_t timeout_ms;
    uint8_t  endpoint;
    uint8_t  xfer_type;
    uint8_t  xfer_flags;
    uint8_t  pad0;
    uint32_t pad1;
    uint32_t pad2;
} usb_shm_sqe_t; /* 32 bytes */

typedef struct {
    uint32_t req_id;
    uint32_t handle_id;
    int32_t  status;
    uint32_t actual_length;
    uint32_t shm_slot; /* 1..63 */
    uint32_t pad[3];
} usb_shm_cqe_t; /* 32 bytes */

/* Lives at offset 0 of SHM (Slot 0, 512 KiB). Data slots are 1..63. */
typedef struct {
    /* Cacheline 0 (0..63): metadata */
    uint32_t magic;
    uint32_t version;
    uint32_t ring_size;
    uint32_t ring_mask;
    uint32_t _pad0[12];

    /* Cacheline 1 (64..127): guest-written */
    uint32_t sq_tail;
    uint32_t cq_head;
    uint32_t guest_asleep;
    uint32_t _pad1[13];

    /* Cacheline 2 (128..191): host-written */
    uint32_t sq_head;
    uint32_t cq_tail;
    uint32_t host_asleep;
    uint32_t _pad2[13];

    /* Cacheline 3 (192..255): reserved */
    uint32_t _pad3[16];

    /* Offset 256: 8 KiB SQ, Offset 8448: 8 KiB CQ */
    usb_shm_sqe_t sq[USB_BRIDGE_RING_SIZE];
    usb_shm_cqe_t cq[USB_BRIDGE_RING_SIZE];
} usb_shm_ring_t;

typedef struct __attribute__((packed)) {
    uint32_t magic;
    uint16_t ver;
    uint16_t op;
    uint16_t flags;
    uint16_t reserved;
    uint32_t req_id;
    uint32_t handle_id;
    int32_t  status;
    uint32_t arg;
    uint32_t payload_len;
} usb_bridge_hdr_t; /* 32 bytes */

typedef struct __attribute__((packed)) {
    uint8_t  bmRequestType;
    uint8_t  bRequest;
    uint16_t wValue;
    uint16_t wIndex;
    uint16_t wLength;
    uint32_t timeout_ms;
} usb_bridge_ctrl_req_t; /* 12 bytes */

typedef struct __attribute__((packed)) {
    uint8_t  endpoint;
    uint8_t  xfer_type; /* LIBUSB_TRANSFER_TYPE_* */
    uint8_t  xfer_flags;
    uint8_t  reserved;
    uint32_t length;
    uint32_t timeout_ms;
} usb_bridge_xfer_req_t; /* 12 bytes */

typedef struct __attribute__((packed)) {
    uint32_t dev_id;
    uint8_t  bus_number;
    uint8_t  device_address;
    uint8_t  speed;
    uint8_t  num_configs;
    uint8_t  dev_desc[18];
    uint16_t reserved;
} usb_bridge_dev_entry_t; /* 28 bytes, followed by num_configs * (u32 len + raw config bytes) */

#endif /* HAROGIC_USB_BRIDGE_PROTOCOL_H */
