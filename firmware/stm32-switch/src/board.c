#include "board.h"
#include "stm32f1xx_hal.h"
#include "FreeRTOS.h"
#include "task.h"

#define P(n) (1UL << (n))
#define EN_A P(3)
#ifdef CCL_BOARD_8TO1
#define EN_MASK EN_A
#define ADDR_MASK 7U
#else
#define EN_B P(8)
#define EN_MASK (EN_A | EN_B)
#define ADDR_MASK 3U
#endif
#define NET_RESET P(6)
#define NET_IRQ P(7)
#define NET_CS P(9)

static volatile bool tripped;

static inline void inhibit(void)
{
    GPIOA->BSRR = EN_MASK << 16;
    __DSB();
}

void board_panic(void)
{
    __disable_irq();
    inhibit();
    NVIC_SystemReset();
}

void HardFault_Handler(void) { board_panic(); }
void _init(void) {}

void vApplicationStackOverflowHook(TaskHandle_t task, char *name)
{
    (void)task;
    (void)name;
    board_panic();
}

static void pin(GPIO_TypeDef *port, uint32_t mask, uint32_t mode, uint32_t pull)
{
    GPIO_InitTypeDef cfg = { .Pin=mask, .Mode=mode, .Pull=pull, .Speed=GPIO_SPEED_FREQ_HIGH };
    HAL_GPIO_Init(port, &cfg);
}

static void clock48(void)
{
    FLASH->ACR = FLASH_ACR_PRFTBE | FLASH_ACR_LATENCY_1;
    RCC->CFGR = RCC_CFGR_PLLMULL12 | RCC_CFGR_PPRE1_DIV2;
    RCC->CR |= RCC_CR_PLLON;
    for (uint32_t n = 0; !(RCC->CR & RCC_CR_PLLRDY); ++n)
        if (n == 1000000) board_panic();
    RCC->CFGR |= RCC_CFGR_SW_PLL;
    for (uint32_t n = 0; (RCC->CFGR & RCC_CFGR_SWS) != RCC_CFGR_SWS_PLL; ++n)
        if (n == 1000000) board_panic();
    SystemCoreClock = configCPU_CLOCK_HZ;
}

void board_init(void)
{
    RCC->APB2ENR |= RCC_APB2ENR_IOPAEN | RCC_APB2ENR_IOPBEN | RCC_APB2ENR_AFIOEN;
    (void)RCC->APB2ENR;
    inhibit();
    pin(GPIOA, P(4), GPIO_MODE_INPUT, GPIO_NOPULL);
    pin(GPIOB, P(5), GPIO_MODE_INPUT, GPIO_NOPULL);
#ifdef CCL_BOARD_8TO1
    GPIOA->BSRR = ADDR_MASK << 16;
#endif
    pin(GPIOA, EN_MASK | ADDR_MASK, GPIO_MODE_OUTPUT_PP, GPIO_NOPULL);
#ifndef CCL_BOARD_8TO1
    pin(GPIOB, P(0) | P(1), GPIO_MODE_OUTPUT_PP, GPIO_NOPULL);
#endif
    GPIOB->BSRR = NET_CS | P(12) | (NET_RESET << 16);
    pin(GPIOB, NET_CS | NET_RESET | P(12), GPIO_MODE_OUTPUT_PP, GPIO_NOPULL);
    clock48();
    SCB->VTOR = FLASH_BASE;
    NVIC_SetPriorityGrouping(3);
    RCC->APB1ENR |= RCC_APB1ENR_SPI2EN | RCC_APB1ENR_TIM2EN;
    (void)RCC->APB1ENR;
    pin(GPIOB, P(13) | P(15), GPIO_MODE_AF_PP, GPIO_NOPULL);
    pin(GPIOB, P(14), GPIO_MODE_INPUT, GPIO_NOPULL);
    SPI2->CR1 = SPI_CR1_SSM | SPI_CR1_SSI | SPI_CR1_MSTR | SPI_CR1_BR_0;
    SPI2->CR1 |= SPI_CR1_SPE;
    pin(GPIOB, NET_IRQ, GPIO_MODE_IT_FALLING, GPIO_PULLUP);
    NVIC_SetPriority(EXTI9_5_IRQn, 6);
    TIM2->PSC = configCPU_CLOCK_HZ / 10000U - 1U;
    TIM2->ARR = 9999U;
    TIM2->CR1 = TIM_CR1_OPM | TIM_CR1_URS;
    NVIC_SetPriority(TIM2_IRQn, 1);
    NVIC_EnableIRQ(TIM2_IRQn);
    IWDG->KR = 0xCCCC;
    IWDG->KR = 0x5555;
    IWDG->PR = 3;
    IWDG->RLR = 2499;
    for (uint32_t n = 0; IWDG->SR != 0; ++n)
        if (n == 1000000) board_panic();
    board_feed();
}

void board_feed(void) { IWDG->KR = 0xAAAA; }

void TIM2_IRQHandler(void)
{
    inhibit();
    tripped = true;
    TIM2->DIER = 0;
    TIM2->SR = 0;
    __DSB();
}

bool board_tripped(void) { return tripped || (TIM2->SR & TIM_SR_UIF); }
uint16_t board_ticks(void) { return (uint16_t) TIM2->CNT; }

void board_off(void)
{
    uint32_t mask = __get_PRIMASK();
    __disable_irq();
    inhibit();
    TIM2->CR1 &= ~TIM_CR1_CEN;
    TIM2->DIER = 0;
    if (TIM2->SR & TIM_SR_UIF) tripped = true;
    TIM2->SR = 0;
    NVIC_ClearPendingIRQ(TIM2_IRQn);
    __DSB();
    __set_PRIMASK(mask);
}

void board_clear_fault(void)
{
    board_off();
    tripped = false;
}

bool board_arm(void)
{
    board_off();
    if (tripped) return false;
    TIM2->EGR = TIM_EGR_UG;
    TIM2->CNT = 0;
    TIM2->SR = 0;
    TIM2->DIER = TIM_DIER_UIE;
    TIM2->CR1 |= TIM_CR1_CEN;
    return true;
}

static bool can_start(void)
{
    return !board_tripped() && (TIM2->CR1 & TIM_CR1_CEN) && board_ticks() < 500;
}

static uint32_t address_bits(uint8_t slot)
{
    uint32_t value = slot ? ((slot - 1U) & ADDR_MASK) : 0U;
    return ((ADDR_MASK ^ value) << 16) | value;
}

bool board_address(uint8_t a, uint8_t b)
{
#ifdef CCL_BOARD_8TO1
    if (!board_valid_route(a, b)) { inhibit(); return false; }
#endif
    if (!can_start()) return false;
    GPIOA->BSRR = address_bits(a);
#ifndef CCL_BOARD_8TO1
    GPIOB->BSRR = address_bits(b);
#endif
    return true;
}

bool board_enable(uint8_t a, uint8_t b)
{
#ifdef CCL_BOARD_8TO1
    if (!board_valid_route(a, b)) { inhibit(); return false; }
#else
    if ((!a && !b) || a > 4 || (b && (b < 5 || b > 8))) return false;
#endif
    uint32_t mask = __get_PRIMASK();
    __disable_irq();
    bool ok = can_start();
    if (ok) {
#ifdef CCL_BOARD_8TO1
        GPIOA->BSRR = EN_A;
#else
        GPIOA->BSRR = (a ? EN_A : 0U) | (b ? EN_B : 0U);
#endif
        __DSB();
        ok = can_start();
    }
    if (!ok) inhibit();
    __set_PRIMASK(mask);
    return ok;
}

void board_start_net(void) { GPIOB->BSRR = NET_RESET << 16; }
void board_finish_reset(void) { GPIOB->BSRR = NET_RESET; }

void board_net_irq_enable(void)
{
    EXTI->PR = NET_IRQ;
    NVIC_EnableIRQ(EXTI9_5_IRQn);
}

void board_mac(uint8_t mac[6])
{
    const volatile uint8_t *uid = (const volatile uint8_t *)UID_BASE;
    uint32_t h = 2166136261U;
    for (unsigned i = 0; i < 12; ++i) h = (h ^ uid[i]) * 16777619U;
    mac[0] = 2;
    mac[1] = 0xCC;
    for (unsigned i = 0; i < 4; ++i) mac[2+i] = (uint8_t)(h >> (8*i));
}

uint32_t board_ms(void) { return xTaskGetTickCount(); }

static bool spi_wait(uint32_t mask, uint32_t expected)
{
    for (unsigned n = 0; n < 10000; ++n)
        if ((SPI2->SR & mask) == expected) return true;
    return false;
}

bool board_spi(uint8_t block, uint16_t addr, bool write, uint8_t *data, uint16_t len)
{
    const uint8_t header[3] = { (uint8_t)(addr >> 8), (uint8_t)addr,
        (uint8_t)((block << 3) | (write ? 4 : 0)) };
    GPIOB->BSRR = NET_CS << 16;
    bool ok = true;
    for (unsigned i = 0; i < 3U + len; ++i) {
        if (!spi_wait(SPI_SR_TXE, SPI_SR_TXE)) { ok = false; break; }
        SPI2->DR = i < 3 ? header[i] : (write ? data[i-3] : 0);
        if (!spi_wait(SPI_SR_RXNE, SPI_SR_RXNE)) { ok = false; break; }
        uint8_t v = (uint8_t)SPI2->DR;
        if (!write && i >= 3) data[i-3] = v;
    }
    ok = ok && spi_wait(SPI_SR_BSY, 0);
    GPIOB->BSRR = NET_CS;
    if (!ok) board_panic();
    return ok;
}
