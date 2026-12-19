#include "board.h"
#include "protocol.h"
#include "net5500.h"
#include <assert.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>

static Session session;
static Selector selector;
static uint32_t ms;
static uint16_t tick;
static bool enabled, trip, blocked;
static char sent[128];

#ifdef CCL_BOARD_8TO1
#define EXPECTED_BOARD "8TO1 0.1.0"
#define TEST_ROUTE "8 0"
#else
#define EXPECTED_BOARD "2EN 0.1.1"
#define TEST_ROUTE "2 6"
#endif

void board_panic(void) { abort(); }
bool board_tripped(void) { return trip; }
uint16_t board_ticks(void) { return tick; }
uint32_t board_ms(void) { return ms; }
void board_clear_fault(void) { enabled = trip = false; }
void board_off(void) { enabled = false; }
bool board_arm(void) { tick = 0; enabled = false; return !trip; }
bool board_address(uint8_t a,uint8_t b) { (void)a; (void)b; assert(!enabled); return true; }
bool board_enable(uint8_t a,uint8_t b) { assert((a||b)&&!trip); enabled=true; return true; }
Status exchange(Request req) { return advance(&selector,req); }
int net_send(const uint8_t *data,uint16_t len)
{
    if (blocked) return 0;
    assert(len < sizeof sent && !*sent);
    memcpy(sent,data,len);
    sent[len]=0;
    return len;
}

static bool feed(const char *cmd)
{
    return session_feed(&session,(const uint8_t *)cmd,(unsigned)strlen(cmd));
}

static void expect(const char *cmd, const char *reply)
{
    assert(feed(cmd));
    assert(session_flush(&session));
    assert(strcmp(sent,reply)==0);
    sent[0]=0;
}

static void start(void)
{
    session_open(&session);
    assert(!enabled);
    expect("HE","");
    expect("LLO\r\n","HELLO " EXPECTED_BOARD "\n");
    expect("VERSION\n","VERSION " EXPECTED_BOARD "\n");
}

static void select_one(void)
{
    expect("SELECT 1 " TEST_ROUTE "\n","");
    tick=11;
    expect("","");
    tick=22;
    expect("","");
    assert(enabled);
}

#ifdef CCL_BOARD_8TO1
static void eight_to_one(void)
{
    start();
    for (int slot = 1; slot <= 8; ++slot) {
        char line[64];
        snprintf(line, sizeof line, "SELECT %d %d 0\n", slot, slot);
        expect(line, "");
        tick = 11;
        expect("", "");
        assert(!enabled);
        tick = 22;
        expect("", "");
        assert(enabled);
        tick = 223;
        snprintf(line, sizeof line, "READY %d %d 0\n", slot, slot);
        expect("", line);
        snprintf(line, sizeof line, "STATUS READY %d %d 0\n", slot, slot);
        expect("STATUS\n", line);
        expect("OFF\n", "OFF\n");
        expect("STATUS\n", "STATUS IDLE 0 0 0\n");
        assert(!enabled);
    }
    start();
    select_one();
    tick = 223;
    expect("", "READY 1 8 0\n");
    expect("SELECT 2 1 5\n", "ERR SLOT\n");
    assert(!enabled);
    expect("SELECT 3 0 5\n", "ERR SLOT\n");
    expect("SELECT 4 1 1\n", "ERR SLOT\n");
    expect("SELECT 5 9 0\n", "ERR SLOT\n");
    expect("SELECT 6 255 0\n", "ERR SLOT\n");
    expect("SELECT 7 8\n", "ERR FORMAT\n");
    expect("SELECT 7 8 0 1\n", "ERR FORMAT\n");
    expect("STATUS\n", "STATUS IDLE 0 0 0\n");
    assert(!enabled);
}
#endif

int main(void)
{
#ifdef CCL_BOARD_8TO1
    eight_to_one();
#endif
    session_open(&session);
    expect("SELECT 1 1 5\n","ERR HELLO\n");
    start();
    expect("STATUS\n","STATUS IDLE 0 0 0\n");
    select_one();
    tick=223;
    expect("","READY 1 " TEST_ROUTE "\n");
    expect("STATUS\n","STATUS READY 1 " TEST_ROUTE "\n");
    expect("OFF\n","OFF\n");
    assert(!enabled);
    expect("SELECT 1 " TEST_ROUTE "\n","ERR SEQ\n");
    expect("SELECT 3 " TEST_ROUTE "\n","ERR SEQ\n");
    expect("SELECT 2 1 4\n","ERR SLOT\n");
    expect("SELECT 3 0 0\n","ERR SLOT\n");
#ifdef CCL_BOARD_8TO1
    expect("SELECT 4 7 0\n","");
    expect("OFF\n","OFF\n");
    expect("SELECT 5 1 0\nOFF\n","OFF\n");
#else
    expect("SELECT 4 0 7\n","");
    expect("OFF\n","OFF\n");
    expect("SELECT 5 1 5\nOFF\n","OFF\n");
#endif
    expect("SELECT 4294967296 1 5\n","ERR FORMAT\n");
    expect("SELECT 6 257 5\n","ERR FORMAT\n");
    expect("SELECT 6 -1 5\n","ERR FORMAT\n");
    start();
    select_one();
    expect("SELECT 2 3 7\n","ERR BUSY\n");
    assert(!enabled);
    start();
    select_one();
    trip=true;
    expect("","ERR FAULT\n");
    assert(!enabled);
    start();
    expect("STATUS\n","STATUS FAULT 0 0 0\n");
    expect("SELECT 1 1 0\n","ERR FAULT\n");
    expect("RESET_FAULT\n","RESET_FAULT\n");
    assert(!enabled);
    start();
    select_one();
    blocked=true;
    tick=230;
    expect("","");
    blocked=false;
    expect("OFF\n","OFF\n");
    assert(!enabled);
    start();
    select_one();
    start();
    expect("STATUS\n","STATUS IDLE 0 0 0\n");
    select_one();
    tick=510;
    expect("","ERR FAULT\n");
    expect("RESET_FAULT\n","RESET_FAULT\n");
    ms=UINT32_MAX-99;
    start();
    expect("SELECT 1 1 5","");
    ms+=201;
    assert(!feed("\n") && !enabled);
    start();
    select_one();
    ms+=200;
    assert(!session_flush(&session) && !enabled);
    start();
    select_one();
    assert(!feed("not a valid line that is definitely longer than sixty four characters and won't be accepted\n") && !enabled);
    start();
    assert(!feed("\x01"));
    puts("Control/protocol: framing, replay, faults, OFF, backpressure and stale sessions OK");
    return 0;
}
