#pragma once
#include <stdbool.h>
#include <stdint.h>

typedef enum { QUERY, SELECT_PAIR, STOP, NEW_SESSION, RESET_FAULT } Operation;
typedef enum { IDLE, BUSY, READY, FAULT } State;
typedef enum { OK, BAD_SLOT, STALE, OCCUPIED, TRIPPED } Result;
typedef struct {
    Operation op;
    uint32_t seq;
    uint8_t a, b;
} Request;
typedef struct {
    State state;
    Result result;
    uint32_t seq;
    uint8_t a, b;
} Status;
typedef struct {
    Status current;
    uint32_t last;
    uint16_t since;
    uint8_t phase;
} Selector;
Status advance(Selector *s, Request req);
Status exchange(Request req);
