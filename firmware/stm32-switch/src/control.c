#include "control.h"
#include "board.h"

enum { BREAK, ADDRESS, SETTLING };
enum { GAP = 11, SETTLE = 201, START_LIMIT = 500 }; /* TIM2 ticks, 100 us */

static void stop(Selector *s, bool fault)
{
    board_off();
    if (fault || board_tripped() || s->current.state == FAULT) {
        s->current = (Status){ .state=FAULT, .result=TRIPPED };
    } else {
        s->current = (Status){ .state=IDLE };
    }
}

static void progress(Selector *s)
{
    Status *v = &s->current;
    if (board_tripped()) {
        stop(s, true);
        return;
    }
    if (v->state != BUSY) return;
    uint16_t now = board_ticks();
    uint16_t elapsed = (uint16_t)(now - s->since);
    if (now >= START_LIMIT) {
        stop(s, true);
    } else if (s->phase == BREAK && elapsed >= GAP) {
        if (!board_address(v->a, v->b)) { stop(s, true); return; }
        s->phase = ADDRESS;
        s->since = board_ticks();
    } else if (s->phase == ADDRESS && elapsed >= GAP) {
        if (!board_enable(v->a, v->b)) { stop(s, true); return; }
        s->phase = SETTLING;
        s->since = board_ticks();
    } else if (s->phase == SETTLING && elapsed >= SETTLE) {
        v->state = READY;
    }
    if (board_tripped()) stop(s, true);
}

Status advance(Selector *s, Request req)
{
    switch (req.op) {
    case NEW_SESSION:
        s->last = 0;
        stop(s, false);
        break;
    case STOP:
        stop(s, false);
        break;
    case RESET_FAULT:
        board_clear_fault();
        s->current = (Status){ .state=IDLE };
        break;
    case QUERY:
        progress(s);
        break;
    case SELECT_PAIR: {
        if (board_tripped() || s->current.state == FAULT) {
            stop(s, true);
            break;
        }
        bool stale = s->last == UINT32_MAX || req.seq != s->last + 1U;
        if (!stale) s->last = req.seq;
#ifdef CCL_BOARD_8TO1
        if (stale || !board_valid_route(req.a, req.b)) {
#else
        if (stale || (!req.a && !req.b) || req.a > 4 || (req.b && (req.b < 5 || req.b > 8))) {
#endif
            stop(s, false);
            Status error = s->current;
            error.result = stale ? STALE : BAD_SLOT;
            return error;
        }
        if (s->current.state != IDLE) {
            Status busy = s->current;
            busy.result = OCCUPIED;
            return busy;
        }
        if (!board_arm()) { stop(s, true); break; }
        s->current = (Status){ .state=BUSY, .seq=req.seq, .a=req.a, .b=req.b };
        s->phase = BREAK;
        s->since = board_ticks();
        break;
    }
    default: stop(s, true); break;
    }
    return s->current;
}
