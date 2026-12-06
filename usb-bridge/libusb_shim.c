#define _GNU_SOURCE
#include "protocol.h"

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <libusb-1.0/libusb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/uio.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

typedef struct raw_cfg {
    uint8_t *bytes;
    uint32_t len;
} raw_cfg_t;

struct libusb_device {
    int refcnt;
    libusb_context *ctx;
    uint32_t dev_id;
    uint8_t bus_number;
    uint8_t device_address;
    int speed;
    struct libusb_device_descriptor desc;
    uint8_t num_configs;
    raw_cfg_t *cfgs;
};

struct libusb_device_handle {
    libusb_context *ctx;
    libusb_device *dev;
    uint32_t handle_id;
};

typedef struct sync_waiter {
    uint32_t req_id;
    int done;
    usb_bridge_hdr_t reply_hdr;
    uint8_t *reply_payload;
    pthread_cond_t cv;
    struct sync_waiter *next;
} sync_waiter_t;

typedef struct pending_xfer {
    uint32_t req_id;
    int is_sync;
    int is_in;
    int shm_slot; /* >= 0 when backed by SHM zero-copy slot */
    struct libusb_transfer *xfer; /* for async */
    /* for sync bulk/int */
    uint8_t *sync_buf;
    int sync_buf_len;
    int sync_actual;
    int sync_status;
    int sync_done;
    pthread_cond_t sync_cv;
    struct pending_xfer *next;
} pending_xfer_t;

typedef struct completed_node {
    struct libusb_transfer *xfer;
    struct completed_node *next;
} completed_node_t;

struct libusb_context {
    int fd;
    int is_shm;
    int empty_only;
    uint8_t *shm_base;
    size_t shm_size;
    uint32_t shm_slots;
    uint64_t shm_used_mask;
    int shm_waiters;
    pthread_cond_t shm_slot_cv;
    usb_shm_ring_t *shm_ring;
    struct libusb_transfer *ring_xfers[USB_BRIDGE_SHM_MAX_SLOTS];
    uint32_t ring_req_ids[USB_BRIDGE_SHM_MAX_SLOTS];
    uint8_t ring_is_in[USB_BRIDGE_SHM_MAX_SLOTS];
    uint8_t stream_active;
    uint32_t stream_handle_id;

    int dead;
    int closing;
    uint32_t next_req_id;
    pthread_t reader_tid;
    pthread_mutex_t write_mu;
    pthread_mutex_t mu;
    int event_waiters;
    pthread_cond_t events_cv;

    sync_waiter_t *waiters;
    pending_xfer_t *inflight;
    completed_node_t *comp_head;
    completed_node_t *comp_tail;
};

static pthread_mutex_t g_default_mu = PTHREAD_MUTEX_INITIALIZER;
static libusb_context *g_default_ctx = NULL;
static libusb_context *g_stream_ctx = NULL;

static libusb_context *resolve_ctx(libusb_context *ctx) {
    if (ctx) return ctx;
    pthread_mutex_lock(&g_default_mu);
    libusb_context *d = g_default_ctx;
    pthread_mutex_unlock(&g_default_mu);
    return d;
}

static uint32_t next_req(libusb_context *ctx) {
    pthread_mutex_lock(&ctx->mu);
    uint32_t id = ++ctx->next_req_id;
    if (id == 0) id = ++ctx->next_req_id;
    pthread_mutex_unlock(&ctx->mu);
    return id;
}

static int alloc_shm_slot_locked(libusb_context *ctx) {
    uint64_t avail_mask = (ctx->shm_slots >= 64) ? ~0ULL : ((1ULL << ctx->shm_slots) - 1ULL);
    while (!ctx->dead && (ctx->shm_used_mask & avail_mask) == avail_mask) {
        ctx->shm_waiters++;
        pthread_cond_wait(&ctx->shm_slot_cv, &ctx->mu);
        ctx->shm_waiters--;
    }
    if (ctx->dead) return -1;
    uint64_t free_bits = avail_mask & ~ctx->shm_used_mask;
    int slot = __builtin_ctzll(free_bits);
    ctx->shm_used_mask |= (1ULL << slot);
    return slot;
}

static void free_shm_slot_locked(libusb_context *ctx, int slot) {
    if (slot < 0 || slot >= 64) return;
    ctx->shm_used_mask &= ~(1ULL << slot);
    if (ctx->shm_waiters > 0) {
        pthread_cond_signal(&ctx->shm_slot_cv);
    }
}

static int alloc_shm_slot(libusb_context *ctx) {
    pthread_mutex_lock(&ctx->mu);
    int slot = alloc_shm_slot_locked(ctx);
    pthread_mutex_unlock(&ctx->mu);
    return slot;
}

static void free_shm_slot(libusb_context *ctx, int slot) {
    if (slot < 0 || slot >= 64) return;
    pthread_mutex_lock(&ctx->mu);
    free_shm_slot_locked(ctx, slot);
    pthread_mutex_unlock(&ctx->mu);
}

static int write_fd_full(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    size_t sent = 0;
    while (sent < len) {
        ssize_t w = write(fd, p + sent, len - sent);
        if (w < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (w == 0) return -1;
        sent += (size_t)w;
    }
    return 0;
}

static int sendmsg_full(int fd, struct iovec *iov, int iovcnt) {
    while (iovcnt > 0) {
        struct msghdr msg;
        memset(&msg, 0, sizeof(msg));
        msg.msg_iov = iov;
        msg.msg_iovlen = (size_t)iovcnt;
        ssize_t w = sendmsg(fd, &msg, MSG_NOSIGNAL);
        if (w < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (w == 0) return -1;
        size_t rem = (size_t)w;
        while (iovcnt > 0 && rem >= iov[0].iov_len) {
            rem -= iov[0].iov_len;
            iov++;
            iovcnt--;
        }
        if (iovcnt > 0 && rem > 0) {
            iov[0].iov_base = (uint8_t *)iov[0].iov_base + rem;
            iov[0].iov_len -= rem;
        }
    }
    return 0;
}

static int send_frame_flags(libusb_context *ctx, uint16_t op, uint16_t flags, uint32_t req_id,
                            uint32_t handle_id, uint32_t arg,
                            const void *p1, uint32_t l1,
                            const void *p2, uint32_t l2) {
    usb_bridge_hdr_t h;
    memset(&h, 0, sizeof(h));
    h.magic = USB_BRIDGE_MAGIC;
    h.ver = USB_BRIDGE_VER;
    h.op = op;
    h.flags = flags;
    h.req_id = req_id;
    h.handle_id = handle_id;
    h.arg = arg;
    h.payload_len = l1 + l2;

    if (ctx->is_shm) {
        size_t total = sizeof(h) + (size_t)l1 + (size_t)l2;
        uint8_t stack[512];
        int rc = 0;
        pthread_mutex_lock(&ctx->write_mu);
        if (ctx->dead) {
            rc = -1;
        } else if (total <= sizeof(stack)) {
            memcpy(stack, &h, sizeof(h));
            if (l1 > 0 && p1) memcpy(stack + sizeof(h), p1, l1);
            if (l2 > 0 && p2) memcpy(stack + sizeof(h) + l1, p2, l2);
            rc = write_fd_full(ctx->fd, stack, total);
        } else {
            rc = write_fd_full(ctx->fd, &h, sizeof(h));
            if (rc == 0 && l1 > 0 && p1) rc = write_fd_full(ctx->fd, p1, l1);
            if (rc == 0 && l2 > 0 && p2) rc = write_fd_full(ctx->fd, p2, l2);
        }
        pthread_mutex_unlock(&ctx->write_mu);
        return rc;
    }

    struct iovec iov[3];
    int cnt = 0;
    iov[cnt].iov_base = &h;
    iov[cnt].iov_len = sizeof(h);
    cnt++;
    if (l1 > 0 && p1) {
        iov[cnt].iov_base = (void *)p1;
        iov[cnt].iov_len = l1;
        cnt++;
    }
    if (l2 > 0 && p2) {
        iov[cnt].iov_base = (void *)p2;
        iov[cnt].iov_len = l2;
        cnt++;
    }

    pthread_mutex_lock(&ctx->write_mu);
    int rc = ctx->dead ? -1 : sendmsg_full(ctx->fd, iov, cnt);
    pthread_mutex_unlock(&ctx->write_mu);
    return rc;
}

static int send_frame(libusb_context *ctx, uint16_t op, uint32_t req_id,
                      uint32_t handle_id, uint32_t arg,
                      const void *p1, uint32_t l1,
                      const void *p2, uint32_t l2) {
    return send_frame_flags(ctx, op, 0, req_id, handle_id, arg, p1, l1, p2, l2);
}

static int rpc_call_flags(libusb_context *ctx, uint16_t op, uint16_t flags, uint32_t handle_id, uint32_t arg,
                          const void *p1, uint32_t l1, const void *p2, uint32_t l2,
                          usb_bridge_hdr_t *out_hdr, uint8_t **out_payload) {
    if (!ctx || ctx->dead) return LIBUSB_ERROR_NO_DEVICE;
    sync_waiter_t w;
    memset(&w, 0, sizeof(w));
    w.req_id = next_req(ctx);
    pthread_cond_init(&w.cv, NULL);

    pthread_mutex_lock(&ctx->mu);
    if (ctx->dead) {
        pthread_mutex_unlock(&ctx->mu);
        pthread_cond_destroy(&w.cv);
        return LIBUSB_ERROR_NO_DEVICE;
    }
    w.next = ctx->waiters;
    ctx->waiters = &w;
    pthread_mutex_unlock(&ctx->mu);

    if (send_frame_flags(ctx, op, flags, w.req_id, handle_id, arg, p1, l1, p2, l2) < 0) {
        pthread_mutex_lock(&ctx->mu);
        sync_waiter_t **pp = &ctx->waiters;
        while (*pp) {
            if (*pp == &w) { *pp = w.next; break; }
            pp = &(*pp)->next;
        }
        pthread_mutex_unlock(&ctx->mu);
        pthread_cond_destroy(&w.cv);
        return LIBUSB_ERROR_IO;
    }

    pthread_mutex_lock(&ctx->mu);
    while (!w.done && !ctx->dead) {
        pthread_cond_wait(&w.cv, &ctx->mu);
    }
    int ok = w.done;
    if (!ok) {
        sync_waiter_t **pp = &ctx->waiters;
        while (*pp) {
            if (*pp == &w) { *pp = w.next; break; }
            pp = &(*pp)->next;
        }
    }
    pthread_mutex_unlock(&ctx->mu);
    pthread_cond_destroy(&w.cv);

    if (!ok) {
        free(w.reply_payload);
        return LIBUSB_ERROR_NO_DEVICE;
    }
    if (out_hdr) *out_hdr = w.reply_hdr;
    if (out_payload) {
        *out_payload = w.reply_payload;
    } else {
        free(w.reply_payload);
    }
    return 0;
}

static int rpc_call(libusb_context *ctx, uint16_t op, uint32_t handle_id, uint32_t arg,
                    const void *p1, uint32_t l1, const void *p2, uint32_t l2,
                    usb_bridge_hdr_t *out_hdr, uint8_t **out_payload) {
    return rpc_call_flags(ctx, op, 0, handle_id, arg, p1, l1, p2, l2, out_hdr, out_payload);
}

static void push_completed_locked(libusb_context *ctx, struct libusb_transfer *t, int notify) {
    completed_node_t *n = malloc(sizeof(*n));
    if (!n) return;
    n->xfer = t;
    n->next = NULL;
    if (ctx->comp_tail) ctx->comp_tail->next = n;
    else ctx->comp_head = n;
    ctx->comp_tail = n;
    if (notify && ctx->event_waiters > 0) {
        pthread_cond_broadcast(&ctx->events_cv);
    }
}

typedef struct {
    int fd;
    int is_shm;
    uint8_t *buf;
    size_t cap;
    size_t pos;
    size_t end;
} rbuf_t;

static ssize_t rbuf_raw_read(rbuf_t *r, void *dst, size_t len) {
    return r->is_shm ? read(r->fd, dst, len) : recv(r->fd, dst, len, 0);
}

static int rbuf_read(rbuf_t *r, void *dst, size_t len) {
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
        /* Large reads bypass copy directly into caller buffer when ring is empty */
        if (len >= 65536) {
            ssize_t n = rbuf_raw_read(r, out, len);
            if (n < 0) { if (errno == EINTR) continue; return -1; }
            if (n == 0) return -1;
            out += (size_t)n;
            len -= (size_t)n;
            continue;
        }
        r->pos = 0;
        r->end = 0;
        ssize_t n = rbuf_raw_read(r, r->buf, r->cap);
        if (n < 0) { if (errno == EINTR) continue; return -1; }
        if (n == 0) return -1;
        r->end = (size_t)n;
    }
    return 0;
}

static void rbuf_discard(rbuf_t *r, uint32_t len) {
    uint8_t sink[4096];
    while (len > 0) {
        uint32_t chunk = len > sizeof(sink) ? (uint32_t)sizeof(sink) : len;
        if (rbuf_read(r, sink, chunk) < 0) break;
        len -= chunk;
    }
}

static void *reader_thread(void *arg) {
    libusb_context *ctx = (libusb_context *)arg;
    rbuf_t rb;
    rb.fd = ctx->fd;
    rb.is_shm = ctx->is_shm;
    rb.cap = ctx->is_shm ? (32 * 1024) : (256 * 1024);
    rb.buf = malloc(rb.cap);
    rb.pos = 0;
    rb.end = 0;

    int deferred_event_notify = 0;

    while (!ctx->closing && rb.buf) {
        if (deferred_event_notify && (rb.end - rb.pos) < sizeof(usb_bridge_hdr_t)) {
            pthread_mutex_lock(&ctx->mu);
            if (ctx->event_waiters > 0) {
                pthread_cond_broadcast(&ctx->events_cv);
            }
            pthread_mutex_unlock(&ctx->mu);
            deferred_event_notify = 0;
        }
        usb_bridge_hdr_t h;
        if (rbuf_read(&rb, &h, sizeof(h)) < 0) break;
        if (h.magic != USB_BRIDGE_MAGIC || h.ver != USB_BRIDGE_VER || h.payload_len > USB_BRIDGE_MAX_PAYLOAD) {
            break;
        }
        if (h.op == OP_RESET_SESSION && ctx->closing) {
            if (h.payload_len > 0) rbuf_discard(&rb, h.payload_len);
            break;
        }
        if (h.op == OP_RING_DOORBELL) {
            if (h.payload_len > 0) rbuf_discard(&rb, h.payload_len);
            if ((rb.end - rb.pos) < sizeof(usb_bridge_hdr_t)) {
                pthread_mutex_lock(&ctx->mu);
                if (ctx->event_waiters > 0) {
                    pthread_cond_broadcast(&ctx->events_cv);
                }
                pthread_mutex_unlock(&ctx->mu);
                deferred_event_notify = 0;
            } else {
                deferred_event_notify = 1;
            }
            continue;
        }

        if (h.op == OP_XFER_COMPLETE) {
            pthread_mutex_lock(&ctx->mu);
            pending_xfer_t **pp = &ctx->inflight;
            pending_xfer_t *found = NULL;
            while (*pp) {
                if ((*pp)->req_id == h.req_id) {
                    found = *pp;
                    *pp = found->next;
                    break;
                }
                pp = &(*pp)->next;
            }
            pthread_mutex_unlock(&ctx->mu);

            if (!found) {
                if (h.payload_len > 0) rbuf_discard(&rb, h.payload_len);
                continue;
            }

            if (found->is_sync) {
                int slot_to_free = -1;
                if (found->shm_slot >= 0 && ctx->shm_base) {
                    if (found->is_in && found->sync_buf && h.arg > 0) {
                        uint32_t to_copy = h.arg;
                        if (to_copy > (uint32_t)found->sync_buf_len) to_copy = (uint32_t)found->sync_buf_len;
                        if (to_copy > USB_BRIDGE_SHM_SLOT_SIZE) to_copy = USB_BRIDGE_SHM_SLOT_SIZE;
                        memcpy(found->sync_buf, ctx->shm_base + (size_t)found->shm_slot * USB_BRIDGE_SHM_SLOT_SIZE, to_copy);
                    }
                    slot_to_free = found->shm_slot;
                    if (h.payload_len > 0) rbuf_discard(&rb, h.payload_len);
                } else {
                    uint32_t to_copy = h.payload_len;
                    if (to_copy > (uint32_t)found->sync_buf_len) to_copy = (uint32_t)found->sync_buf_len;
                    if (to_copy > 0 && found->sync_buf) {
                        if (rbuf_read(&rb, found->sync_buf, to_copy) < 0) break;
                    }
                    if (h.payload_len > to_copy) rbuf_discard(&rb, h.payload_len - to_copy);
                }

                pthread_mutex_lock(&ctx->mu);
                if (slot_to_free >= 0) free_shm_slot_locked(ctx, slot_to_free);
                found->sync_status = h.status;
                found->sync_actual = (int)h.arg;
                found->sync_done = 1;
                pthread_cond_signal(&found->sync_cv);
                pthread_mutex_unlock(&ctx->mu);
            } else {
                struct libusb_transfer *t = found->xfer;
                int slot_to_free = -1;
                if (found->shm_slot >= 0 && ctx->shm_base) {
                    if (found->is_in && t && t->buffer && t->length > 0 && h.arg > 0) {
                        uint32_t to_copy = h.arg;
                        if (to_copy > (uint32_t)t->length) to_copy = (uint32_t)t->length;
                        if (to_copy > USB_BRIDGE_SHM_SLOT_SIZE) to_copy = USB_BRIDGE_SHM_SLOT_SIZE;
                        memcpy(t->buffer, ctx->shm_base + (size_t)found->shm_slot * USB_BRIDGE_SHM_SLOT_SIZE, to_copy);
                    }
                    slot_to_free = found->shm_slot;
                    if (h.payload_len > 0) rbuf_discard(&rb, h.payload_len);
                } else {
                    uint32_t to_copy = h.payload_len;
                    if (t && t->buffer && t->length > 0) {
                        if (to_copy > (uint32_t)t->length) to_copy = (uint32_t)t->length;
                        if (to_copy > 0) {
                            if (rbuf_read(&rb, t->buffer, to_copy) < 0) {
                                free(found);
                                break;
                            }
                        }
                    } else {
                        to_copy = 0;
                    }
                    if (h.payload_len > to_copy) rbuf_discard(&rb, h.payload_len - to_copy);
                }

                int more_buffered = (rb.end - rb.pos) >= sizeof(usb_bridge_hdr_t);
                pthread_mutex_lock(&ctx->mu);
                if (slot_to_free >= 0) free_shm_slot_locked(ctx, slot_to_free);
                if (t) {
                    t->status = (enum libusb_transfer_status)h.status;
                    t->actual_length = (int)h.arg;
                    push_completed_locked(ctx, t, !more_buffered);
                    if (more_buffered) deferred_event_notify = 1;
                    else deferred_event_notify = 0;
                }
                pthread_mutex_unlock(&ctx->mu);
                free(found);
            }
            continue;
        }

        if (deferred_event_notify) {
            pthread_mutex_lock(&ctx->mu);
            if (ctx->event_waiters > 0) {
                pthread_cond_broadcast(&ctx->events_cv);
            }
            pthread_mutex_unlock(&ctx->mu);
            deferred_event_notify = 0;
        }

        /* Sync RPC reply */
        uint8_t *pl = NULL;
        if (h.payload_len > 0) {
            pl = malloc(h.payload_len);
            if (!pl || rbuf_read(&rb, pl, h.payload_len) < 0) {
                free(pl);
                break;
            }
        }
        pthread_mutex_lock(&ctx->mu);
        sync_waiter_t **pp = &ctx->waiters;
        sync_waiter_t *found = NULL;
        while (*pp) {
            if ((*pp)->req_id == h.req_id) {
                found = *pp;
                *pp = found->next;
                break;
            }
            pp = &(*pp)->next;
        }
        if (found) {
            found->reply_hdr = h;
            found->reply_payload = pl;
            found->done = 1;
            pthread_cond_signal(&found->cv);
        } else {
            free(pl);
        }
        pthread_mutex_unlock(&ctx->mu);
    }
    free(rb.buf);

    /* Connection lost: fail all pending waiters and transfers */
    pthread_mutex_lock(&ctx->mu);
    ctx->dead = 1;
    pthread_cond_broadcast(&ctx->shm_slot_cv);
    for (sync_waiter_t *w = ctx->waiters; w; w = w->next) {
        pthread_cond_signal(&w->cv);
    }
    while (ctx->inflight) {
        pending_xfer_t *p = ctx->inflight;
        ctx->inflight = p->next;
        if (p->shm_slot >= 0 && p->shm_slot < 64) {
            ctx->shm_used_mask &= ~(1ULL << p->shm_slot);
        }
        if (p->is_sync) {
            p->sync_status = LIBUSB_TRANSFER_NO_DEVICE;
            p->sync_actual = 0;
            p->sync_done = 1;
            pthread_cond_signal(&p->sync_cv);
        } else {
            if (p->xfer) {
                p->xfer->status = LIBUSB_TRANSFER_NO_DEVICE;
                p->xfer->actual_length = 0;
                push_completed_locked(ctx, p->xfer, 0);
            }
            free(p);
        }
    }
    for (uint32_t s = 1; s < USB_BRIDGE_SHM_MAX_SLOTS; s++) {
        struct libusb_transfer *t = ctx->ring_xfers[s];
        if (t) {
            ctx->ring_xfers[s] = NULL;
            ctx->ring_req_ids[s] = 0;
            ctx->shm_used_mask &= ~(1ULL << s);
            t->status = LIBUSB_TRANSFER_NO_DEVICE;
            t->actual_length = 0;
            push_completed_locked(ctx, t, 0);
        }
    }
    pthread_cond_broadcast(&ctx->events_cv);
    pthread_mutex_unlock(&ctx->mu);
    return NULL;
}

static int connect_bridge(const char *uri, int *out_is_shm, int *out_busy) {
    *out_is_shm = 0;
    *out_busy = 0;
    if (strncmp(uri, "shm://", 6) == 0) {
        const char *path = uri + 6;
        for (int attempt = 0; attempt < 12; attempt++) {
            int fd = open(path, O_RDWR | O_CLOEXEC);
            if (fd >= 0) {
                *out_is_shm = 1;
                return fd;
            }
            if (errno == EBUSY) {
                usleep(25000);
                continue;
            }
            return -1;
        }
        *out_busy = 1;
        return -1;
    } else if (strncmp(uri, "unix://", 7) == 0) {
        const char *path = uri + 7;
        int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
        if (fd < 0) return -1;
        struct sockaddr_un un;
        memset(&un, 0, sizeof(un));
        un.sun_family = AF_UNIX;
        snprintf(un.sun_path, sizeof(un.sun_path), "%s", path);
        if (connect(fd, (struct sockaddr *)&un, sizeof(un)) < 0) {
            close(fd);
            return -1;
        }
        int buf_sz = 1024 * 1024;
        setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &buf_sz, sizeof(buf_sz));
        setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &buf_sz, sizeof(buf_sz));
        return fd;
    } else if (strncmp(uri, "tcp://", 6) == 0) {
        const char *hp = uri + 6;
        const char *colon = strrchr(hp, ':');
        if (!colon) return -1;
        char host[128];
        size_t hl = (size_t)(colon - hp);
        if (hl >= sizeof(host)) hl = sizeof(host) - 1;
        memcpy(host, hp, hl);
        host[hl] = '\0';
        int port = atoi(colon + 1);
        int fd = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
        if (fd < 0) return -1;
        int one = 1;
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
        struct sockaddr_in in;
        memset(&in, 0, sizeof(in));
        in.sin_family = AF_INET;
        in.sin_port = htons((uint16_t)port);
        if (inet_pton(AF_INET, host, &in.sin_addr) != 1) {
            close(fd);
            return -1;
        }
        if (connect(fd, (struct sockaddr *)&in, sizeof(in)) < 0) {
            close(fd);
            return -1;
        }
        return fd;
    }
    return -1;
}

/* ==================== Public libusb-1.0 API ==================== */

int LIBUSB_CALL libusb_init(libusb_context **context) {
    const char *uri = getenv("HAROGIC_USB_BRIDGE");
    if (!uri || !uri[0]) uri = "unix:///run/harogic-usb.sock";
    int is_shm = 0, was_busy = 0;
    int fd = connect_bridge(uri, &is_shm, &was_busy);
    if (fd < 0) {
        if (was_busy) {
            /* Another process (e.g. websad) already holds the exclusive SHM USB device.
             * Return an empty 0-device context so helper tools (onair-server/SoapySDR) stay happy. */
            libusb_context *empty = calloc(1, sizeof(*empty));
            if (!empty) return LIBUSB_ERROR_NO_MEM;
            empty->fd = -1;
            empty->empty_only = 1;
            pthread_mutex_init(&empty->write_mu, NULL);
            pthread_mutex_init(&empty->mu, NULL);
            pthread_cond_init(&empty->events_cv, NULL);
            pthread_cond_init(&empty->shm_slot_cv, NULL);
            if (context) {
                *context = empty;
            } else {
                pthread_mutex_lock(&g_default_mu);
                g_default_ctx = empty;
                pthread_mutex_unlock(&g_default_mu);
            }
            return 0;
        }
        return LIBUSB_ERROR_IO;
    }

    libusb_context *ctx = calloc(1, sizeof(*ctx));
    if (!ctx) { close(fd); return LIBUSB_ERROR_NO_MEM; }
    ctx->fd = fd;
    ctx->is_shm = is_shm;
    pthread_mutex_init(&ctx->write_mu, NULL);
    pthread_mutex_init(&ctx->mu, NULL);
    pthread_cond_init(&ctx->events_cv, NULL);
    pthread_cond_init(&ctx->shm_slot_cv, NULL);

    if (is_shm) {
        size_t sz = 32u * 1024u * 1024u;
        const char *sz_env = getenv("HAROGIC_USB_SHM_SIZE");
        if (sz_env && sz_env[0]) {
            unsigned long long v = strtoull(sz_env, NULL, 10);
            if (v >= USB_BRIDGE_SHM_SLOT_SIZE && v <= 256ULL * 1024ULL * 1024ULL) {
                sz = (size_t)v;
            }
        }
        void *mapped = mmap(NULL, sz, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
        if (mapped == MAP_FAILED) {
            close(fd);
            pthread_mutex_destroy(&ctx->write_mu);
            pthread_mutex_destroy(&ctx->mu);
            pthread_cond_destroy(&ctx->events_cv);
            pthread_cond_destroy(&ctx->shm_slot_cv);
            free(ctx);
            return LIBUSB_ERROR_IO;
        }
        ctx->shm_base = (uint8_t *)mapped;
        ctx->shm_size = sz;
        uint32_t slots = (uint32_t)(sz / USB_BRIDGE_SHM_SLOT_SIZE);
        if (slots > USB_BRIDGE_SHM_MAX_SLOTS) slots = USB_BRIDGE_SHM_MAX_SLOTS;
        ctx->shm_slots = slots;
    }

    if (pthread_create(&ctx->reader_tid, NULL, reader_thread, ctx) != 0) {
        if (ctx->shm_base) munmap(ctx->shm_base, ctx->shm_size);
        close(fd);
        free(ctx);
        return LIBUSB_ERROR_OTHER;
    }

    const char *tok = getenv("HAROGIC_USB_TOKEN");
    uint32_t tlen = tok ? (uint32_t)strlen(tok) : 0;
    uint16_t hello_flags = (ctx->is_shm && ctx->shm_slots >= 2) ? USB_BRIDGE_FLAG_SHM_RING : 0;
    usb_bridge_hdr_t rep;
    int rc = rpc_call_flags(ctx, OP_HELLO, hello_flags, 0, 0, tok, tlen, NULL, 0, &rep, NULL);
    if (rc != 0 || rep.status != 0) {
        libusb_exit(ctx);
        return rc != 0 ? rc : rep.status;
    }
    if (ctx->is_shm && (rep.flags & USB_BRIDGE_FLAG_SHM) && rep.arg > 0 && rep.arg < ctx->shm_slots) {
        ctx->shm_slots = rep.arg;
    }
    if (ctx->is_shm && (rep.flags & USB_BRIDGE_FLAG_SHM_RING) && ctx->shm_base && ctx->shm_slots >= 2) {
        usb_shm_ring_t *ring = (usb_shm_ring_t *)ctx->shm_base;
        if (__atomic_load_n(&ring->magic, __ATOMIC_ACQUIRE) == USB_BRIDGE_RING_MAGIC) {
            pthread_mutex_lock(&ctx->mu);
            ctx->shm_ring = ring;
            ctx->shm_used_mask |= 1ULL; /* Slot 0 permanently holds usb_shm_ring_t */
            pthread_mutex_unlock(&ctx->mu);
        }
    }

    if (context) {
        *context = ctx;
    } else {
        pthread_mutex_lock(&g_default_mu);
        g_default_ctx = ctx;
        pthread_mutex_unlock(&g_default_mu);
    }
    return 0;
}

void LIBUSB_CALL libusb_exit(libusb_context *ctx) {
    if (!ctx) {
        pthread_mutex_lock(&g_default_mu);
        ctx = g_default_ctx;
        g_default_ctx = NULL;
        pthread_mutex_unlock(&g_default_mu);
    }
    if (!ctx) return;
    pthread_mutex_lock(&g_default_mu);
    if (g_stream_ctx == ctx) g_stream_ctx = NULL;
    pthread_mutex_unlock(&g_default_mu);
    if (!ctx->empty_only) {
        ctx->closing = 1;
        if (ctx->is_shm) {
            /* Trigger immediate 32-byte OP_RESET_SESSION reply to wake reader_thread cleanly */
            send_frame(ctx, OP_RESET_SESSION, next_req(ctx), 0, 0, NULL, 0, NULL, 0);
        } else {
            shutdown(ctx->fd, SHUT_RDWR);
        }
        pthread_join(ctx->reader_tid, NULL);
        if (ctx->shm_base) {
            munmap(ctx->shm_base, ctx->shm_size);
            ctx->shm_base = NULL;
        }
        close(ctx->fd);
    }

    while (ctx->comp_head) {
        completed_node_t *n = ctx->comp_head;
        ctx->comp_head = n->next;
        free(n);
    }
    pthread_mutex_destroy(&ctx->write_mu);
    pthread_mutex_destroy(&ctx->mu);
    pthread_cond_destroy(&ctx->events_cv);
    pthread_cond_destroy(&ctx->shm_slot_cv);
    free(ctx);
}

libusb_device * LIBUSB_CALL libusb_ref_device(libusb_device *dev) {
    if (dev) __sync_add_and_fetch(&dev->refcnt, 1);
    return dev;
}

void LIBUSB_CALL libusb_unref_device(libusb_device *dev) {
    if (!dev) return;
    if (__sync_sub_and_fetch(&dev->refcnt, 1) == 0) {
        for (uint8_t i = 0; i < dev->num_configs; i++) free(dev->cfgs[i].bytes);
        free(dev->cfgs);
        free(dev);
    }
}

ssize_t LIBUSB_CALL libusb_get_device_list(libusb_context *ctx, libusb_device ***list) {
    ctx = resolve_ctx(ctx);
    if (!ctx || !list) return LIBUSB_ERROR_INVALID_PARAM;
    if (ctx->empty_only) {
        libusb_device **arr = calloc(1, sizeof(libusb_device *));
        if (!arr) return LIBUSB_ERROR_NO_MEM;
        *list = arr;
        return 0;
    }

    usb_bridge_hdr_t rep;
    uint8_t *pl = NULL;
    int rc = rpc_call(ctx, OP_LIST_DEVICES, 0, 0, NULL, 0, NULL, 0, &rep, &pl);
    if (rc != 0) return rc;
    if (rep.status < 0) { free(pl); return rep.status; }
    if (!pl || rep.payload_len < 4) {
        free(pl);
        libusb_device **arr = calloc(1, sizeof(libusb_device *));
        *list = arr;
        return 0;
    }

    uint32_t count = 0;
    memcpy(&count, pl, 4);
    size_t off = 4;
    libusb_device **arr = calloc((size_t)count + 1, sizeof(libusb_device *));
    if (!arr) { free(pl); return LIBUSB_ERROR_NO_MEM; }

    uint32_t parsed = 0;
    for (uint32_t i = 0; i < count; i++) {
        if (off + sizeof(usb_bridge_dev_entry_t) > rep.payload_len) break;
        usb_bridge_dev_entry_t ent;
        memcpy(&ent, pl + off, sizeof(ent));
        off += sizeof(ent);

        libusb_device *d = calloc(1, sizeof(*d));
        if (!d) break;
        d->refcnt = 1;
        d->ctx = ctx;
        d->dev_id = ent.dev_id;
        d->bus_number = ent.bus_number;
        d->device_address = ent.device_address;
        d->speed = ent.speed;
        d->desc.bLength            = ent.dev_desc[0];
        d->desc.bDescriptorType    = ent.dev_desc[1];
        d->desc.bcdUSB             = (uint16_t)(ent.dev_desc[2] | (ent.dev_desc[3] << 8));
        d->desc.bDeviceClass       = ent.dev_desc[4];
        d->desc.bDeviceSubClass    = ent.dev_desc[5];
        d->desc.bDeviceProtocol    = ent.dev_desc[6];
        d->desc.bMaxPacketSize0    = ent.dev_desc[7];
        d->desc.idVendor           = (uint16_t)(ent.dev_desc[8] | (ent.dev_desc[9] << 8));
        d->desc.idProduct          = (uint16_t)(ent.dev_desc[10] | (ent.dev_desc[11] << 8));
        d->desc.bcdDevice          = (uint16_t)(ent.dev_desc[12] | (ent.dev_desc[13] << 8));
        d->desc.iManufacturer      = ent.dev_desc[14];
        d->desc.iProduct           = ent.dev_desc[15];
        d->desc.iSerialNumber      = ent.dev_desc[16];
        d->desc.bNumConfigurations = ent.dev_desc[17];

        d->num_configs = ent.num_configs;
        if (d->num_configs > 0) {
            d->cfgs = calloc(d->num_configs, sizeof(raw_cfg_t));
            for (uint8_t ci = 0; ci < d->num_configs; ci++) {
                if (off + 4 > rep.payload_len) break;
                uint32_t clen = 0;
                memcpy(&clen, pl + off, 4);
                off += 4;
                if (off + clen > rep.payload_len) break;
                d->cfgs[ci].bytes = malloc(clen);
                if (d->cfgs[ci].bytes) {
                    memcpy(d->cfgs[ci].bytes, pl + off, clen);
                    d->cfgs[ci].len = clen;
                }
                off += clen;
            }
        }
        arr[parsed++] = d;
    }
    free(pl);
    arr[parsed] = NULL;
    *list = arr;
    return (ssize_t)parsed;
}

void LIBUSB_CALL libusb_free_device_list(libusb_device **list, int unref_devices) {
    if (!list) return;
    if (unref_devices) {
        for (size_t i = 0; list[i]; i++) libusb_unref_device(list[i]);
    }
    free(list);
}

uint8_t LIBUSB_CALL libusb_get_bus_number(libusb_device *dev) { return dev ? dev->bus_number : 0; }
uint8_t LIBUSB_CALL libusb_get_device_address(libusb_device *dev) { return dev ? dev->device_address : 0; }
int LIBUSB_CALL libusb_get_device_speed(libusb_device *dev) { return dev ? dev->speed : LIBUSB_SPEED_UNKNOWN; }

int LIBUSB_CALL libusb_get_device_descriptor(libusb_device *dev, struct libusb_device_descriptor *desc) {
    if (!dev || !desc) return LIBUSB_ERROR_INVALID_PARAM;
    *desc = dev->desc;
    return 0;
}

static int parse_raw_config(const uint8_t *raw, uint32_t len, struct libusb_config_descriptor **out) {
    if (!raw || len < 9 || raw[1] != LIBUSB_DT_CONFIG) return LIBUSB_ERROR_IO;
    struct libusb_config_descriptor *cfg = calloc(1, sizeof(*cfg));
    if (!cfg) return LIBUSB_ERROR_NO_MEM;

    /* Copy raw buffer so all extra pointers point cleanly inside it; free via hidden pointer or copy per field */
    cfg->bLength = raw[0];
    cfg->bDescriptorType = raw[1];
    cfg->wTotalLength = (uint16_t)(raw[2] | (raw[3] << 8));
    cfg->bNumInterfaces = raw[4];
    cfg->bConfigurationValue = raw[5];
    cfg->iConfiguration = raw[6];
    cfg->bmAttributes = raw[7];
    cfg->MaxPower = raw[8];

    uint8_t max_ifaces = cfg->bNumInterfaces ? cfg->bNumInterfaces : 1;
    struct libusb_interface *ifaces = calloc(max_ifaces, sizeof(struct libusb_interface));
    int iface_nums[64];
    int n_ifaces = 0;

    size_t pos = raw[0];
    /* Config-level extra descriptors before first DT_INTERFACE */
    size_t cfg_extra_start = pos;
    while (pos + 2 <= len && raw[pos] >= 2 && pos + raw[pos] <= len && raw[pos + 1] != LIBUSB_DT_INTERFACE) {
        pos += raw[pos];
    }
    if (pos > cfg_extra_start) {
        size_t el = pos - cfg_extra_start;
        unsigned char *ex = malloc(el);
        memcpy(ex, raw + cfg_extra_start, el);
        cfg->extra = ex;
        cfg->extra_length = (int)el;
    }

    struct libusb_interface_descriptor *cur_alt = NULL;
    struct libusb_endpoint_descriptor *cur_ep = NULL;

    while (pos + 2 <= len) {
        uint8_t dlen = raw[pos];
        uint8_t dtype = raw[pos + 1];
        if (dlen < 2 || pos + dlen > len) break;

        if (dtype == LIBUSB_DT_INTERFACE && dlen >= 9) {
            uint8_t inum = raw[pos + 2];
            int idx = -1;
            for (int k = 0; k < n_ifaces; k++) {
                if (iface_nums[k] == inum) { idx = k; break; }
            }
            if (idx < 0) {
                if (n_ifaces >= max_ifaces) {
                    max_ifaces = (uint8_t)(n_ifaces + 1);
                    ifaces = realloc(ifaces, max_ifaces * sizeof(struct libusb_interface));
                    memset(&ifaces[n_ifaces], 0, sizeof(struct libusb_interface));
                }
                idx = n_ifaces++;
                iface_nums[idx] = inum;
            }
            struct libusb_interface *ifc = &ifaces[idx];
            struct libusb_interface_descriptor *alts = realloc(
                (void *)ifc->altsetting, (size_t)(ifc->num_altsetting + 1) * sizeof(*alts));
            cur_alt = &alts[ifc->num_altsetting];
            memset(cur_alt, 0, sizeof(*cur_alt));
            ifc->altsetting = alts;
            ifc->num_altsetting++;

            cur_alt->bLength = raw[pos];
            cur_alt->bDescriptorType = raw[pos + 1];
            cur_alt->bInterfaceNumber = raw[pos + 2];
            cur_alt->bAlternateSetting = raw[pos + 3];
            cur_alt->bNumEndpoints = raw[pos + 4];
            cur_alt->bInterfaceClass = raw[pos + 5];
            cur_alt->bInterfaceSubClass = raw[pos + 6];
            cur_alt->bInterfaceProtocol = raw[pos + 7];
            cur_alt->iInterface = raw[pos + 8];
            if (cur_alt->bNumEndpoints > 0) {
                cur_alt->endpoint = calloc(cur_alt->bNumEndpoints, sizeof(struct libusb_endpoint_descriptor));
            }
            cur_alt->bNumEndpoints = 0; /* count actual endpoints parsed */
            cur_ep = NULL;
        } else if (dtype == LIBUSB_DT_ENDPOINT && dlen >= 7 && cur_alt) {
            struct libusb_endpoint_descriptor *eps = realloc(
                (void *)cur_alt->endpoint, (size_t)(cur_alt->bNumEndpoints + 1) * sizeof(*eps));
            cur_ep = &eps[cur_alt->bNumEndpoints];
            memset(cur_ep, 0, sizeof(*cur_ep));
            cur_alt->endpoint = eps;
            cur_alt->bNumEndpoints++;

            cur_ep->bLength = raw[pos];
            cur_ep->bDescriptorType = raw[pos + 1];
            cur_ep->bEndpointAddress = raw[pos + 2];
            cur_ep->bmAttributes = raw[pos + 3];
            cur_ep->wMaxPacketSize = (uint16_t)(raw[pos + 4] | (raw[pos + 5] << 8));
            cur_ep->bInterval = raw[pos + 6];
            if (dlen >= 9) {
                cur_ep->bRefresh = raw[pos + 7];
                cur_ep->bSynchAddress = raw[pos + 8];
            }
        } else {
            /* Append extra descriptor to current endpoint or interface */
            if (cur_ep) {
                size_t nl = (size_t)cur_ep->extra_length + dlen;
                unsigned char *ex = realloc((void *)cur_ep->extra, nl);
                memcpy(ex + cur_ep->extra_length, raw + pos, dlen);
                cur_ep->extra = ex;
                cur_ep->extra_length = (int)nl;
            } else if (cur_alt) {
                size_t nl = (size_t)cur_alt->extra_length + dlen;
                unsigned char *ex = realloc((void *)cur_alt->extra, nl);
                memcpy(ex + cur_alt->extra_length, raw + pos, dlen);
                cur_alt->extra = ex;
                cur_alt->extra_length = (int)nl;
            }
        }
        pos += dlen;
    }

    cfg->bNumInterfaces = (uint8_t)n_ifaces;
    cfg->interface = ifaces;
    *out = cfg;
    return 0;
}

int LIBUSB_CALL libusb_get_config_descriptor(libusb_device *dev, uint8_t config_index,
                                             struct libusb_config_descriptor **config) {
    if (!dev || !config) return LIBUSB_ERROR_INVALID_PARAM;
    if (config_index >= dev->num_configs) return LIBUSB_ERROR_NOT_FOUND;
    return parse_raw_config(dev->cfgs[config_index].bytes, dev->cfgs[config_index].len, config);
}

int LIBUSB_CALL libusb_get_active_config_descriptor(libusb_device *dev,
                                                    struct libusb_config_descriptor **config) {
    return libusb_get_config_descriptor(dev, 0, config);
}

int LIBUSB_CALL libusb_get_config_descriptor_by_value(libusb_device *dev, uint8_t bConfigurationValue,
                                                      struct libusb_config_descriptor **config) {
    if (!dev || !config) return LIBUSB_ERROR_INVALID_PARAM;
    for (uint8_t i = 0; i < dev->num_configs; i++) {
        if (dev->cfgs[i].len >= 6 && dev->cfgs[i].bytes[5] == bConfigurationValue) {
            return parse_raw_config(dev->cfgs[i].bytes, dev->cfgs[i].len, config);
        }
    }
    return LIBUSB_ERROR_NOT_FOUND;
}

void LIBUSB_CALL libusb_free_config_descriptor(struct libusb_config_descriptor *config) {
    if (!config) return;
    for (int i = 0; i < config->bNumInterfaces; i++) {
        const struct libusb_interface *ifc = &config->interface[i];
        for (int a = 0; a < ifc->num_altsetting; a++) {
            const struct libusb_interface_descriptor *alt = &ifc->altsetting[a];
            for (int e = 0; e < alt->bNumEndpoints; e++) {
                free((void *)alt->endpoint[e].extra);
            }
            free((void *)alt->endpoint);
            free((void *)alt->extra);
        }
        free((void *)ifc->altsetting);
    }
    free((void *)config->interface);
    free((void *)config->extra);
    free(config);
}

int LIBUSB_CALL libusb_get_max_packet_size(libusb_device *dev, unsigned char endpoint) {
    struct libusb_config_descriptor *cfg = NULL;
    if (libusb_get_active_config_descriptor(dev, &cfg) != 0) return LIBUSB_ERROR_NOT_FOUND;
    int ret = LIBUSB_ERROR_NOT_FOUND;
    for (int i = 0; i < cfg->bNumInterfaces && ret < 0; i++) {
        for (int a = 0; a < cfg->interface[i].num_altsetting && ret < 0; a++) {
            const struct libusb_interface_descriptor *alt = &cfg->interface[i].altsetting[a];
            for (int e = 0; e < alt->bNumEndpoints; e++) {
                if (alt->endpoint[e].bEndpointAddress == endpoint) {
                    ret = alt->endpoint[e].wMaxPacketSize;
                    break;
                }
            }
        }
    }
    libusb_free_config_descriptor(cfg);
    return ret;
}

int LIBUSB_CALL libusb_get_max_iso_packet_size(libusb_device *dev, unsigned char endpoint) {
    int mp = libusb_get_max_packet_size(dev, endpoint);
    if (mp < 0) return mp;
    return (mp & 0x07ff) * (((mp >> 11) & 3) + 1);
}

int LIBUSB_CALL libusb_open(libusb_device *dev, libusb_device_handle **dev_handle) {
    if (!dev || !dev_handle) return LIBUSB_ERROR_INVALID_PARAM;
    usb_bridge_hdr_t rep;
    int rc = rpc_call(dev->ctx, OP_OPEN, 0, dev->dev_id, NULL, 0, NULL, 0, &rep, NULL);
    if (rc != 0) return rc;
    if (rep.status != 0) return rep.status;

    libusb_device_handle *h = calloc(1, sizeof(*h));
    if (!h) return LIBUSB_ERROR_NO_MEM;
    h->ctx = dev->ctx;
    h->dev = libusb_ref_device(dev);
    h->handle_id = rep.handle_id;
    *dev_handle = h;
    return 0;
}

void LIBUSB_CALL libusb_close(libusb_device_handle *dev_handle) {
    if (!dev_handle) return;
    if (dev_handle->ctx) {
        pthread_mutex_lock(&dev_handle->ctx->mu);
        if (dev_handle->ctx->stream_handle_id == dev_handle->handle_id) {
            dev_handle->ctx->stream_active = 0;
            dev_handle->ctx->stream_handle_id = 0;
        }
        pthread_mutex_unlock(&dev_handle->ctx->mu);
        pthread_mutex_lock(&g_default_mu);
        if (g_stream_ctx == dev_handle->ctx) g_stream_ctx = NULL;
        pthread_mutex_unlock(&g_default_mu);
    }
    usb_bridge_hdr_t rep;
    rpc_call(dev_handle->ctx, OP_CLOSE, dev_handle->handle_id, 0, NULL, 0, NULL, 0, &rep, NULL);
    libusb_unref_device(dev_handle->dev);
    free(dev_handle);
}

libusb_device * LIBUSB_CALL libusb_get_device(libusb_device_handle *dev_handle) {
    return dev_handle ? dev_handle->dev : NULL;
}

libusb_device_handle * LIBUSB_CALL libusb_open_device_with_vid_pid(libusb_context *ctx, uint16_t vid, uint16_t pid) {
    libusb_device **devs = NULL;
    ssize_t n = libusb_get_device_list(ctx, &devs);
    if (n < 0) return NULL;
    libusb_device_handle *h = NULL;
    for (ssize_t i = 0; i < n; i++) {
        if (devs[i]->desc.idVendor == vid && devs[i]->desc.idProduct == pid) {
            if (libusb_open(devs[i], &h) == 0) break;
        }
    }
    libusb_free_device_list(devs, 1);
    return h;
}

static int simple_handle_op(libusb_device_handle *h, uint16_t op, uint32_t arg, uint32_t *out_arg) {
    if (!h) return LIBUSB_ERROR_INVALID_PARAM;
    usb_bridge_hdr_t rep;
    int rc = rpc_call(h->ctx, op, h->handle_id, arg, NULL, 0, NULL, 0, &rep, NULL);
    if (rc != 0) return rc;
    if (out_arg) *out_arg = rep.arg;
    return rep.status;
}

int LIBUSB_CALL libusb_get_configuration(libusb_device_handle *h, int *config) {
    uint32_t v = 0;
    int rc = simple_handle_op(h, OP_GET_CONFIG, 0, &v);
    if (rc == 0 && config) *config = (int)v;
    return rc;
}
int LIBUSB_CALL libusb_set_configuration(libusb_device_handle *h, int configuration) {
    return simple_handle_op(h, OP_SET_CONFIG, (uint32_t)configuration, NULL);
}
int LIBUSB_CALL libusb_claim_interface(libusb_device_handle *h, int iface) {
    return simple_handle_op(h, OP_CLAIM_IFACE, (uint32_t)iface, NULL);
}
int LIBUSB_CALL libusb_release_interface(libusb_device_handle *h, int iface) {
    return simple_handle_op(h, OP_RELEASE_IFACE, (uint32_t)iface, NULL);
}
int LIBUSB_CALL libusb_set_interface_alt_setting(libusb_device_handle *h, int iface, int alt) {
    return simple_handle_op(h, OP_SET_ALT, ((uint32_t)iface << 16) | ((uint32_t)alt & 0xffff), NULL);
}
int LIBUSB_CALL libusb_clear_halt(libusb_device_handle *h, unsigned char endpoint) {
    return simple_handle_op(h, OP_CLEAR_HALT, endpoint, NULL);
}
int LIBUSB_CALL libusb_reset_device(libusb_device_handle *h) {
    return simple_handle_op(h, OP_RESET_DEV, 0, NULL);
}
int LIBUSB_CALL libusb_kernel_driver_active(libusb_device_handle *h, int iface) {
    return simple_handle_op(h, OP_KDRV_ACTIVE, (uint32_t)iface, NULL);
}
int LIBUSB_CALL libusb_detach_kernel_driver(libusb_device_handle *h, int iface) {
    return simple_handle_op(h, OP_KDRV_DETACH, (uint32_t)iface, NULL);
}
int LIBUSB_CALL libusb_attach_kernel_driver(libusb_device_handle *h, int iface) {
    return simple_handle_op(h, OP_KDRV_ATTACH, (uint32_t)iface, NULL);
}

int LIBUSB_CALL libusb_get_string_descriptor_ascii(libusb_device_handle *h, uint8_t desc_index,
                                                   unsigned char *data, int length) {
    if (!h || !data || length <= 0) return LIBUSB_ERROR_INVALID_PARAM;
    uint32_t arg = ((uint32_t)desc_index << 16) | ((uint32_t)length & 0xffff);
    usb_bridge_hdr_t rep;
    uint8_t *pl = NULL;
    int rc = rpc_call(h->ctx, OP_GET_STR_ASCII, h->handle_id, arg, NULL, 0, NULL, 0, &rep, &pl);
    if (rc != 0) return rc;
    if (rep.status > 0 && pl) {
        int cp = rep.status < length ? rep.status : length - 1;
        memcpy(data, pl, (size_t)cp);
        data[cp] = '\0';
        free(pl);
        return cp;
    }
    free(pl);
    return rep.status;
}

int LIBUSB_CALL libusb_control_transfer(libusb_device_handle *h, uint8_t bmRequestType, uint8_t bRequest,
                                        uint16_t wValue, uint16_t wIndex, unsigned char *data,
                                        uint16_t wLength, unsigned int timeout) {
    if (!h) return LIBUSB_ERROR_INVALID_PARAM;
    usb_bridge_ctrl_req_t cr;
    cr.bmRequestType = bmRequestType;
    cr.bRequest = bRequest;
    cr.wValue = wValue;
    cr.wIndex = wIndex;
    cr.wLength = wLength;
    cr.timeout_ms = timeout;

    int is_in = (bmRequestType & LIBUSB_ENDPOINT_IN) != 0;
    const void *out_p = (!is_in && wLength > 0) ? data : NULL;
    uint32_t out_l = (!is_in && wLength > 0) ? wLength : 0;

    usb_bridge_hdr_t rep;
    uint8_t *pl = NULL;
    int rc = rpc_call(h->ctx, OP_CONTROL_XFER, h->handle_id, 0, &cr, sizeof(cr), out_p, out_l, &rep, &pl);
    if (rc != 0) return rc;
    if (is_in && rep.status > 0 && pl && data) {
        uint32_t cp = rep.payload_len < wLength ? rep.payload_len : wLength;
        memcpy(data, pl, cp);
    }
    free(pl);
    return rep.status;
}

static int xfer_status_to_error(int st) {
    switch (st) {
    case LIBUSB_TRANSFER_COMPLETED: return 0;
    case LIBUSB_TRANSFER_TIMED_OUT: return LIBUSB_ERROR_TIMEOUT;
    case LIBUSB_TRANSFER_STALL:     return LIBUSB_ERROR_PIPE;
    case LIBUSB_TRANSFER_NO_DEVICE: return LIBUSB_ERROR_NO_DEVICE;
    case LIBUSB_TRANSFER_OVERFLOW:  return LIBUSB_ERROR_OVERFLOW;
    case LIBUSB_TRANSFER_CANCELLED: return LIBUSB_ERROR_INTERRUPTED;
    default:                        return LIBUSB_ERROR_IO;
    }
}

static int do_sync_xfer(libusb_device_handle *h, unsigned char endpoint, uint8_t xfer_type,
                        unsigned char *data, int length, int *actual_length, unsigned int timeout) {
    if (!h || length < 0) return LIBUSB_ERROR_INVALID_PARAM;
    libusb_context *ctx = h->ctx;
    if (ctx->dead) return LIBUSB_ERROR_NO_DEVICE;

    int is_in = (endpoint & 0x80) != 0;
    int shm_slot = -1;
    if (ctx->is_shm && ctx->shm_base && ctx->shm_slots > 0 && length <= (int)USB_BRIDGE_SHM_SLOT_SIZE) {
        shm_slot = alloc_shm_slot(ctx);
        if (shm_slot < 0) return LIBUSB_ERROR_NO_DEVICE;
        if (!is_in && length > 0 && data) {
            memcpy(ctx->shm_base + (size_t)shm_slot * USB_BRIDGE_SHM_SLOT_SIZE, data, (size_t)length);
        }
    }

    pending_xfer_t p;
    memset(&p, 0, sizeof(p));
    p.req_id = next_req(ctx);
    p.is_sync = 1;
    p.is_in = is_in;
    p.shm_slot = shm_slot;
    p.sync_buf = data;
    p.sync_buf_len = length;
    pthread_cond_init(&p.sync_cv, NULL);

    usb_bridge_xfer_req_t xr;
    memset(&xr, 0, sizeof(xr));
    xr.endpoint = endpoint;
    xr.xfer_type = xfer_type;
    xr.length = (uint32_t)length;
    xr.timeout_ms = timeout;

    uint16_t flags = (shm_slot >= 0) ? USB_BRIDGE_FLAG_SHM : 0;
    uint32_t arg = (shm_slot >= 0) ? (uint32_t)shm_slot : 0;
    const void *out_p = (shm_slot < 0 && !is_in && length > 0) ? data : NULL;
    uint32_t out_l = (shm_slot < 0 && !is_in && length > 0) ? (uint32_t)length : 0;

    pthread_mutex_lock(&ctx->mu);
    if (ctx->dead) {
        pthread_mutex_unlock(&ctx->mu);
        if (shm_slot >= 0) free_shm_slot(ctx, shm_slot);
        pthread_cond_destroy(&p.sync_cv);
        return LIBUSB_ERROR_NO_DEVICE;
    }
    p.next = ctx->inflight;
    ctx->inflight = &p;
    pthread_mutex_unlock(&ctx->mu);

    if (send_frame_flags(ctx, OP_SUBMIT_XFER, flags, p.req_id, h->handle_id, arg, &xr, sizeof(xr), out_p, out_l) < 0) {
        pthread_mutex_lock(&ctx->mu);
        pending_xfer_t **pp = &ctx->inflight;
        while (*pp) {
            if (*pp == &p) { *pp = p.next; break; }
            pp = &(*pp)->next;
        }
        pthread_mutex_unlock(&ctx->mu);
        if (shm_slot >= 0) free_shm_slot(ctx, shm_slot);
        pthread_cond_destroy(&p.sync_cv);
        return LIBUSB_ERROR_IO;
    }

    pthread_mutex_lock(&ctx->mu);
    while (!p.sync_done && !ctx->dead) {
        pthread_cond_wait(&p.sync_cv, &ctx->mu);
    }
    int done = p.sync_done;
    int st = p.sync_status;
    int act = p.sync_actual;
    pthread_mutex_unlock(&ctx->mu);
    pthread_cond_destroy(&p.sync_cv);

    if (actual_length) *actual_length = done ? act : 0;
    if (!done) return LIBUSB_ERROR_NO_DEVICE;
    return xfer_status_to_error(st);
}

int LIBUSB_CALL libusb_bulk_transfer(libusb_device_handle *h, unsigned char endpoint,
                                     unsigned char *data, int length, int *actual_length, unsigned int timeout) {
    return do_sync_xfer(h, endpoint, LIBUSB_TRANSFER_TYPE_BULK, data, length, actual_length, timeout);
}

int LIBUSB_CALL libusb_interrupt_transfer(libusb_device_handle *h, unsigned char endpoint,
                                          unsigned char *data, int length, int *actual_length, unsigned int timeout) {
    return do_sync_xfer(h, endpoint, LIBUSB_TRANSFER_TYPE_INTERRUPT, data, length, actual_length, timeout);
}

struct libusb_transfer * LIBUSB_CALL libusb_alloc_transfer(int iso_packets) {
    if (iso_packets < 0) return NULL;
    size_t sz = sizeof(struct libusb_transfer) + (size_t)iso_packets * sizeof(struct libusb_iso_packet_descriptor);
    struct libusb_transfer *t = calloc(1, sz);
    if (t) t->num_iso_packets = iso_packets;
    return t;
}

void LIBUSB_CALL libusb_free_transfer(struct libusb_transfer *transfer) {
    if (!transfer) return;
    if ((transfer->endpoint & 0x80) != 0 &&
        transfer->type == LIBUSB_TRANSFER_TYPE_BULK &&
        transfer->length >= 16384) {
        pthread_mutex_lock(&g_default_mu);
        libusb_context *ctx = g_stream_ctx;
        pthread_mutex_unlock(&g_default_mu);
        if (ctx && ctx->shm_ring) {
            int need_flush = 0;
            uint32_t hid = 0;
            pthread_mutex_lock(&ctx->mu);
            if (!ctx->dead && ctx->stream_active && ctx->stream_handle_id != 0) {
                int any_active = 0;
                for (uint32_t s = 1; s < USB_BRIDGE_SHM_MAX_SLOTS; s++) {
                    if (ctx->ring_xfers[s] != NULL) {
                        any_active = 1;
                        break;
                    }
                }
                if (!any_active) {
                    ctx->stream_active = 0;
                    hid = ctx->stream_handle_id;
                    ctx->stream_handle_id = 0;
                    need_flush = 1;
                }
            }
            pthread_mutex_unlock(&ctx->mu);
            if (need_flush) {
                pthread_mutex_lock(&g_default_mu);
                if (g_stream_ctx == ctx) g_stream_ctx = NULL;
                pthread_mutex_unlock(&g_default_mu);
                usb_bridge_hdr_t rep;
                (void)rpc_call(ctx, OP_CANCEL_XFER, hid, 0, NULL, 0, NULL, 0, &rep, NULL);
            }
        }
    }
    if (transfer->flags & LIBUSB_TRANSFER_FREE_BUFFER) {
        free(transfer->buffer);
    }
    free(transfer);
}

int LIBUSB_CALL libusb_submit_transfer(struct libusb_transfer *transfer) {
    if (!transfer || !transfer->dev_handle) return LIBUSB_ERROR_INVALID_PARAM;
    libusb_device_handle *h = transfer->dev_handle;
    libusb_context *ctx = h->ctx;
    if (ctx->dead) return LIBUSB_ERROR_NO_DEVICE;

    int is_in = (transfer->endpoint & 0x80) != 0;

    /* Fast path: lock-free SHM ring submission (zero write() syscall when host is awake!) */
    if (ctx->shm_ring && transfer->length >= 0 && transfer->length <= (int)USB_BRIDGE_SHM_SLOT_SIZE) {
        usb_shm_ring_t *ring = ctx->shm_ring;
        pthread_mutex_lock(&ctx->mu);
        if (ctx->dead) {
            pthread_mutex_unlock(&ctx->mu);
            return LIBUSB_ERROR_NO_DEVICE;
        }
        int shm_slot = alloc_shm_slot_locked(ctx);
        if (shm_slot <= 0 || shm_slot >= (int)USB_BRIDGE_SHM_MAX_SLOTS) {
            pthread_mutex_unlock(&ctx->mu);
            return LIBUSB_ERROR_NO_DEVICE;
        }
        uint32_t sq_tail = ring->sq_tail;
        uint32_t sq_head = __atomic_load_n(&ring->sq_head, __ATOMIC_ACQUIRE);
        if ((sq_tail - sq_head) >= USB_BRIDGE_RING_SIZE) {
            free_shm_slot_locked(ctx, shm_slot);
            pthread_mutex_unlock(&ctx->mu);
            return LIBUSB_ERROR_BUSY;
        }
        uint32_t req_id = ++ctx->next_req_id;
        if (req_id == 0) req_id = ++ctx->next_req_id;
        ctx->ring_xfers[shm_slot] = transfer;
        ctx->ring_req_ids[shm_slot] = req_id;
        ctx->ring_is_in[shm_slot] = (uint8_t)is_in;
        int mark_stream = 0;
        if (is_in && transfer->type == LIBUSB_TRANSFER_TYPE_BULK &&
            transfer->flags == 0 && transfer->length >= 16384) {
            if (!ctx->stream_active) mark_stream = 1;
            ctx->stream_active = 1;
            ctx->stream_handle_id = h->handle_id;
        }
        if (mark_stream) {
            pthread_mutex_lock(&g_default_mu);
            g_stream_ctx = ctx;
            pthread_mutex_unlock(&g_default_mu);
        }

        if (!is_in && transfer->length > 0 && transfer->buffer) {
            memcpy(ctx->shm_base + (size_t)shm_slot * USB_BRIDGE_SHM_SLOT_SIZE,
                   transfer->buffer, (size_t)transfer->length);
        }

        usb_shm_sqe_t *sqe = &ring->sq[sq_tail & USB_BRIDGE_RING_MASK];
        sqe->req_id = req_id;
        sqe->handle_id = h->handle_id;
        sqe->shm_slot = (uint32_t)shm_slot;
        sqe->length = (uint32_t)transfer->length;
        sqe->timeout_ms = transfer->timeout;
        sqe->endpoint = transfer->endpoint;
        sqe->xfer_type = transfer->type;
        sqe->xfer_flags = transfer->flags;
        sqe->pad0 = 0;
        sqe->pad1 = 0;
        sqe->pad2 = 0;

        __atomic_store_n(&ring->sq_tail, sq_tail + 1, __ATOMIC_RELEASE);
        pthread_mutex_unlock(&ctx->mu);

        /* Dekker store-load barrier: wake host ONLY if host parked on doorbell */
        __atomic_thread_fence(__ATOMIC_SEQ_CST);
        if (__atomic_load_n(&ring->host_asleep, __ATOMIC_ACQUIRE) != 0) {
            send_frame(ctx, OP_RING_DOORBELL, 0, 0, 0, NULL, 0, NULL, 0);
        }
        return 0;
    }

    int want_shm = ctx->is_shm && ctx->shm_base && ctx->shm_slots > 0 &&
                   transfer->length >= 0 && transfer->length <= (int)USB_BRIDGE_SHM_SLOT_SIZE;

    pending_xfer_t *p = calloc(1, sizeof(*p));
    if (!p) return LIBUSB_ERROR_NO_MEM;

    int shm_slot = -1;
    pthread_mutex_lock(&ctx->mu);
    if (ctx->dead) {
        pthread_mutex_unlock(&ctx->mu);
        free(p);
        return LIBUSB_ERROR_NO_DEVICE;
    }
    if (want_shm) {
        shm_slot = alloc_shm_slot_locked(ctx);
        if (shm_slot < 0) {
            pthread_mutex_unlock(&ctx->mu);
            free(p);
            return LIBUSB_ERROR_NO_DEVICE;
        }
    }
    uint32_t req_id = ++ctx->next_req_id;
    if (req_id == 0) req_id = ++ctx->next_req_id;
    p->req_id = req_id;
    p->is_sync = 0;
    p->is_in = is_in;
    p->shm_slot = shm_slot;
    p->xfer = transfer;
    p->next = ctx->inflight;
    ctx->inflight = p;
    pthread_mutex_unlock(&ctx->mu);

    if (shm_slot >= 0 && !is_in && transfer->length > 0 && transfer->buffer) {
        memcpy(ctx->shm_base + (size_t)shm_slot * USB_BRIDGE_SHM_SLOT_SIZE,
               transfer->buffer, (size_t)transfer->length);
    }

    usb_bridge_xfer_req_t xr;
    memset(&xr, 0, sizeof(xr));
    xr.endpoint = transfer->endpoint;
    xr.xfer_type = transfer->type;
    xr.xfer_flags = transfer->flags;
    xr.length = (transfer->length > 0) ? (uint32_t)transfer->length : 0;
    xr.timeout_ms = transfer->timeout;

    uint16_t flags = (shm_slot >= 0) ? USB_BRIDGE_FLAG_SHM : 0;
    uint32_t arg = (shm_slot >= 0) ? (uint32_t)shm_slot : 0;
    const void *out_p = (shm_slot < 0 && !is_in && transfer->length > 0) ? transfer->buffer : NULL;
    uint32_t out_l = (shm_slot < 0 && !is_in && transfer->length > 0) ? (uint32_t)transfer->length : 0;

    if (send_frame_flags(ctx, OP_SUBMIT_XFER, flags, p->req_id, h->handle_id, arg, &xr, sizeof(xr), out_p, out_l) < 0) {
        pthread_mutex_lock(&ctx->mu);
        pending_xfer_t **pp = &ctx->inflight;
        while (*pp) {
            if (*pp == p) { *pp = p->next; break; }
            pp = &(*pp)->next;
        }
        if (shm_slot >= 0) free_shm_slot_locked(ctx, shm_slot);
        pthread_mutex_unlock(&ctx->mu);
        free(p);
        return LIBUSB_ERROR_IO;
    }
    return 0;
}

int LIBUSB_CALL libusb_cancel_transfer(struct libusb_transfer *transfer) {
    if (!transfer || !transfer->dev_handle) return LIBUSB_ERROR_INVALID_PARAM;
    libusb_device_handle *h = transfer->dev_handle;
    libusb_context *ctx = h->ctx;

    uint32_t orig_req_id = 0;
    pthread_mutex_lock(&ctx->mu);
    if (ctx->shm_ring) {
        for (uint32_t s = 1; s < USB_BRIDGE_SHM_MAX_SLOTS; s++) {
            if (ctx->ring_xfers[s] == transfer) {
                orig_req_id = ctx->ring_req_ids[s];
                break;
            }
        }
    }
    if (orig_req_id == 0) {
        for (pending_xfer_t *p = ctx->inflight; p; p = p->next) {
            if (!p->is_sync && p->xfer == transfer) {
                orig_req_id = p->req_id;
                break;
            }
        }
    }
    pthread_mutex_unlock(&ctx->mu);

    if (orig_req_id == 0) return LIBUSB_ERROR_NOT_FOUND;
    usb_bridge_hdr_t rep;
    int rc = rpc_call(ctx, OP_CANCEL_XFER, h->handle_id, orig_req_id, NULL, 0, NULL, 0, &rep, NULL);
    return rc != 0 ? rc : rep.status;
}

typedef struct {
    struct libusb_transfer *xfer;
    uint32_t shm_slot;
    uint32_t actual;
    int32_t  status;
    uint8_t  is_in;
} ring_done_item_t;

static int drain_shm_ring_cq_locked(libusb_context *ctx, ring_done_item_t *items, int max_items) {
    usb_shm_ring_t *ring = ctx->shm_ring;
    if (!ring) return 0;
    uint32_t cq_head = ring->cq_head;
    uint32_t cq_tail = __atomic_load_n(&ring->cq_tail, __ATOMIC_ACQUIRE);
    int n = 0;
    while (cq_head != cq_tail && n < max_items) {
        usb_shm_cqe_t cqe = ring->cq[cq_head & USB_BRIDGE_RING_MASK];
        cq_head++;
        uint32_t slot = cqe.shm_slot;
        if (slot > 0 && slot < USB_BRIDGE_SHM_MAX_SLOTS) {
            struct libusb_transfer *t = ctx->ring_xfers[slot];
            if (t && ctx->ring_req_ids[slot] == cqe.req_id) {
                ctx->ring_xfers[slot] = NULL;
                ctx->ring_req_ids[slot] = 0;
                items[n].xfer = t;
                items[n].shm_slot = slot;
                items[n].actual = cqe.actual_length;
                items[n].status = cqe.status;
                items[n].is_in = ctx->ring_is_in[slot];
                n++;
            } else {
                free_shm_slot_locked(ctx, (int)slot);
            }
        }
    }
    if (cq_head != ring->cq_head) {
        __atomic_store_n(&ring->cq_head, cq_head, __ATOMIC_RELEASE);
    }
    return n;
}

int LIBUSB_CALL libusb_handle_events_timeout_completed(libusb_context *ctx, struct timeval *tv, int *completed) {
    ctx = resolve_ctx(ctx);
    if (!ctx) return LIBUSB_ERROR_INVALID_PARAM;

    struct timespec abs_ts;
    int has_timeout = (tv != NULL);
    int ts_init = 0;
    ring_done_item_t ring_items[64];
    int ring_count = 0;

    pthread_mutex_lock(&ctx->mu);
    for (;;) {
        ring_count = drain_shm_ring_cq_locked(ctx, ring_items, 64);
        if (ring_count > 0 || ctx->comp_head || ctx->dead || (completed && *completed)) {
            break;
        }
        if (has_timeout && tv->tv_sec == 0 && tv->tv_usec == 0) {
            break;
        }
        if (ctx->shm_ring) {
            /* Dekker barrier: publish guest_asleep=1, then re-check cq_tail before sleeping */
            __atomic_exchange_n(&ctx->shm_ring->guest_asleep, 1, __ATOMIC_SEQ_CST);
            ring_count = drain_shm_ring_cq_locked(ctx, ring_items, 64);
            if (ring_count > 0) {
                __atomic_store_n(&ctx->shm_ring->guest_asleep, 0, __ATOMIC_RELEASE);
                break;
            }
        }
        if (has_timeout) {
            if (!ts_init) {
                clock_gettime(CLOCK_REALTIME, &abs_ts);
                abs_ts.tv_sec += tv->tv_sec;
                abs_ts.tv_nsec += (long)tv->tv_usec * 1000L;
                if (abs_ts.tv_nsec >= 1000000000L) {
                    abs_ts.tv_sec += abs_ts.tv_nsec / 1000000000L;
                    abs_ts.tv_nsec %= 1000000000L;
                }
                ts_init = 1;
            }
            ctx->event_waiters++;
            int wrc = pthread_cond_timedwait(&ctx->events_cv, &ctx->mu, &abs_ts);
            ctx->event_waiters--;
            if (ctx->shm_ring) {
                __atomic_store_n(&ctx->shm_ring->guest_asleep, 0, __ATOMIC_RELEASE);
            }
            if (wrc == ETIMEDOUT) {
                ring_count = drain_shm_ring_cq_locked(ctx, ring_items, 64);
                break;
            }
        } else {
            ctx->event_waiters++;
            pthread_cond_wait(&ctx->events_cv, &ctx->mu);
            ctx->event_waiters--;
            if (ctx->shm_ring) {
                __atomic_store_n(&ctx->shm_ring->guest_asleep, 0, __ATOMIC_RELEASE);
            }
        }
    }
    /* Pop any legacy/fallback queued completions */
    completed_node_t *batch = ctx->comp_head;
    ctx->comp_head = NULL;
    ctx->comp_tail = NULL;
    pthread_mutex_unlock(&ctx->mu);

    if (ring_count > 0) {
        uint64_t freed_mask = 0;
        for (int i = 0; i < ring_count; i++) {
            struct libusb_transfer *t = ring_items[i].xfer;
            uint32_t slot = ring_items[i].shm_slot;
            if (ring_items[i].is_in && t && t->buffer && t->length > 0 && ring_items[i].actual > 0) {
                uint32_t to_copy = ring_items[i].actual;
                if (to_copy > (uint32_t)t->length) to_copy = (uint32_t)t->length;
                if (to_copy > USB_BRIDGE_SHM_SLOT_SIZE) to_copy = USB_BRIDGE_SHM_SLOT_SIZE;
                memcpy(t->buffer, ctx->shm_base + (size_t)slot * USB_BRIDGE_SHM_SLOT_SIZE, to_copy);
            }
            freed_mask |= (1ULL << slot);
        }
        pthread_mutex_lock(&ctx->mu);
        ctx->shm_used_mask &= ~freed_mask;
        if (ctx->shm_waiters > 0) {
            pthread_cond_broadcast(&ctx->shm_slot_cv);
        }
        pthread_mutex_unlock(&ctx->mu);

        for (int i = 0; i < ring_count; i++) {
            struct libusb_transfer *t = ring_items[i].xfer;
            if (t) {
                t->status = (enum libusb_transfer_status)ring_items[i].status;
                t->actual_length = (int)ring_items[i].actual;
                if (t->callback) {
                    int auto_free = (t->flags & LIBUSB_TRANSFER_FREE_TRANSFER) != 0;
                    t->callback(t);
                    if (auto_free) libusb_free_transfer(t);
                }
            }
        }
    }

    while (batch) {
        completed_node_t *next = batch->next;
        struct libusb_transfer *t = batch->xfer;
        free(batch);
        if (t && t->callback) {
            int auto_free = (t->flags & LIBUSB_TRANSFER_FREE_TRANSFER) != 0;
            t->callback(t);
            if (auto_free) libusb_free_transfer(t);
        }
        batch = next;
    }
    return 0;
}

int LIBUSB_CALL libusb_handle_events_completed(libusb_context *ctx, int *completed) {
    struct timeval tv = { 60, 0 };
    return libusb_handle_events_timeout_completed(ctx, &tv, completed);
}

int LIBUSB_CALL libusb_handle_events_timeout(libusb_context *ctx, struct timeval *tv) {
    return libusb_handle_events_timeout_completed(ctx, tv, NULL);
}

int LIBUSB_CALL libusb_handle_events(libusb_context *ctx) {
    struct timeval tv = { 60, 0 };
    return libusb_handle_events_timeout_completed(ctx, &tv, NULL);
}

/* Helpers occasionally queried by callers or debug paths */
const char * LIBUSB_CALL libusb_error_name(int errcode) {
    switch (errcode) {
    case 0: return "LIBUSB_SUCCESS";
    case LIBUSB_ERROR_IO: return "LIBUSB_ERROR_IO";
    case LIBUSB_ERROR_INVALID_PARAM: return "LIBUSB_ERROR_INVALID_PARAM";
    case LIBUSB_ERROR_ACCESS: return "LIBUSB_ERROR_ACCESS";
    case LIBUSB_ERROR_NO_DEVICE: return "LIBUSB_ERROR_NO_DEVICE";
    case LIBUSB_ERROR_NOT_FOUND: return "LIBUSB_ERROR_NOT_FOUND";
    case LIBUSB_ERROR_BUSY: return "LIBUSB_ERROR_BUSY";
    case LIBUSB_ERROR_TIMEOUT: return "LIBUSB_ERROR_TIMEOUT";
    case LIBUSB_ERROR_OVERFLOW: return "LIBUSB_ERROR_OVERFLOW";
    case LIBUSB_ERROR_PIPE: return "LIBUSB_ERROR_PIPE";
    case LIBUSB_ERROR_INTERRUPTED: return "LIBUSB_ERROR_INTERRUPTED";
    case LIBUSB_ERROR_NO_MEM: return "LIBUSB_ERROR_NO_MEM";
    case LIBUSB_ERROR_NOT_SUPPORTED: return "LIBUSB_ERROR_NOT_SUPPORTED";
    default: return "LIBUSB_ERROR_OTHER";
    }
}

const char * LIBUSB_CALL libusb_strerror(int errcode) { return libusb_error_name(errcode); }
void LIBUSB_CALL libusb_set_debug(libusb_context *ctx, int level) { (void)ctx; (void)level; }
int LIBUSB_CALL libusb_has_capability(uint32_t capability) {
    return capability == LIBUSB_CAP_HAS_CAPABILITY ? 1 : 0;
}
const struct libusb_version * LIBUSB_CALL libusb_get_version(void) {
    static const struct libusb_version v = { 1, 0, 27, 0, "-harogic-bridge", "harogic-websa-desktop" };
    return &v;
}

int LIBUSB_CALL libusb_get_port_numbers(libusb_device *dev, uint8_t *port_numbers, int port_numbers_len) {
    if (!dev || !port_numbers || port_numbers_len <= 0) return LIBUSB_ERROR_INVALID_PARAM;
    port_numbers[0] = dev->device_address ? dev->device_address : 1;
    return 1;
}

void LIBUSB_CALL libusb_interrupt_event_handler(libusb_context *ctx) {
    ctx = resolve_ctx(ctx);
    if (!ctx) return;
    pthread_mutex_lock(&ctx->mu);
    pthread_cond_broadcast(&ctx->events_cv);
    pthread_mutex_unlock(&ctx->mu);
}

int LIBUSB_CALL libusb_set_auto_detach_kernel_driver(libusb_device_handle *dev_handle, int enable) {
    (void)dev_handle;
    (void)enable;
    return 0;
}

int LIBUSB_CALL libusb_set_option(libusb_context *ctx, enum libusb_option option, ...) {
    (void)ctx;
    (void)option;
    return 0;
}

int LIBUSB_CALL libusb_wrap_sys_device(libusb_context *ctx, intptr_t sys_dev, libusb_device_handle **dev_handle) {
    (void)ctx;
    (void)sys_dev;
    (void)dev_handle;
    return LIBUSB_ERROR_NOT_SUPPORTED;
}

unsigned char * LIBUSB_CALL libusb_dev_mem_alloc(libusb_device_handle *dev_handle, size_t length) {
    (void)dev_handle;
    (void)length;
    return NULL;
}

int LIBUSB_CALL libusb_dev_mem_free(libusb_device_handle *dev_handle, unsigned char *buffer, size_t length) {
    (void)dev_handle;
    (void)buffer;
    (void)length;
    return LIBUSB_ERROR_NOT_SUPPORTED;
}
