#ifndef SMARTCAR_LINUX_H
#define SMARTCAR_LINUX_H

#include "agent.h"

#ifdef __cplusplus
extern "C" {
#endif

/* The registry is owned by the caller for the entire lifetime of the port.
 * Names, source locations and ids are public metadata. Pointers remain local.
 * Call Poll and access the registered variables on one owner thread.
 * Assign strictly increasing, nonzero ids. A reconnect keeps the trigger
 * handler, but after Close/Open it must be registered again. */
enum sc_type {
    SC_U8 = 1, SC_I8, SC_U16, SC_I16, SC_U32, SC_I32, SC_F32, SC_BOOL
};

typedef struct {
    uint16_t id;
    uint8_t type;
    bool writable;
    const char *name;
    const char *file;
    uint32_t line;
    const void *read_ptr;
    void *write_ptr;
    size_t width;
} sc_field_t;

/* The compiler diagnoses an attempt to register a const value as writable. */
#define SC_READ_ONLY(id, type, var) \
    { (id), (type), false, #var, __FILE__, __LINE__, &(var), NULL, sizeof(var) }
#define SC_READ_WRITE(id, type, var) \
    { (id), (type), true, #var, __FILE__, __LINE__, &(var), &(var), sizeof(var) }

/* One nonblocking Agent per process. Put the socket in a private directory.
 * Open returns -1 with errno set on error. No helper threads are started. */
int SmartcarLinux_Open(const char *path, const uint8_t build_id[16],
                       const sc_field_t *fields, size_t count);
void SmartcarLinux_Poll(void);
void SmartcarLinux_Close(void);

#ifdef __cplusplus
}
#endif
#endif
