/* WIZnet W5500 v1.1.0 sections 3-4, socket 0 in TCP server mode.
 * https://docs.wiznet.io/img/products/w5500/W5500_ds_v110e.pdf */
#include "net5500.h"

extern bool board_spi(uint8_t block, uint16_t addr, bool write, uint8_t *data, uint16_t len);
extern uint32_t board_ms(void);

enum { COMMON = 0, SOCKET0 = 1, TX0 = 2, RX0 = 3 };
enum { GAR = 0x01, SIMR = 0x18, PHYCFGR = 0x2e, VERSIONR = 0x39 };
enum {
    S_MR = 0x00, S_CR = 0x01, S_IR = 0x02, S_SR = 0x03, S_PORT = 0x04,
    S_RXBUF_SIZE = 0x1e, S_TX_FSR = 0x20, S_TX_WR = 0x24, S_RX_RSR = 0x26,
    S_RX_RD = 0x28, S_IMR = 0x2c, S_KPALVTR = 0x2f
};
enum { OPEN = 1, LISTEN = 2, CLOSE = 0x10, SEND = 0x20, RECV = 0x40 };
enum {
    CLOSED = 0, INIT = 0x13, LISTENING = 0x14, SYNRECV = 0x16,
    ESTABLISHED = 0x17, CLOSE_WAIT = 0x1c
};
enum { CON = 1, DISCON = 2, DATA = 4, TIMEOUT = 8, SEND_OK = 16, ALL_IRQ = 0x1f };
enum { BUF_SIZE = 2048, LOCAL_CMD_MS = 3, SEND_LIMIT_MS = 1200 };

static struct {
    bool ready, connected, report_down, sending;
    uint16_t port;
    uint32_t send_ms;
} net;

static int fault(void)
{
    net.ready = false;
    return -1;
}

static bool read8(uint8_t block, uint16_t reg, uint8_t *value)
{
    return board_spi(block, reg, false, value, 1);
}

static bool write8(uint16_t reg, uint8_t value)
{
    return board_spi(SOCKET0, reg, true, &value, 1);
}

static bool read16(uint16_t reg, uint16_t *value)
{
    uint8_t b[2];
    if (!board_spi(SOCKET0, reg, false, b, 2)) return false;
    *value = (uint16_t)((b[0] << 8) | b[1]);
    return true;
}

static bool write16(uint16_t reg, uint16_t value)
{
    uint8_t b[2] = { (uint8_t)(value >> 8), (uint8_t)value };
    return board_spi(SOCKET0, reg, true, b, 2);
}

/* Bound both elapsed time and iterations, even if the tick stops. Sn_CR == 0
 * means command acceptance only. OPEN and CLOSE also require the new Sn_SR. */
static bool wait_reg(uint16_t reg, uint8_t target)
{
    uint32_t start = board_ms();
    for (unsigned n = 0; n < 128; n++) {
        uint8_t value;
        if (!read8(SOCKET0, reg, &value)) return false;
        if (value == target) return true;
        if (reg == S_SR && target == LISTENING &&
            (value == SYNRECV || value == ESTABLISHED || value == CLOSE_WAIT)) return true;
        if (board_ms() - start >= LOCAL_CMD_MS) break;
    }
    return false;
}

static bool command(uint8_t cmd)
{
    return write8(S_CR, cmd) && wait_reg(S_CR, 0);
}

static bool listen_start(void)
{
    /* LISTEN may advance directly to SYNRECV or ESTABLISHED before we poll. */
    return write8(S_IR, ALL_IRQ) && write8(S_MR, 1) && write16(S_PORT, net.port)
        && command(OPEN) && wait_reg(S_SR, INIT)
        && command(LISTEN) && wait_reg(S_SR, LISTENING);
}

bool net_init(const uint8_t ip[4], const uint8_t mac[6], uint16_t port)
{
    net.ready = false;
    if (!ip || !mac || !port || !ip[3] || ip[3] == 255 || (mac[0] & 1)
        || !(mac[0] | mac[1] | mac[2] | mac[3] | mac[4] | mac[5])) return false;
    uint8_t version;
    if (!read8(COMMON, VERSIONR, &version) || version != 4) return false;

    /* Contiguous GAR, SUBR, SHAR, SIPR registers. */
    uint8_t cfg[] = { ip[0], ip[1], ip[2], 1, 255, 255, 255, 0,
                      mac[0], mac[1], mac[2], mac[3], mac[4], mac[5],
                      ip[0], ip[1], ip[2], ip[3] };
    uint8_t check[sizeof cfg];
    /* SIMR socket 0 only, RTR 1000 x 100 us, RCR 2. */
    uint8_t retry[] = { 1, 0x03, 0xe8, 2 };
    if (!board_spi(COMMON, GAR, true, cfg, sizeof cfg)
        || !board_spi(COMMON, GAR, false, check, sizeof check)) return false;
    for (unsigned i = 0; i < sizeof cfg; i++) {
        if (check[i] != cfg[i]) return false;
    }
    if (!board_spi(COMMON, SIMR, true, retry, sizeof retry)
        || !write16(S_RXBUF_SIZE, 0x0202) /* RX and TX: 2 KiB each */
        || !write8(S_KPALVTR, 1) /* 5 s, after initial TCP traffic */
        || !write8(S_IMR, ALL_IRQ) || !write8(S_IR, ALL_IRQ)) return false;
    net.port = port;
    net.connected = net.report_down = net.sending = false;
    net.ready = true;
    return true;
}

static int restart(bool link)
{
    net.connected = net.sending = false;
    if (!command(CLOSE) || !wait_reg(S_SR, CLOSED) || !write8(S_IR, ALL_IRQ)
        || (link && !listen_start())) return fault();
    return 0;
}

void net_drop(void)
{
    if (!net.ready) return;
    uint8_t phy;
    net.report_down = true;
    if (!read8(COMMON, PHYCFGR, &phy)) {
        fault();
        return;
    }
    restart((phy & 1) != 0);
}

int net_poll(void)
{
    if (!net.ready) return -1;
    if (net.report_down) {
        net.report_down = false;
        return 0;
    }
    uint8_t version, mask, phy, sr, irq;
    /* A brownout can leave VERSIONR valid but restore SIMR to zero. */
    if (!read8(COMMON, VERSIONR, &version) || version != 4
        || !read8(COMMON, SIMR, &mask) || mask != 1
        || !read8(COMMON, PHYCFGR, &phy) || !read8(SOCKET0, S_IR, &irq)
        || !read8(SOCKET0, S_SR, &sr)) return fault();
    if (!(phy & 1)) return (net.connected || sr != CLOSED || irq) ? restart(false) : 0;
    if ((irq & (DISCON | TIMEOUT)) || (net.connected && sr != ESTABLISHED))
        return restart(true);
    if (sr == CLOSED) return listen_start() ? 0 : fault();
    if (sr == LISTENING || sr == SYNRECV) return 0;
    if (sr != ESTABLISHED) return restart(true);

    /* Clear only observed bits. Always inspect RX_RSR even without a new edge. */
    uint8_t ack = irq & (CON | DATA | SEND_OK);
    if (ack && !write8(S_IR, ack)) return fault();
    if (irq & SEND_OK) net.sending = false;
    if (net.sending && board_ms() - net.send_ms >= SEND_LIMIT_MS) return restart(true);
    net.connected = true;
    return 1;
}

/* Counters can change between their high and low byte reads. Two equal
 * snapshots are required. Defer continuously changing counters to next poll. */
static int stable_size(uint16_t reg)
{
    uint16_t prev, value;
    if (!read16(reg, &prev)) return fault();
    for (unsigned n = 0; n < 3; n++) {
        if (!read16(reg, &value)) return fault();
        if (prev == value) return value <= BUF_SIZE ? (int)value : fault();
        prev = value;
    }
    return 0;
}

/* A FIN or link loss may race a buffer transfer after the most recent poll.
 * Never deliver its bytes as a new command or commit another response. */
static bool still_connected(void)
{
    uint8_t phy, state[2]; /* Sn_IR and Sn_SR */
    if (!read8(COMMON, PHYCFGR, &phy)
        || !board_spi(SOCKET0, S_IR, false, state, sizeof state)) {
        fault();
        return false;
    }
    if ((phy & 1) && !(state[0] & (DISCON | TIMEOUT)) && state[1] == ESTABLISHED)
        return true;
    net_drop();
    return false;
}

int net_recv(uint8_t *out, uint16_t cap)
{
    if (!net.ready || !net.connected || !out || !cap) return -1;
    int size = stable_size(S_RX_RSR);
    if (size <= 0) return size;
    uint16_t n = size < cap ? (uint16_t)size : cap;
    uint16_t rd;
    /* W5500 maps the full 16-bit pointer onto the circular socket memory. */
    if (!read16(S_RX_RD, &rd) || !board_spi(RX0, rd, false, out, n)
        || !write16(S_RX_RD, (uint16_t)(rd + n)) || !command(RECV)) return fault();
    return still_connected() ? n : -1;
}

int net_send(const uint8_t *data, uint16_t len)
{
    if (!net.ready || !net.connected || !data || !len || len > BUF_SIZE) return -1;
    if (net.sending) return 0;
    int space = stable_size(S_TX_FSR);
    if (space < 0) return -1;
    if (space < len) return 0;
    uint16_t wr;
    if (!read16(S_TX_WR, &wr)
        || !board_spi(TX0, wr, true, (uint8_t *)data, len)) return fault();
    if (!still_connected()) return -1;
    if (!write16(S_TX_WR, (uint16_t)(wr + len)) || !command(SEND)) return fault();
    net.send_ms = board_ms();
    net.sending = true;
    return len;
}
