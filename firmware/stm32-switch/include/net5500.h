#ifndef CCL_NET5500_H
#define CCL_NET5500_H

#include <stdbool.h>
#include <stdint.h>

/* One owner (NetTask), never call from an ISR. Reset the W5500 before init. */
bool net_init(const uint8_t ip[4], const uint8_t mac[6], uint16_t port);

/* On INTn and at least every 5 ms. 1: connected, 0: discard the old session,
 * -1: discard session, hardware reset and reinitialize. */
int net_poll(void);

/* Only after poll == 1. 0 means retry, -1 means discard data and drop.
 * RX is a TCP stream. TX accepts all len bytes (max 2048) or none.
 * Acceptance by the chip does not confirm delivery to the application. */
int net_recv(uint8_t *out, uint16_t cap);
int net_send(const uint8_t *data, uint16_t len);

/* Abort immediately. Even if a new peer arrives, poll reports offline first. */
void net_drop(void);

#endif
