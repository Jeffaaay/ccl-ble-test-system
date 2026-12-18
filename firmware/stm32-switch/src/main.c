#include "stm32f1xx_hal.h"
#include "FreeRTOS.h"
#include "task.h"
#include "queue.h"
#include "board.h"
#include "control.h"
#include "protocol.h"
#include "net5500.h"

static StaticTask_t switch_tcb, network_tcb;
static StackType_t switch_stack[384], network_stack[768];
static StaticQueue_t command_queue, answer_queue;
static uint8_t command_data[sizeof(Request)], answer_data[sizeof(Status)];
static QueueHandle_t commands, answers;
static TaskHandle_t network;
static volatile uint32_t net_alive;

void EXTI9_5_IRQHandler(void)
{
    if (EXTI->PR & EXTI_PR_PR7) {
        EXTI->PR = EXTI_PR_PR7;
        BaseType_t wake = pdFALSE;
        vTaskNotifyGiveFromISR(network, &wake);
        portYIELD_FROM_ISR(wake);
    }
}

Status exchange(Request req)
{
    Status st;
    if (xQueueSend(commands, &req, 0) != pdPASS ||
        xQueueReceive(answers, &st, pdMS_TO_TICKS(20)) != pdPASS) board_panic();
    return st;
}

static void switch_task(void *ctx)
{
    (void)ctx;
    Selector s = {0};
    board_off();
    uint32_t last_feed = 0;
    for (;;) {
        Request request = { .op=QUERY };
        TickType_t wait = s.current.state == BUSY ? 1 : pdMS_TO_TICKS(10);
        bool received = xQueueReceive(commands, &request, wait) == pdPASS;
        Status st = advance(&s, request);
        if (received && xQueueSend(answers, &st, 0) != pdPASS) board_panic();
        uint32_t now = board_ms();
        if (now - net_alive >= 250U) {
            board_panic();
        }
        if (now - last_feed >= 100U) {
            board_feed();
            last_feed = now;
        }
    }
}

static void network_task(void *ctx)
{
    (void)ctx;
    const uint8_t ip[4] = {192,168,8,180};
    uint8_t mac[6], rx[128];
    board_mac(mac);
    board_net_irq_enable();
    Session s = {0};
    bool connected = false;
    for (;;) {
        net_alive = board_ms();
        board_start_net();
        vTaskDelay(pdMS_TO_TICKS(5));
        board_finish_reset();
        vTaskDelay(pdMS_TO_TICKS(100));
        if (!net_init(ip, mac, 5500)) continue;
        for (;;) {
            net_alive = board_ms();
            int state = net_poll();
            if (state <= 0) {
                if (connected) exchange((Request){ .op=NEW_SESSION });
                connected = false;
                if (state < 0) break;
            } else {
                if (!connected) session_open(&s);
                connected = true;
                int n = net_recv(rx, sizeof rx);
                if (n < 0 || !session_feed(&s, rx, (unsigned)n) || !session_flush(&s)) {
                    exchange((Request){ .op=NEW_SESSION });
                    connected = false;
                    net_drop();
                }
            }
            ulTaskNotifyTake(pdTRUE, connected && s.waiting ? 1 : pdMS_TO_TICKS(5));
        }
    }
}

int main(void)
{
    board_init();
    commands = xQueueCreateStatic(1, sizeof(Request), command_data, &command_queue);
    answers = xQueueCreateStatic(1, sizeof(Status), answer_data, &answer_queue);
    network = xTaskCreateStatic(network_task, "Network", 768, NULL, 2, network_stack, &network_tcb);
    TaskHandle_t sw = xTaskCreateStatic(switch_task, "Switch", 384, NULL, 3, switch_stack, &switch_tcb);
    configASSERT(commands && answers && network && sw);
    vTaskStartScheduler();
    board_panic();
}
