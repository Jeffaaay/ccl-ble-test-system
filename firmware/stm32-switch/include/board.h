#pragma once
#include <stdbool.h>
#include <stdint.h>

#ifdef CCL_BOARD_8TO1
#define BOARD_VERSION "8TO1 0.1.0"
static inline bool board_valid_route(uint8_t a, uint8_t b)
{
    return a >= 1 && a <= 8 && b == 0;
}
#else
#define BOARD_VERSION "2EN 0.1.1"
#endif

void board_init(void);
void board_start_net(void);
void board_finish_reset(void);
void board_net_irq_enable(void);
void board_mac(uint8_t mac[6]);
uint32_t board_ms(void);
bool board_spi(uint8_t block, uint16_t addr, bool write, uint8_t *data, uint16_t len);
void board_panic(void);
void board_feed(void);
bool board_tripped(void);
void board_clear_fault(void);
void board_off(void);
bool board_arm(void);
uint16_t board_ticks(void);
bool board_address(uint8_t a, uint8_t b);
bool board_enable(uint8_t a, uint8_t b);
