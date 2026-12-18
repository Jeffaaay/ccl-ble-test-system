#pragma once
#define HAL_GPIO_MODULE_ENABLED
#define HAL_RCC_MODULE_ENABLED
#define HAL_MODULE_ENABLED
#define HSI_VALUE 8000000U
#define HSE_VALUE 8000000U
#define assert_param(x) ((void)0)
#include "stm32f1xx_hal_gpio.h"
#include "stm32f1xx_hal_rcc.h"
