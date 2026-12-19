#include "protocol.h"
#include "board.h"
#include "net5500.h"
#include <string.h>

#define BOARD_VERSION "2EN 0.1.1"

static Status action(Operation op)
{
    return exchange((Request){ .op=op });
}

void session_open(Session *s)
{
    action(NEW_SESSION);
    *s = (Session){ .started=board_ms() };
}

static void reply(Session *s, const char *text)
{
    size_t n = strlen(text);
    if (n >= sizeof s->tx) board_panic();
    memcpy(s->tx, text, n+1);
    s->pending_since = board_ms();
}

static void stop_reply(Session *s, const char *text)
{
    action(STOP);
    s->waiting = 0;
    reply(s, text);
}

static void report(Session *s, Status st, bool ready)
{
    static const char *const prefix[] = {
        "STATUS IDLE ", "STATUS BUSY ", "STATUS READY ", "STATUS FAULT "
    };
    reply(s, ready ? "READY " : prefix[st.state]);
    char *p = s->tx + strlen(s->tx);
    char digits[10];
    unsigned n = 0;
    do {
        digits[n++] = '0' + st.seq % 10;
        st.seq /= 10;
    } while (st.seq);
    while (n) *p++ = digits[--n];
    *p++ = ' ';
    *p++ = '0' + st.a;
    *p++ = ' ';
    *p++ = '0' + st.b;
    *p++ = '\n';
    *p = 0;
}

static bool number(const char **cursor, uint32_t *value, char terminator)
{
    const char *p = *cursor;
    uint32_t x = 0;
    if (*p < '0' || *p > '9') return false;
    while (*p >= '0' && *p <= '9') {
        uint32_t d = (uint32_t)(*p++ - '0');
        if (x > (UINT32_MAX-d)/10U) return false;
        x = 10U*x + d;
    }
    if (*p != terminator) return false;
    *cursor = p+1;
    *value = x;
    return true;
}

static void command(Session *s)
{
    const char *p = s->line;
    if (!strcmp(p, "OFF")) {
        stop_reply(s, "OFF\n");
    } else if (s->tx[0] || s->waiting) {
        stop_reply(s, "ERR BUSY\n");
    } else if (!strcmp(p, "HELLO") && !s->greeted) {
        s->greeted = true;
        reply(s, "HELLO " BOARD_VERSION "\n");
    } else if (!s->greeted) {
        stop_reply(s, "ERR HELLO\n");
    } else if (!strcmp(p, "STATUS")) {
        report(s, action(QUERY), false);
    } else if (!strcmp(p, "VERSION")) {
        reply(s, "VERSION " BOARD_VERSION "\n");
    } else if (!strcmp(p, "RESET_FAULT")) {
        action(RESET_FAULT);
        reply(s, "RESET_FAULT\n");
    } else if (!strncmp(p, "SELECT ", 7)) {
        uint32_t seq, a, b;
        p += 7;
        if (!number(&p,&seq,' ') || !number(&p,&a,' ') || !number(&p,&b,0) || a>255 || b>255) {
            stop_reply(s, "ERR FORMAT\n");
            return;
        }
        Status st = exchange((Request){SELECT_PAIR, seq, (uint8_t)a, (uint8_t)b});
        switch (st.result) {
        case OK:
            s->waiting = seq;
            s->pending_since = board_ms();
            break;
        case OCCUPIED: stop_reply(s, "ERR BUSY\n"); break;
        case TRIPPED: stop_reply(s, "ERR FAULT\n"); break;
        case STALE: stop_reply(s, "ERR SEQ\n"); break;
        default: stop_reply(s, "ERR SLOT\n"); break;
        }
    } else {
        stop_reply(s, "ERR FORMAT\n");
    }
}

static bool expired(const Session *s)
{
    uint32_t now = board_ms();
    return (!s->greeted && now-s->started >= 3000U)
        || (s->used && now-s->line_since >= 200U)
        || ((s->waiting || s->tx[0]) && now-s->pending_since >= 200U);
}

bool session_feed(Session *s, const uint8_t *data, unsigned size)
{
    if (expired(s)) { action(STOP); return false; }
    for (unsigned i = 0; i < size; ++i) {
        uint8_t ch = data[i];
        if (ch == '\n') {
            if (s->used && s->line[s->used-1] == '\r') s->used--;
            s->line[s->used] = 0;
            command(s);
            s->used = 0;
        } else {
            if ((ch != '\r' && (ch < 32 || ch > 126)) || s->used >= sizeof s->line-1) {
                action(STOP);
                return false;
            }
            if (!s->used) s->line_since = board_ms();
            s->line[s->used++] = (char)ch;
        }
    }
    return true;
}

bool session_flush(Session *s)
{
    if (expired(s)) {
        action(STOP);
        return false;
    }
    if (s->waiting) {
        Status st = action(QUERY);
        if (st.seq != s->waiting || st.state == FAULT || board_tripped()) {
            stop_reply(s, "ERR FAULT\n");
        } else if (st.state == BUSY) {
            return true;
        } else if (st.state == READY && !s->tx[0]) {
            report(s, st, true);
        }
    }
    if (!s->tx[0]) return true;
    int n = net_send((const uint8_t *)s->tx, (uint16_t)strlen(s->tx));
    if (n < 0) return false;
    if (n > 0) {
        s->waiting = 0;
        s->tx[0] = 0;
    }
    return true;
}
