/* Linux, one nonblocking poll owner, no threads and no process memory API. */
#define _GNU_SOURCE
#include "smartcar_linux.h"

#include <errno.h>
#include <stddef.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#define MAX_FIELDS 256U
#define MAX_TEXT 127U
#define TX_SIZE 8192U
#define CONTROL_RESERVE 1024U

static int listener = -1;
static int client = -1;
static struct sockaddr_un endpoint;
static struct stat bound_socket;
static const sc_field_t *registry;
static size_t registry_count, catalog_offset;
static uint8_t build[16];
static uint64_t boot;
static uint8_t tx[TX_SIZE];
static size_t used;
static bool broken;

static uint64_t now_us(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000U + (uint64_t)ts.tv_nsec / 1000U;
}

static const char *basename_only(const char *file)
{
    const char *last = strrchr(file, '/');
    return last ? last + 1 : file;
}

static bool valid_registry(const sc_field_t *fields, size_t count)
{
    static const uint8_t widths[] = {0, 1, 1, 2, 2, 4, 4, 4, 1};
    size_t i, j;
    if (count > MAX_FIELDS || (count && !fields)) return false;
    for (i = 0; i < count; ++i) {
        const sc_field_t *f = &fields[i];
        if (!f->id || (i && fields[i - 1].id >= f->id)
            || !f->type || f->type >= sizeof(widths) || f->width != widths[f->type]
            || !f->read_ptr || (f->writable && f->write_ptr != f->read_ptr)
            || (!f->writable && f->write_ptr)
            || !f->name || !*f->name || strlen(f->name) > MAX_TEXT
            || !f->file || !*basename_only(f->file) || strlen(basename_only(f->file)) > MAX_TEXT) {
            return false;
        }
        for (j = 0; j < i; ++j) {
            if (strcmp(fields[j].name, f->name) == 0 || fields[j].read_ptr == f->read_ptr) return false;
        }
    }
    return true;
}

static const sc_field_t *lookup(uint32_t address, uint8_t length)
{
    size_t lo = 0, hi = registry_count;
    uint32_t id = address / 4U;
    if ((address & 3U) || !id || id > UINT16_MAX) return NULL;
    while (lo < hi) {
        size_t mid = lo + (hi - lo) / 2;
        if (registry[mid].id < id) lo = mid + 1;
        else hi = mid;
    }
    if (lo == registry_count || registry[lo].id != id || registry[lo].width != length) return NULL;
    return &registry[lo];
}

bool Agent_PortMemoryAllowed(uint32_t address, uint8_t length, bool write)
{
    const sc_field_t *field = lookup(address, length);
    return field && (!write || field->writable);
}

void Agent_PortRead(uint32_t address, uint8_t *data, uint8_t length)
{
    const sc_field_t *f = lookup(address, length);
    if (f) memcpy(data, f->read_ptr, length);
}

void Agent_PortWrite(uint32_t address, const uint8_t *data, uint8_t length)
{
    const sc_field_t *f = lookup(address, length);
    if (!f || !f->writable) return;
    if (f->type == SC_BOOL) {
        const bool value = data[0] != 0;
        memcpy(f->write_ptr, &value, sizeof(value));
    } else {
        memcpy(f->write_ptr, data, length);
    }
}

void Agent_PortLock(void) {}
void Agent_PortUnlock(void) {}

void Agent_PortIdentity(uint8_t id[16], uint64_t *token, uint8_t *big_endian)
{
    const uint16_t one = 1;
    memcpy(id, build, 16);
    *token = boot;
    *big_endian = *(const uint8_t *)&one == 0;
}

int Agent_PortSubmit(agent_channel_t channel, const uint8_t *data, size_t length)
{
    size_t limit = channel == AGENT_CONTROL ? TX_SIZE : TX_SIZE - CONTROL_RESERVE;
    if (client < 0 || used > limit || length > limit - used) {
        if (channel == AGENT_CONTROL) broken = true;
        return -1;
    }
    memcpy(tx + used, data, length);
    used += length;
    return 0;
}

static void drop_peer(void)
{
    if (client >= 0) close(client);
    client = -1;
    used = catalog_offset = 0;
    broken = false;
    Agent_Init();
}

static void append_le(uint32_t value, unsigned bytes)
{
    while (bytes--) {
        tx[used++] = (uint8_t)value;
        value >>= 8;
    }
}

static void send_catalog(void)
{
    /* SCL1, u16 count, then <HBBBBI> and the two UTF-8 strings per field.
     * Fill incrementally, keeping both memory and per-poll work bounded. */
    while (catalog_offset < registry_count && TX_SIZE - used >= 10 + 2 * MAX_TEXT) {
        const sc_field_t *f = &registry[catalog_offset++];
        const char *source = basename_only(f->file);
        size_t n = strlen(f->name), s = strlen(source);
        append_le(f->id, 2);
        tx[used++] = f->type;
        tx[used++] = f->writable;
        tx[used++] = (uint8_t)n;
        tx[used++] = (uint8_t)s;
        append_le(f->line, 4);
        memcpy(tx + used, f->name, n);
        used += n;
        memcpy(tx + used, source, s);
        used += s;
    }
}

static void accept_peer(void)
{
    struct ucred peer;
    socklen_t length = sizeof(peer);
    int fd = accept4(listener, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
    if (fd < 0) return;
    if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &peer, &length) || peer.uid != geteuid()) {
        close(fd);
        return;
    }
    client = fd;
    memcpy(tx, "SCL1", 4);
    used = 4;
    append_le((uint32_t)registry_count, 2);
}

static void flush_tx(void)
{
    ssize_t sent;
    if (!used) return;
    sent = send(client, tx, used, MSG_NOSIGNAL);
    if (sent > 0) {
        used -= (size_t)sent;
        if (used) memmove(tx, tx + sent, used);
    } else if (sent == 0 || (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)) {
        broken = true;
    }
}

void SmartcarLinux_Poll(void)
{
    uint8_t input[1024];
    uint64_t us;
    ssize_t n;
    if (listener < 0) return;
    if (client < 0) accept_peer();
    if (client < 0) return;
    us = now_us();
    Agent_Process((uint32_t)(us / 1000U));
    if (catalog_offset < registry_count) send_catalog();
    if (used) flush_tx();
    /* A minimum-size HELLO can produce an ACK plus CAPS. Bound the input
     * batch and reserve enough space for every response, even on a slow
     * reader. While blocked, keep servicing the application and timeouts. */
    if (!broken && catalog_offset == registry_count && used <= CONTROL_RESERVE) {
        n = recv(client, input, sizeof(input), 0);
        if (n > 0) Agent_RxBytes(input, (size_t)n);
        else if (n == 0 || (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)) broken = true;
        if (!broken) Agent_SampleV2((uint32_t)(us / 1000U), us);
    }
    if (!broken) flush_tx();
    if (broken) drop_peer();
}

static int private_directory(const char *path)
{
    char directory[sizeof(endpoint.sun_path)];
    struct stat info;
    char *slash;
    strcpy(directory, path);
    slash = strrchr(directory, '/');
    if (slash == directory || !slash[1]) return -1;
    *slash = '\0';
    if (lstat(directory, &info) || !S_ISDIR(info.st_mode)
        || info.st_uid != geteuid() || (info.st_mode & 0077)) return -1;
    return 0;
}

static int bind_private(void)
{
    struct stat info;
    int probe, rc, saved;
    if (!bind(listener, (struct sockaddr *)&endpoint, sizeof(endpoint))) return 0;
    if (errno != EADDRINUSE || lstat(endpoint.sun_path, &info)
        || !S_ISSOCK(info.st_mode) || info.st_uid != geteuid()) return -1;
    /* Only reclaim an abandoned socket in our own private directory. */
    probe = socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (probe < 0) return -1;
    rc = connect(probe, (struct sockaddr *)&endpoint, sizeof(endpoint));
    saved = errno;
    close(probe);
    if (rc == 0 || saved != ECONNREFUSED) {
        errno = EADDRINUSE;
        return -1;
    }
    if (unlink(endpoint.sun_path)) return -1;
    return bind(listener, (struct sockaddr *)&endpoint, sizeof(endpoint));
}

int SmartcarLinux_Open(const char *path, const uint8_t id[16],
                       const sc_field_t *fields, size_t count)
{
    static const uint8_t empty[16] = {0};
    int saved;
    if (listener >= 0) { errno = EALREADY; return -1; }
    if (!path || path[0] != '/' || strlen(path) >= sizeof(endpoint.sun_path)
        || !id || memcmp(id, empty, 16) == 0 || !valid_registry(fields, count)) {
        errno = EINVAL;
        return -1;
    }
    if (private_directory(path)) { errno = EACCES; return -1; }
    listener = socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (listener < 0) return -1;
    endpoint.sun_family = AF_UNIX;
    strcpy(endpoint.sun_path, path);
    if (bind_private() || lstat(path, &bound_socket)) {
        saved = errno;
        close(listener);
        listener = -1;
        errno = saved;
        return -1;
    }
    if (chmod(path, 0600) || listen(listener, 1)) {
        saved = errno;
        SmartcarLinux_Close();
        errno = saved;
        return -1;
    }
    memcpy(build, id, 16);
    boot = now_us() ^ ((uint64_t)getpid() << 32);
    registry = fields;
    registry_count = count;
    Agent_Init();
    return 0;
}

void SmartcarLinux_Close(void)
{
    struct stat info;
    if (listener < 0) return;
    drop_peer();
#if AGENT_ENABLE_TRIGGER
    Agent_SetTriggerHandler(NULL, NULL);
#endif
    close(listener);
    listener = -1;
    if (!lstat(endpoint.sun_path, &info)
        && info.st_dev == bound_socket.st_dev && info.st_ino == bound_socket.st_ino)
        unlink(endpoint.sun_path);
    registry = NULL;
    registry_count = 0;
}
