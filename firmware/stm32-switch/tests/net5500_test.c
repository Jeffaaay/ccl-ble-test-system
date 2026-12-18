/* Host-only register model. Build with src/net5500.c and -Iinclude. */
#include "net5500.h"
#include <assert.h>
#include <stdio.h>
#include <string.h>

static const uint8_t ip[] = {192, 168, 17, 120};
static const uint8_t mac[] = {2, 1, 2, 3, 4, 5};
static uint8_t common[64], sock[64], tx[2048], rx[2048];
static uint32_t now;
static unsigned transfers, fail_at, unstable;
static bool command_stuck, ignore_write, drop_during_transfer;
static uint16_t rx_tail;

uint32_t board_ms(void) { return now; }

static uint16_t get16(unsigned index)
{
    return (uint16_t)((sock[index] << 8) | sock[index + 1]);
}

static void set16(unsigned index, uint16_t value)
{
    sock[index] = (uint8_t)(value >> 8);
    sock[index + 1] = (uint8_t)value;
}

static void run_command(uint8_t cmd)
{
    switch (cmd) {
    case 0x10:
        sock[3] = 0;
        break;
    case 1:
        assert(!sock[3] && sock[0] == 1 && get16(4) == 4321);
        sock[3] = 0x13;
        set16(0x20, 2048);
        set16(0x26, 0);
        break;
    case 2:
        assert(sock[3] == 0x13);
        sock[3] = 0x14;
        break;
    case 0x40:
        set16(0x26, (uint16_t)(rx_tail - get16(0x28)));
        break;
    case 0x20:
        assert(sock[3] == 0x17);
        break;
    default:
        assert(0);
    }
    sock[1] = 0;
}

bool board_spi(uint8_t block, uint16_t addr, bool write, uint8_t *data, uint16_t len)
{
    ++transfers;
    assert(transfers < 10000 && block < 4 && len);
    if (transfers == fail_at) return false;
    if (ignore_write && write) return true;
    if (block >= 2) {
        assert((block == 2) == write);
        for (unsigned i = 0; i < len; i++) {
            unsigned offset = (addr + i) % 2048;
            if (write) tx[offset] = data[i];
            else data[i] = rx[offset];
        }
        if (drop_during_transfer) {
            sock[2] = 2;
            sock[3] = 0x1c;
        }
        return true;
    }
    assert(addr + len <= 64);
    uint8_t *reg = block ? sock : common;
    if (!write) {
        memcpy(data, reg + addr, len);
        if (block && addr == 0x26 && unstable) data[1] = (uint8_t)unstable--;
    } else if (block && addr == 2) {
        sock[2] &= (uint8_t)~data[0];
    } else {
        memcpy(reg + addr, data, len);
        if (block && addr == 1 && !command_stuck) run_command(data[0]);
    }
    return true;
}

static void reset(void)
{
    memset(common, 0, sizeof common);
    memset(sock, 0, sizeof sock);
    transfers = fail_at = unstable = now = 0;
    command_stuck = ignore_write = drop_during_transfer = false;
    common[0x39] = 4;
}

static void connect_client(void)
{
    assert(sock[3] == 0x14);
    sock[3] = 0x16;
    assert(net_poll() == 0);
    sock[3] = 0x17;
    sock[2] = 1;
    assert(net_poll() == 1 && sock[2] == 0);
}

static void start(void)
{
    reset();
    assert(net_init(ip, mac, 4321));
    assert(!memcmp(common + 1, ip, 3) && common[4] == 1);
    assert(common[5] == 255 && common[6] == 255 && common[7] == 255 && !common[8]);
    assert(!memcmp(common + 9, mac, 6) && !memcmp(common + 15, ip, 4));
    assert(common[0x18] == 1 && sock[0x2c] == 0x1f);
    assert(get16(0x1e) == 0x0202 && sock[0x2f] == 1);
    assert(!net_poll() && !sock[3]); /* no cable */
    common[0x2e] = 1;
    assert(!net_poll());
    connect_client();
}

static void stream_test(void)
{
    start();
    uint8_t buf[4];
    set16(0x28, 0xfffe);
    set16(0x26, 4);
    rx_tail = 2;
    rx[2046] = 'a'; rx[2047] = 'b'; rx[0] = 'c'; rx[1] = 'd';
    sock[2] = 4;
    assert(net_poll() == 1 && !sock[2]);
    unstable = 4;
    assert(!net_recv(buf, sizeof buf) && get16(0x28) == 0xfffe);
    assert(net_recv(buf, 3) == 3 && get16(0x28) == 1);
    assert(net_recv(buf + 3, 1) == 1 && get16(0x28) == 2);
    assert(!memcmp(buf, "abcd", 4) && !net_recv(buf, 1));

    set16(0x24, 0xffff);
    set16(0x20, 3);
    assert(!net_send(buf, 4) && get16(0x24) == 0xffff);
    set16(0x20, 2048);
    assert(net_send(buf, 4) == 4 && get16(0x24) == 3);
    assert(tx[2047] == 'a' && !memcmp(tx, "bcd", 3));
    assert(!net_send(buf, 4));
    sock[2] = 0x10;
    assert(net_poll() == 1 && net_send(buf, 4) == 4);
    assert(net_send(buf, 2049) == -1);
}

static void session_test(void)
{
    start();
    sock[3] = 0x1c;
    sock[2] = 0x1a; /* simultaneous FIN, timeout and send completion */
    assert(!net_poll() && net_send(ip, 4) < 0);
    connect_client();
    sock[3] = 0;
    assert(!net_poll());
    connect_client();
    common[0x2e] = 0;
    assert(!net_poll() && !sock[3]);
    common[0x2e] = 1;
    assert(!net_poll());
    connect_client();
    net_drop();
    assert(sock[3] == 0x14);
    sock[3] = 0x17; /* new client connects before the next poll */
    sock[2] = 1;
    assert(!net_poll() && net_send(ip, 4) < 0);
    assert(net_poll() == 1);
    now = UINT32_MAX - 20;
    assert(net_send(ip, 4) == 4);
    now += 1199;
    assert(net_poll() == 1);
    now++;
    assert(net_poll() == 0);
    connect_client();
    assert(net_send(ip, 4) == 4);
    sock[2] = 8;
    assert(!net_poll());
}

static void failure_test(void)
{
    reset();
    common[0x39] = 0xff;
    assert(!net_init(ip, mac, 4321));
    reset();
    ignore_write = true;
    assert(!net_init(ip, mac, 4321));
    start();
    fail_at = transfers + 1;
    assert(net_poll() == -1 && net_poll() == -1);
    start();
    fail_at = transfers + 4; /* fail on TX payload, before pointer commit */
    assert(net_send(ip, 4) == -1 && !get16(0x24) && net_poll() == -1);
    start();
    common[0x18] = 0;
    assert(net_poll() == -1);
    start();
    command_stuck = true;
    net_drop(); /* board_ms() frozen, finite SPI retry budget */
    assert(net_poll() == -1 && transfers < 300);
}

static void transfer_disconnect_test(void)
{
    uint8_t buf[4];
    start();
    drop_during_transfer = true;
    set16(0x26, 4);
    assert(net_recv(buf, sizeof buf) == -1);
    assert(!net_poll());
    connect_client();
    assert(net_send(ip, 4) == -1 && !get16(0x24));
    assert(!net_poll());
}

int main(void)
{
    stream_test();
    session_test();
    failure_test();
    transfer_disconnect_test();
    puts("W5500 register-model tests passed");
    return 0;
}
