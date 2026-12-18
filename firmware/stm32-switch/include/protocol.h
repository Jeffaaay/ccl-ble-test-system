#pragma once
#include "control.h"

typedef struct {
    char line[64], tx[64];
    uint8_t used;
    bool greeted;
    uint32_t waiting, started, pending_since, line_since;
} Session;

void session_open(Session *s);
bool session_feed(Session *s, const uint8_t *data, unsigned size);
bool session_flush(Session *s);
