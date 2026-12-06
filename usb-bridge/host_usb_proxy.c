#define _GNU_SOURCE
#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#endif

#include "protocol.h"

#include <errno.h>
#include <libusb-1.0/libusb.h>
#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#ifndef _WIN32
#include <arpa/inet.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/uio.h>
#include <sys/un.h>
#include <unistd.h>
typedef int sock_t;
#define INVALID_SOCK (-1)
#define CLOSE_SOCK(s) close(s)
#define SHUTDOWN_BOTH SHUT_RDWR
#else
typedef SOCKET sock_t;
#define INVALID_SOCK INVALID_SOCKET
#define CLOSE_SOCK(s) closesocket(s)
#define SHUTDOWN_BOTH SD_BOTH
#endif

static volatile sig_atomic_t g_quit = 0;
static sock_t g_listen_fd = INVALID_SOCK;
static char g_unix_path[512] = {0};
static char g_token[256] = {0};
static int g_verbose = 0;
static libusb_context *g_usb_ctx = NULL;
static int g_usb_stop = 0;

/* Pre-opened zero-copy SHM pool (Linux / macOS vm-ext helper mode) */
static uint8_t *g_shm_base = NULL;
static size_t g_shm_size = 0;
static uint32_t g_shm_slots = 0;

static void on_signal(int sig) {
    (void)sig;
    g_quit = 1;
    if (g_listen_fd != INVALID_SOCK) {
        shutdown(g_listen_fd, SHUTDOWN_BOTH);
    }
}

static int is_harogic_device(const struct libusb_device_descriptor *d) {
    /* Allow HAROGIC VIDs (367f, 6430) and Cypress FX3 bootloader (04b4:00f1) */
    if (d->idVendor == 0x367f || d->idVendor == 0x6430) return 1;
    if (d->idVendor == 0x04b4 && d->idProduct == 0x00f1) return 1;
    return 0;
}

typedef struct {
    uint8_t *data;
    size_t len;
    size_t cap;
} buf_t;

static int buf_reserve(buf_t *b, size_t extra) {
    if (b->len + extra <= b->cap) return 0;
    size_t ncap = b->cap ? b->cap * 2 : 4096;
    while (ncap < b->len + extra) ncap *= 2;
    uint8_t *nd = realloc(b->data, ncap);
    if (!nd) return -1;
    b->data = nd;
    b->cap = ncap;
    return 0;
}

static int buf_append(buf_t *b, const void *src, size_t n) {
    if (n == 0) return 0;
    if (buf_reserve(b, n) < 0) return -1;
    memcpy(b->data + b->len, src, n);
    b->len += n;
    return 0;
}

static int buf_append_u32(buf_t *b, uint32_t v) {
    return buf_append(b, &v, sizeof(v));
}

/* Reconstruct standard USB raw config descriptor bytes (preserving extra descriptors like SS companion). */
static int serialize_config_desc(const struct libusb_config_descriptor *cfg, buf_t *out) {
    buf_t tmp = {0};
    uint8_t chdr[9];
    chdr[0] = cfg->bLength ? cfg->bLength : 9;
    chdr[1] = cfg->bDescriptorType ? cfg->bDescriptorType : LIBUSB_DT_CONFIG;
    chdr[2] = 0; chdr[3] = 0;
    chdr[4] = cfg->bNumInterfaces;
    chdr[5] = cfg->bConfigurationValue;
    chdr[6] = cfg->iConfiguration;
    chdr[7] = cfg->bmAttributes;
    chdr[8] = cfg->MaxPower;
    if (buf_append(&tmp, chdr, 9) < 0) goto fail;
    if (cfg->extra && cfg->extra_length > 0) {
        if (buf_append(&tmp, cfg->extra, (size_t)cfg->extra_length) < 0) goto fail;
    }
    for (int i = 0; i < cfg->bNumInterfaces; i++) {
        const struct libusb_interface *iface = &cfg->interface[i];
        for (int a = 0; a < iface->num_altsetting; a++) {
            const struct libusb_interface_descriptor *alt = &iface->altsetting[a];
            uint8_t ihdr[9];
            ihdr[0] = alt->bLength ? alt->bLength : 9;
            ihdr[1] = alt->bDescriptorType ? alt->bDescriptorType : LIBUSB_DT_INTERFACE;
            ihdr[2] = alt->bInterfaceNumber;
            ihdr[3] = alt->bAlternateSetting;
            ihdr[4] = alt->bNumEndpoints;
            ihdr[5] = alt->bInterfaceClass;
            ihdr[6] = alt->bInterfaceSubClass;
            ihdr[7] = alt->bInterfaceProtocol;
            ihdr[8] = alt->iInterface;
            if (buf_append(&tmp, ihdr, 9) < 0) goto fail;
            if (alt->extra && alt->extra_length > 0) {
                if (buf_append(&tmp, alt->extra, (size_t)alt->extra_length) < 0) goto fail;
            }
            for (int e = 0; e < alt->bNumEndpoints; e++) {
                const struct libusb_endpoint_descriptor *ep = &alt->endpoint[e];
                uint8_t ehdr[7];
                ehdr[0] = ep->bLength ? ep->bLength : 7;
                ehdr[1] = ep->bDescriptorType ? ep->bDescriptorType : LIBUSB_DT_ENDPOINT;
                ehdr[2] = ep->bEndpointAddress;
                ehdr[3] = ep->bmAttributes;
                ehdr[4] = (uint8_t)(ep->wMaxPacketSize & 0xff);
                ehdr[5] = (uint8_t)((ep->wMaxPacketSize >> 8) & 0xff);
                ehdr[6] = ep->bInterval;
                if (buf_append(&tmp, ehdr, 7) < 0) goto fail;
                if (ep->extra && ep->extra_length > 0) {
                    if (buf_append(&tmp, ep->extra, (size_t)ep->extra_length) < 0) goto fail;
                }
            }
        }
    }
    uint16_t wTotal = (uint16_t)tmp.len;
    tmp.data[2] = (uint8_t)(wTotal & 0xff);
    tmp.data[3] = (uint8_t)((wTotal >> 8) & 0xff);
    if (buf_append_u32(out, (uint32_t)tmp.len) < 0) goto fail;
    if (buf_append(out, tmp.data, tmp.len) < 0) goto fail;
    free(tmp.data);
    return 0;
fail:
    free(tmp.data);
    return -1;
}

typedef struct dev_slot {
    uint32_t dev_id;
    libusb_device *dev;
} dev_slot_t;

typedef struct handle_slot {
    uint32_t handle_id;
    libusb_device_handle *h;
    uint32_t claimed_mask;
} handle_slot_t;

typedef struct inflight {
    uint32_t req_id;
    uint32_t handle_id;
    int is_in;
    int shm_slot; /* >= 0 when backed directly by g_shm_base */
    struct libusb_transfer *xfer;
    uint8_t *buf;
    struct conn *conn;
    struct inflight *next;
} inflight_t;

typedef struct conn {
    sock_t fd;
    int is_direct_ctrl;
    int authed;
    int closed;
    pthread_mutex_t write_mu;
    pthread_mutex_t state_mu;
    pthread_cond_t drain_cv;

    uint32_t next_dev_id;
    dev_slot_t *devs;
    size_t ndevs;

    uint32_t next_handle_id;
    handle_slot_t handles[32];

    inflight_t *inflight;
} conn_t;

typedef struct {
    sock_t fd;
    uint8_t *buf;
    size_t cap;
    size_t pos;
    size_t end;
} rbuf_t;

static int rbuf_read_full(rbuf_t *r, void *dst, size_t len) {
    uint8_t *out = (uint8_t *)dst;
    while (len > 0) {
        size_t avail = r->end - r->pos;
        if (avail > 0) {
            size_t take = avail < len ? avail : len;
            memcpy(out, r->buf + r->pos, take);
            r->pos += take;
            out += take;
            len -= take;
            continue;
        }
        if (len >= r->cap) {
            int n = (int)recv(r->fd, (char *)out, (int)len, 0);
            if (n < 0) {
#ifndef _WIN32
                if (errno == EINTR) continue;
#endif
                return -1;
            }
            if (n == 0) return -1;
            out += (size_t)n;
            len -= (size_t)n;
            continue;
        }
        r->pos = 0;
        r->end = 0;
        int n = (int)recv(r->fd, (char *)r->buf, (int)r->cap, 0);
        if (n < 0) {
#ifndef _WIN32
            if (errno == EINTR) continue;
#endif
            return -1;
        }
        if (n == 0) return -1;
        r->end = (size_t)n;
    }
    return 0;
}

static int send_two_parts(sock_t fd, const void *p1, size_t l1, const void *p2, size_t l2) {
#ifndef _WIN32
    struct iovec iov[2];
    int iovcnt = 0;
    if (l1 > 0) {
        iov[iovcnt].iov_base = (void *)p1;
        iov[iovcnt].iov_len = l1;
        iovcnt++;
    }
    if (l2 > 0 && p2) {
        iov[iovcnt].iov_base = (void *)p2;
        iov[iovcnt].iov_len = l2;
        iovcnt++;
    }
    struct iovec *cur = iov;
    while (iovcnt > 0) {
        struct msghdr msg;
        memset(&msg, 0, sizeof(msg));
        msg.msg_iov = cur;
        msg.msg_iovlen = (size_t)iovcnt;
        ssize_t w = sendmsg(fd, &msg, MSG_NOSIGNAL);
        if (w < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (w == 0) return -1;
        size_t rem = (size_t)w;
        while (iovcnt > 0 && rem >= cur[0].iov_len) {
            rem -= cur[0].iov_len;
            cur++;
            iovcnt--;
        }
        if (iovcnt > 0 && rem > 0) {
            cur[0].iov_base = (uint8_t *)cur[0].iov_base + rem;
            cur[0].iov_len -= rem;
        }
    }
    return 0;
#else
    const uint8_t *parts[2] = { (const uint8_t *)p1, (const uint8_t *)p2 };
    size_t lens[2] = { l1, (p2 ? l2 : 0) };
    for (int k = 0; k < 2; k++) {
        size_t sent = 0;
        while (sent < lens[k]) {
            int w = send(fd, (const char *)(parts[k] + sent), (int)(lens[k] - sent), 0);
            if (w <= 0) return -1;
            sent += (size_t)w;
        }
    }
    return 0;
#endif
}

static int conn_send(conn_t *c, uint16_t op, uint16_t flags, uint32_t req_id,
                     uint32_t handle_id, int32_t status, uint32_t arg,
                     const void *payload, uint32_t payload_len) {
    usb_bridge_hdr_t h;
    memset(&h, 0, sizeof(h));
    h.magic = USB_BRIDGE_MAGIC;
    h.ver = USB_BRIDGE_VER;
    h.op = op;
    h.flags = flags;
    h.req_id = req_id;
    h.handle_id = handle_id;
    h.status = status;
    h.arg = arg;
    h.payload_len = payload_len;

    pthread_mutex_lock(&c->write_mu);
    int rc = c->closed ? -1 : send_two_parts(c->fd, &h, sizeof(h), payload, payload_len);
    pthread_mutex_unlock(&c->write_mu);
    return rc;
}

static handle_slot_t *find_handle_locked(conn_t *c, uint32_t handle_id) {
    for (size_t i = 0; i < 32; i++) {
        if (c->handles[i].h && c->handles[i].handle_id == handle_id) {
            return &c->handles[i];
        }
    }
    return NULL;
}

static void LIBUSB_CALL on_xfer_complete(struct libusb_transfer *t) {
    inflight_t *inf = (inflight_t *)t->user_data;
    conn_t *c = inf->conn;

    pthread_mutex_lock(&c->state_mu);
    inflight_t **pp = &c->inflight;
    while (*pp) {
        if (*pp == inf) {
            *pp = inf->next;
            break;
        }
        pp = &(*pp)->next;
    }
    int is_closed = c->closed;
    pthread_cond_broadcast(&c->drain_cv);
    pthread_mutex_unlock(&c->state_mu);

    if (!is_closed) {
        uint32_t actual = (t->actual_length > 0) ? (uint32_t)t->actual_length : 0;
        if (inf->shm_slot >= 0) {
            /* Zero-copy SHM: DMA already landed directly in guest-mapped g_shm_base[slot].
             * Send only the 32-byte completion header! */
            conn_send(c, OP_XFER_COMPLETE, USB_BRIDGE_FLAG_SHM, inf->req_id, inf->handle_id,
                      (int32_t)t->status, actual, NULL, 0);
        } else {
            const void *pl = (inf->is_in && actual > 0) ? inf->buf : NULL;
            uint32_t plen = (inf->is_in && actual > 0) ? actual : 0;
            conn_send(c, OP_XFER_COMPLETE, 0, inf->req_id, inf->handle_id,
                      (int32_t)t->status, actual, pl, plen);
        }
    }

    if (inf->shm_slot < 0) {
        free(inf->buf);
    }
    libusb_free_transfer(t);
    free(inf);
}

static void cancel_and_drain_handle(conn_t *c, uint32_t handle_id, int all) {
    pthread_mutex_lock(&c->state_mu);
    for (inflight_t *p = c->inflight; p; p = p->next) {
        if (all || p->handle_id == handle_id) {
            libusb_cancel_transfer(p->xfer);
        }
    }
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    ts.tv_sec += 3;
    while (1) {
        int remaining = 0;
        for (inflight_t *p = c->inflight; p; p = p->next) {
            if (all || p->handle_id == handle_id) {
                remaining = 1;
                break;
            }
        }
        if (!remaining) break;
        if (pthread_cond_timedwait(&c->drain_cv, &c->state_mu, &ts) == ETIMEDOUT) {
            fprintf(stderr, "[usb-proxy] warning: timed out draining transfers\n");
            break;
        }
    }
    pthread_mutex_unlock(&c->state_mu);
}

static void release_all_session_resources(conn_t *c) {
    cancel_and_drain_handle(c, 0, 1);

    pthread_mutex_lock(&c->state_mu);
    for (size_t i = 0; i < 32; i++) {
        if (c->handles[i].h) {
            for (int iface = 0; iface < 32; iface++) {
                if (c->handles[i].claimed_mask & (1u << iface)) {
                    libusb_release_interface(c->handles[i].h, iface);
                }
            }
            libusb_close(c->handles[i].h);
            c->handles[i].h = NULL;
            c->handles[i].handle_id = 0;
            c->handles[i].claimed_mask = 0;
        }
    }
    for (size_t i = 0; i < c->ndevs; i++) libusb_unref_device(c->devs[i].dev);
    free(c->devs);
    c->devs = NULL;
    c->ndevs = 0;
    pthread_mutex_unlock(&c->state_mu);
}

static void handle_list_devices(conn_t *c, const usb_bridge_hdr_t *req) {
    libusb_device **list = NULL;
    ssize_t cnt = libusb_get_device_list(g_usb_ctx, &list);
    if (cnt < 0) {
        conn_send(c, OP_LIST_DEVICES, USB_BRIDGE_FLAG_REPLY, req->req_id, 0, (int32_t)cnt, 0, NULL, 0);
        return;
    }

    pthread_mutex_lock(&c->state_mu);
    for (size_t i = 0; i < c->ndevs; i++) libusb_unref_device(c->devs[i].dev);
    free(c->devs);
    c->devs = NULL;
    c->ndevs = 0;

    buf_t out = {0};
    uint32_t matched = 0;
    buf_append_u32(&out, 0);

    for (ssize_t i = 0; i < cnt; i++) {
        struct libusb_device_descriptor d;
        if (libusb_get_device_descriptor(list[i], &d) != 0) continue;
        if (!is_harogic_device(&d)) continue;

        uint32_t dev_id = ++c->next_dev_id;
        dev_slot_t *ns = realloc(c->devs, (c->ndevs + 1) * sizeof(dev_slot_t));
        if (!ns) continue;
        c->devs = ns;
        c->devs[c->ndevs].dev_id = dev_id;
        c->devs[c->ndevs].dev = libusb_ref_device(list[i]);
        c->ndevs++;

        usb_bridge_dev_entry_t ent;
        memset(&ent, 0, sizeof(ent));
        ent.dev_id = dev_id;
        ent.bus_number = libusb_get_bus_number(list[i]);
        ent.device_address = libusb_get_device_address(list[i]);
        ent.speed = (uint8_t)libusb_get_device_speed(list[i]);
        ent.num_configs = d.bNumConfigurations;
        ent.dev_desc[0]  = d.bLength;
        ent.dev_desc[1]  = d.bDescriptorType;
        ent.dev_desc[2]  = (uint8_t)(d.bcdUSB & 0xff);
        ent.dev_desc[3]  = (uint8_t)((d.bcdUSB >> 8) & 0xff);
        ent.dev_desc[4]  = d.bDeviceClass;
        ent.dev_desc[5]  = d.bDeviceSubClass;
        ent.dev_desc[6]  = d.bDeviceProtocol;
        ent.dev_desc[7]  = d.bMaxPacketSize0;
        ent.dev_desc[8]  = (uint8_t)(d.idVendor & 0xff);
        ent.dev_desc[9]  = (uint8_t)((d.idVendor >> 8) & 0xff);
        ent.dev_desc[10] = (uint8_t)(d.idProduct & 0xff);
        ent.dev_desc[11] = (uint8_t)((d.idProduct >> 8) & 0xff);
        ent.dev_desc[12] = (uint8_t)(d.bcdDevice & 0xff);
        ent.dev_desc[13] = (uint8_t)((d.bcdDevice >> 8) & 0xff);
        ent.dev_desc[14] = d.iManufacturer;
        ent.dev_desc[15] = d.iProduct;
        ent.dev_desc[16] = d.iSerialNumber;
        ent.dev_desc[17] = d.bNumConfigurations;

        buf_t cfg_buf = {0};
        uint8_t valid_cfgs = 0;
        for (uint8_t ci = 0; ci < d.bNumConfigurations; ci++) {
            struct libusb_config_descriptor *cfg = NULL;
            if (libusb_get_config_descriptor(list[i], ci, &cfg) == 0 && cfg) {
                if (serialize_config_desc(cfg, &cfg_buf) == 0) valid_cfgs++;
                libusb_free_config_descriptor(cfg);
            }
        }
        ent.num_configs = valid_cfgs;
        buf_append(&out, &ent, sizeof(ent));
        buf_append(&out, cfg_buf.data, cfg_buf.len);
        free(cfg_buf.data);
        matched++;
    }
    pthread_mutex_unlock(&c->state_mu);
    libusb_free_device_list(list, 1);

    memcpy(out.data, &matched, sizeof(matched));
    if (g_verbose) fprintf(stderr, "[usb-proxy] LIST_DEVICES -> %u Harogic device(s)\n", matched);
    conn_send(c, OP_LIST_DEVICES, USB_BRIDGE_FLAG_REPLY, req->req_id, 0, (int32_t)matched, 0, out.data, (uint32_t)out.len);
    free(out.data);
}

static void handle_open(conn_t *c, const usb_bridge_hdr_t *req) {
    pthread_mutex_lock(&c->state_mu);
    libusb_device *dev = NULL;
    for (size_t i = 0; i < c->ndevs; i++) {
        if (c->devs[i].dev_id == req->arg) {
            dev = libusb_ref_device(c->devs[i].dev);
            break;
        }
    }
    pthread_mutex_unlock(&c->state_mu);

    if (!dev) {
        conn_send(c, OP_OPEN, USB_BRIDGE_FLAG_REPLY, req->req_id, 0, LIBUSB_ERROR_NO_DEVICE, 0, NULL, 0);
        return;
    }

    libusb_device_handle *h = NULL;
    int rc = libusb_open(dev, &h);
    libusb_unref_device(dev);
    if (rc != 0) {
        fprintf(stderr, "[usb-proxy] libusb_open failed: %s\n", libusb_error_name(rc));
        conn_send(c, OP_OPEN, USB_BRIDGE_FLAG_REPLY, req->req_id, 0, rc, 0, NULL, 0);
        return;
    }

    uint32_t hid = 0;
    pthread_mutex_lock(&c->state_mu);
    for (size_t i = 0; i < 32; i++) {
        if (!c->handles[i].h) {
            hid = ++c->next_handle_id;
            c->handles[i].handle_id = hid;
            c->handles[i].h = h;
            c->handles[i].claimed_mask = 0;
            break;
        }
    }
    pthread_mutex_unlock(&c->state_mu);
    if (hid == 0) {
        libusb_close(h);
        conn_send(c, OP_OPEN, USB_BRIDGE_FLAG_REPLY, req->req_id, 0, LIBUSB_ERROR_NO_MEM, 0, NULL, 0);
        return;
    }
    if (g_verbose) fprintf(stderr, "[usb-proxy] OPEN dev_id=%u -> handle_id=%u\n", req->arg, hid);
    conn_send(c, OP_OPEN, USB_BRIDGE_FLAG_REPLY, req->req_id, hid, 0, 0, NULL, 0);
}

static void handle_close(conn_t *c, const usb_bridge_hdr_t *req) {
    cancel_and_drain_handle(c, req->handle_id, 0);
    libusb_device_handle *h = NULL;
    uint32_t mask = 0;
    pthread_mutex_lock(&c->state_mu);
    handle_slot_t *s = find_handle_locked(c, req->handle_id);
    if (s) {
        h = s->h;
        mask = s->claimed_mask;
        s->h = NULL;
        s->handle_id = 0;
        s->claimed_mask = 0;
    }
    pthread_mutex_unlock(&c->state_mu);
    if (h) {
        for (int iface = 0; iface < 32; iface++) {
            if (mask & (1u << iface)) libusb_release_interface(h, iface);
        }
        libusb_close(h);
        if (g_verbose) fprintf(stderr, "[usb-proxy] CLOSE handle_id=%u\n", req->handle_id);
    }
    conn_send(c, OP_CLOSE, USB_BRIDGE_FLAG_REPLY, req->req_id, req->handle_id, 0, 0, NULL, 0);
}

static void handle_submit_xfer(conn_t *c, const usb_bridge_hdr_t *req, const uint8_t *payload) {
    if (req->payload_len < sizeof(usb_bridge_xfer_req_t)) {
        conn_send(c, OP_XFER_COMPLETE, 0, req->req_id, req->handle_id, LIBUSB_TRANSFER_ERROR, 0, NULL, 0);
        return;
    }
    usb_bridge_xfer_req_t xr;
    memcpy(&xr, payload, sizeof(xr));
    int is_in = (xr.endpoint & 0x80) != 0;
    int use_shm = (g_shm_base != NULL) && ((req->flags & USB_BRIDGE_FLAG_SHM) != 0);
    uint16_t err_flags = use_shm ? USB_BRIDGE_FLAG_SHM : 0;

    pthread_mutex_lock(&c->state_mu);
    handle_slot_t *s = find_handle_locked(c, req->handle_id);
    libusb_device_handle *h = s ? s->h : NULL;
    pthread_mutex_unlock(&c->state_mu);

    if (!h) {
        conn_send(c, OP_XFER_COMPLETE, err_flags, req->req_id, req->handle_id, LIBUSB_TRANSFER_NO_DEVICE, 0, NULL, 0);
        return;
    }

    uint8_t *buf = NULL;
    size_t xfer_len = 0;
    int shm_slot = -1;

    if (use_shm) {
        uint32_t slot = req->arg;
        if (slot >= g_shm_slots || xr.length > USB_BRIDGE_SHM_SLOT_SIZE) {
            conn_send(c, OP_XFER_COMPLETE, USB_BRIDGE_FLAG_SHM, req->req_id, req->handle_id, LIBUSB_TRANSFER_ERROR, 0, NULL, 0);
            return;
        }
        shm_slot = (int)slot;
        xfer_len = xr.length;
        buf = g_shm_base + (size_t)slot * USB_BRIDGE_SHM_SLOT_SIZE;
    } else {
        uint32_t out_len = req->payload_len - (uint32_t)sizeof(usb_bridge_xfer_req_t);
        xfer_len = is_in ? xr.length : out_len;
        if (xfer_len > 0) {
            buf = malloc(xfer_len);
            if (!buf) {
                conn_send(c, OP_XFER_COMPLETE, 0, req->req_id, req->handle_id, LIBUSB_TRANSFER_ERROR, 0, NULL, 0);
                return;
            }
            if (!is_in && out_len > 0) {
                memcpy(buf, payload + sizeof(xr), out_len);
            }
        }
    }

    struct libusb_transfer *t = libusb_alloc_transfer(0);
    inflight_t *inf = calloc(1, sizeof(*inf));
    if (!t || !inf) {
        if (t) libusb_free_transfer(t);
        free(inf);
        if (shm_slot < 0) free(buf);
        conn_send(c, OP_XFER_COMPLETE, err_flags, req->req_id, req->handle_id, LIBUSB_TRANSFER_ERROR, 0, NULL, 0);
        return;
    }
    inf->req_id = req->req_id;
    inf->handle_id = req->handle_id;
    inf->is_in = is_in;
    inf->shm_slot = shm_slot;
    inf->xfer = t;
    inf->buf = buf;
    inf->conn = c;

    t->dev_handle = h;
    t->flags = xr.xfer_flags;
    t->endpoint = xr.endpoint;
    t->type = xr.xfer_type;
    t->timeout = xr.timeout_ms;
    t->buffer = buf;
    t->length = (int)xfer_len;
    t->callback = on_xfer_complete;
    t->user_data = inf;

    pthread_mutex_lock(&c->state_mu);
    inf->next = c->inflight;
    c->inflight = inf;
    pthread_mutex_unlock(&c->state_mu);

    int rc = libusb_submit_transfer(t);
    if (rc != 0) {
        pthread_mutex_lock(&c->state_mu);
        inflight_t **pp = &c->inflight;
        while (*pp) {
            if (*pp == inf) { *pp = inf->next; break; }
            pp = &(*pp)->next;
        }
        pthread_cond_broadcast(&c->drain_cv);
        pthread_mutex_unlock(&c->state_mu);

        int32_t st = (rc == LIBUSB_ERROR_NO_DEVICE) ? LIBUSB_TRANSFER_NO_DEVICE : LIBUSB_TRANSFER_ERROR;
        conn_send(c, OP_XFER_COMPLETE, err_flags, req->req_id, req->handle_id, st, 0, NULL, 0);
        if (shm_slot < 0) free(buf);
        libusb_free_transfer(t);
        free(inf);
    }
}

static void *conn_thread(void *arg) {
    conn_t *c = (conn_t *)arg;
    rbuf_t rb;
    rb.fd = c->fd;
    rb.cap = 64 * 1024;
    rb.buf = malloc(rb.cap);
    rb.pos = 0;
    rb.end = 0;

    uint8_t small_pl[256];
    while (!g_quit && rb.buf) {
        usb_bridge_hdr_t req;
        if (rbuf_read_full(&rb, &req, sizeof(req)) < 0) break;
        if (req.magic != USB_BRIDGE_MAGIC || req.ver != USB_BRIDGE_VER || req.payload_len > USB_BRIDGE_MAX_PAYLOAD) {
            fprintf(stderr, "[usb-proxy] invalid frame header (magic=0x%x len=%u)\n", req.magic, req.payload_len);
            break;
        }
        uint8_t *payload = NULL;
        int heap_pl = 0;
        if (req.payload_len > 0) {
            if (req.payload_len <= sizeof(small_pl)) {
                payload = small_pl;
            } else {
                payload = malloc(req.payload_len);
                heap_pl = 1;
            }
            if (!payload || rbuf_read_full(&rb, payload, req.payload_len) < 0) {
                if (heap_pl) free(payload);
                break;
            }
        }

        if (req.op == OP_RESET_SESSION) {
            if (g_verbose) fprintf(stderr, "[usb-proxy] RESET_SESSION req_id=%u\n", req.req_id);
            release_all_session_resources(c);
            conn_send(c, OP_RESET_SESSION, USB_BRIDGE_FLAG_REPLY, req.req_id, 0, 0, 0, NULL, 0);
            if (heap_pl) free(payload);
            continue;
        }

        if (req.op == OP_HELLO) {
            int ok = 1;
            if (!c->is_direct_ctrl && g_token[0] != '\0') {
                size_t tlen = strlen(g_token);
                ok = (req.payload_len == tlen && payload && memcmp(payload, g_token, tlen) == 0);
            }
            c->authed = ok;
            uint32_t shm_cap = g_shm_base ? g_shm_slots : 0;
            conn_send(c, OP_HELLO, USB_BRIDGE_FLAG_REPLY | (g_shm_base ? USB_BRIDGE_FLAG_SHM : 0),
                      req.req_id, 0, ok ? 0 : LIBUSB_ERROR_ACCESS, shm_cap, NULL, 0);
            if (heap_pl) free(payload);
            if (!ok) break;
            continue;
        }
        if (!c->is_direct_ctrl && g_token[0] != '\0' && !c->authed) {
            conn_send(c, req.op, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, LIBUSB_ERROR_ACCESS, 0, NULL, 0);
            if (heap_pl) free(payload);
            break;
        }

        switch (req.op) {
        case OP_LIST_DEVICES:
            handle_list_devices(c, &req);
            break;
        case OP_OPEN:
            handle_open(c, &req);
            break;
        case OP_CLOSE:
            handle_close(c, &req);
            break;
        case OP_SUBMIT_XFER:
            handle_submit_xfer(c, &req, payload);
            break;
        case OP_CANCEL_XFER: {
            int rc = LIBUSB_ERROR_NOT_FOUND;
            pthread_mutex_lock(&c->state_mu);
            for (inflight_t *p = c->inflight; p; p = p->next) {
                if (p->req_id == req.arg) {
                    rc = libusb_cancel_transfer(p->xfer);
                    break;
                }
            }
            pthread_mutex_unlock(&c->state_mu);
            conn_send(c, OP_CANCEL_XFER, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, rc, 0, NULL, 0);
            break;
        }
        default: {
            pthread_mutex_lock(&c->state_mu);
            handle_slot_t *s = find_handle_locked(c, req.handle_id);
            libusb_device_handle *h = s ? s->h : NULL;
            pthread_mutex_unlock(&c->state_mu);
            if (!h) {
                conn_send(c, req.op, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, LIBUSB_ERROR_NO_DEVICE, 0, NULL, 0);
                break;
            }
            if (req.op == OP_GET_CONFIG) {
                int cfg = 0;
                int rc = libusb_get_configuration(h, &cfg);
                conn_send(c, req.op, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, rc, (uint32_t)cfg, NULL, 0);
            } else if (req.op == OP_SET_CONFIG) {
                int rc = libusb_set_configuration(h, (int)req.arg);
                conn_send(c, req.op, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, rc, 0, NULL, 0);
            } else if (req.op == OP_CLAIM_IFACE) {
                int rc = libusb_claim_interface(h, (int)req.arg);
                if (rc == 0 && req.arg < 32) {
                    pthread_mutex_lock(&c->state_mu);
                    handle_slot_t *s2 = find_handle_locked(c, req.handle_id);
                    if (s2) s2->claimed_mask |= (1u << req.arg);
                    pthread_mutex_unlock(&c->state_mu);
                }
                conn_send(c, req.op, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, rc, 0, NULL, 0);
            } else if (req.op == OP_RELEASE_IFACE) {
                int rc = libusb_release_interface(h, (int)req.arg);
                if (rc == 0 && req.arg < 32) {
                    pthread_mutex_lock(&c->state_mu);
                    handle_slot_t *s2 = find_handle_locked(c, req.handle_id);
                    if (s2) s2->claimed_mask &= ~(1u << req.arg);
                    pthread_mutex_unlock(&c->state_mu);
                }
                conn_send(c, req.op, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, rc, 0, NULL, 0);
            } else if (req.op == OP_SET_ALT) {
                int iface = (int)(req.arg >> 16);
                int alt = (int)(req.arg & 0xffff);
                int rc = libusb_set_interface_alt_setting(h, iface, alt);
                conn_send(c, req.op, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, rc, 0, NULL, 0);
            } else if (req.op == OP_CLEAR_HALT) {
                int rc = libusb_clear_halt(h, (unsigned char)(req.arg & 0xff));
                conn_send(c, req.op, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, rc, 0, NULL, 0);
            } else if (req.op == OP_RESET_DEV) {
                int rc = libusb_reset_device(h);
                conn_send(c, req.op, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, rc, 0, NULL, 0);
            } else if (req.op == OP_KDRV_ACTIVE) {
                int rc = libusb_kernel_driver_active(h, (int)req.arg);
                if (rc == LIBUSB_ERROR_NOT_SUPPORTED) rc = 0;
                conn_send(c, req.op, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, rc, 0, NULL, 0);
            } else if (req.op == OP_KDRV_DETACH) {
                int rc = libusb_detach_kernel_driver(h, (int)req.arg);
                if (rc == LIBUSB_ERROR_NOT_SUPPORTED || rc == LIBUSB_ERROR_NOT_FOUND) rc = 0;
                conn_send(c, req.op, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, rc, 0, NULL, 0);
            } else if (req.op == OP_KDRV_ATTACH) {
                int rc = libusb_attach_kernel_driver(h, (int)req.arg);
                if (rc == LIBUSB_ERROR_NOT_SUPPORTED) rc = 0;
                conn_send(c, req.op, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, rc, 0, NULL, 0);
            } else if (req.op == OP_GET_STR_ASCII) {
                uint8_t idx = (uint8_t)(req.arg >> 16);
                uint16_t max_len = (uint16_t)(req.arg & 0xffff);
                if (max_len > 1024) max_len = 1024;
                unsigned char sbuf[1025];
                int rc = libusb_get_string_descriptor_ascii(h, idx, sbuf, max_len);
                conn_send(c, req.op, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, rc, 0,
                          rc > 0 ? sbuf : NULL, rc > 0 ? (uint32_t)rc : 0);
            } else if (req.op == OP_CONTROL_XFER) {
                if (req.payload_len < sizeof(usb_bridge_ctrl_req_t)) {
                    conn_send(c, req.op, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, LIBUSB_ERROR_INVALID_PARAM, 0, NULL, 0);
                    break;
                }
                usb_bridge_ctrl_req_t cr;
                memcpy(&cr, payload, sizeof(cr));
                int is_in = (cr.bmRequestType & LIBUSB_ENDPOINT_IN) != 0;
                unsigned char *cbuf = cr.wLength > 0 ? calloc(1, cr.wLength) : NULL;
                if (!is_in && cr.wLength > 0) {
                    size_t avail = req.payload_len - sizeof(cr);
                    memcpy(cbuf, payload + sizeof(cr), avail < cr.wLength ? avail : cr.wLength);
                }
                int rc = libusb_control_transfer(h, cr.bmRequestType, cr.bRequest, cr.wValue,
                                                 cr.wIndex, cbuf, cr.wLength, cr.timeout_ms);
                conn_send(c, req.op, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, rc, 0,
                          (is_in && rc > 0) ? cbuf : NULL, (is_in && rc > 0) ? (uint32_t)rc : 0);
                free(cbuf);
            } else {
                conn_send(c, req.op, USB_BRIDGE_FLAG_REPLY, req.req_id, req.handle_id, LIBUSB_ERROR_NOT_SUPPORTED, 0, NULL, 0);
            }
            break;
        }
        }
        if (heap_pl) free(payload);
    }
    free(rb.buf);

    pthread_mutex_lock(&c->write_mu);
    c->closed = 1;
    pthread_mutex_unlock(&c->write_mu);

    release_all_session_resources(c);

    CLOSE_SOCK(c->fd);
    pthread_mutex_destroy(&c->write_mu);
    pthread_mutex_destroy(&c->state_mu);
    pthread_cond_destroy(&c->drain_cv);
    free(c);
    return NULL;
}

static void *usb_event_thread(void *arg) {
    (void)arg;
    while (!g_usb_stop) {
        struct timeval tv = { 0, 200000 };
        libusb_handle_events_timeout_completed(g_usb_ctx, &tv, &g_usb_stop);
    }
    return NULL;
}

int main(int argc, char **argv) {
    const char *tcp_addr = NULL;
    int shm_fd = -1;
    int ctrl_fd = -1;
    size_t shm_size = 32u * 1024u * 1024u;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--unix") == 0 && i + 1 < argc) {
            snprintf(g_unix_path, sizeof(g_unix_path), "%s", argv[++i]);
        } else if (strcmp(argv[i], "--tcp") == 0 && i + 1 < argc) {
            tcp_addr = argv[++i];
        } else if (strcmp(argv[i], "--shm-fd") == 0 && i + 1 < argc) {
            shm_fd = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--ctrl-fd") == 0 && i + 1 < argc) {
            ctrl_fd = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--shm-size") == 0 && i + 1 < argc) {
            shm_size = (size_t)strtoull(argv[++i], NULL, 10);
        } else if (strcmp(argv[i], "--token") == 0 && i + 1 < argc) {
            snprintf(g_token, sizeof(g_token), "%s", argv[++i]);
        } else if (strcmp(argv[i], "-v") == 0 || strcmp(argv[i], "--verbose") == 0) {
            g_verbose = 1;
        } else {
            fprintf(stderr, "Usage: %s (--shm-fd N --ctrl-fd M [--shm-size BYTES] | --unix PATH | --tcp HOST:PORT) [--token HEX] [-v]\n", argv[0]);
            return 2;
        }
    }
    if (shm_fd < 0 && !g_unix_path[0] && !tcp_addr) {
        fprintf(stderr, "Must specify --shm-fd/--ctrl-fd, --unix PATH, or --tcp HOST:PORT\n");
        return 2;
    }

#ifdef _WIN32
    WSADATA wsa;
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) {
        fprintf(stderr, "[usb-proxy] WSAStartup failed\n");
        return 1;
    }
#else
    signal(SIGPIPE, SIG_IGN);
#endif
    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);

    int rc = libusb_init(&g_usb_ctx);
    if (rc != 0) {
        fprintf(stderr, "[usb-proxy] libusb_init failed: %s\n", libusb_error_name(rc));
        return 1;
    }

    pthread_t ev_tid;
    if (pthread_create(&ev_tid, NULL, usb_event_thread, NULL) != 0) {
        fprintf(stderr, "[usb-proxy] failed to start usb event thread\n");
        return 1;
    }

#ifndef _WIN32
    if (shm_fd >= 0 && ctrl_fd >= 0) {
        void *mapped = mmap(NULL, shm_size, PROT_READ | PROT_WRITE, MAP_SHARED, shm_fd, 0);
        if (mapped == MAP_FAILED) {
            perror("[usb-proxy] mmap shm-fd");
            return 1;
        }
        g_shm_base = (uint8_t *)mapped;
        g_shm_size = shm_size;
        uint32_t slots = (uint32_t)(shm_size / USB_BRIDGE_SHM_SLOT_SIZE);
        if (slots > USB_BRIDGE_SHM_MAX_SLOTS) slots = USB_BRIDGE_SHM_MAX_SLOTS;
        g_shm_slots = slots;
        close(shm_fd);

#ifdef SO_NOSIGPIPE
        int one = 1;
        setsockopt(ctrl_fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
#endif
        if (g_verbose) {
            fprintf(stderr, "[usb-proxy] SHM zero-copy active: %zu bytes (%u slots x %u KiB), ctrl_fd=%d\n",
                    g_shm_size, g_shm_slots, USB_BRIDGE_SHM_SLOT_SIZE / 1024u, ctrl_fd);
        }

        conn_t *c = calloc(1, sizeof(*c));
        if (!c) return 1;
        c->fd = ctrl_fd;
        c->is_direct_ctrl = 1;
        c->authed = 1;
        pthread_mutex_init(&c->write_mu, NULL);
        pthread_mutex_init(&c->state_mu, NULL);
        pthread_cond_init(&c->drain_cv, NULL);

        conn_thread(c);

        munmap(g_shm_base, g_shm_size);
        g_usb_stop = 1;
        libusb_interrupt_event_handler(g_usb_ctx);
        pthread_join(ev_tid, NULL);
        libusb_exit(g_usb_ctx);
        return 0;
    }
#endif

    if (g_unix_path[0]) {
#ifndef _WIN32
        unlink(g_unix_path);
        g_listen_fd = socket(AF_UNIX, SOCK_STREAM, 0);
        if (g_listen_fd < 0) { perror("socket"); return 1; }
        struct sockaddr_un un;
        memset(&un, 0, sizeof(un));
        un.sun_family = AF_UNIX;
        snprintf(un.sun_path, sizeof(un.sun_path), "%s", g_unix_path);
        if (bind(g_listen_fd, (struct sockaddr *)&un, sizeof(un)) < 0) { perror("bind"); return 1; }
        chmod(g_unix_path, 0600);
        if (listen(g_listen_fd, 8) < 0) { perror("listen"); return 1; }
        if (g_verbose) fprintf(stderr, "[usb-proxy] listening on unix://%s\n", g_unix_path);
#else
        fprintf(stderr, "[usb-proxy] --unix not supported on Windows; use --tcp\n");
        return 2;
#endif
    } else {
        char host[128] = "127.0.0.1";
        int port = 0;
        const char *colon = strrchr(tcp_addr, ':');
        if (!colon) { fprintf(stderr, "invalid --tcp\n"); return 2; }
        size_t hlen = (size_t)(colon - tcp_addr);
        if (hlen >= sizeof(host)) hlen = sizeof(host) - 1;
        memcpy(host, tcp_addr, hlen);
        host[hlen] = '\0';
        port = atoi(colon + 1);

        g_listen_fd = socket(AF_INET, SOCK_STREAM, 0);
        if (g_listen_fd == INVALID_SOCK) { perror("socket"); return 1; }
        int one = 1;
        setsockopt(g_listen_fd, SOL_SOCKET, SO_REUSEADDR, (const char *)&one, sizeof(one));
        struct sockaddr_in in;
        memset(&in, 0, sizeof(in));
        in.sin_family = AF_INET;
        in.sin_port = htons((uint16_t)port);
        inet_pton(AF_INET, host, &in.sin_addr);
        if (bind(g_listen_fd, (struct sockaddr *)&in, sizeof(in)) < 0) { perror("bind"); return 1; }
        if (listen(g_listen_fd, 8) < 0) { perror("listen"); return 1; }
        if (g_verbose) fprintf(stderr, "[usb-proxy] listening on tcp://%s:%d\n", host, port);
    }

    while (!g_quit) {
        sock_t cfd = accept(g_listen_fd, NULL, NULL);
        if (cfd == INVALID_SOCK) {
#ifndef _WIN32
            if (errno == EINTR) continue;
#endif
            if (g_quit) break;
            perror("accept");
            break;
        }
        int buf_sz = 1024 * 1024;
        setsockopt(cfd, SOL_SOCKET, SO_SNDBUF, (const char *)&buf_sz, sizeof(buf_sz));
        setsockopt(cfd, SOL_SOCKET, SO_RCVBUF, (const char *)&buf_sz, sizeof(buf_sz));
#ifdef SO_NOSIGPIPE
        int nosig = 1;
        setsockopt(cfd, SOL_SOCKET, SO_NOSIGPIPE, &nosig, sizeof(nosig));
#endif
        if (tcp_addr) {
            int one = 1;
            setsockopt(cfd, IPPROTO_TCP, TCP_NODELAY, (const char *)&one, sizeof(one));
        }

        conn_t *c = calloc(1, sizeof(*c));
        if (!c) { CLOSE_SOCK(cfd); continue; }
        c->fd = cfd;
        pthread_mutex_init(&c->write_mu, NULL);
        pthread_mutex_init(&c->state_mu, NULL);
        pthread_cond_init(&c->drain_cv, NULL);

        pthread_t tid;
        if (pthread_create(&tid, NULL, conn_thread, c) == 0) {
            pthread_detach(tid);
        } else {
            CLOSE_SOCK(cfd);
            free(c);
        }
    }

    if (g_listen_fd != INVALID_SOCK) CLOSE_SOCK(g_listen_fd);
#ifndef _WIN32
    if (g_unix_path[0]) unlink(g_unix_path);
#endif

    g_usb_stop = 1;
    libusb_interrupt_event_handler(g_usb_ctx);
    pthread_join(ev_tid, NULL);
    libusb_exit(g_usb_ctx);
#ifdef _WIN32
    WSACleanup();
#endif
    return 0;
}
