/*
 * Copyright (c) 2001-2004 Swedish Institute of Computer Science.
 * All rights reserved.
 *
 * This file is part of the lwIP TCP/IP stack.
 */
#ifndef __TCP_ECHOSERVER_H__
#define __TCP_ECHOSERVER_H__

void tcp_echoserver_init(void);
void tcp_echoserver_spi_stream_poll(void);
void tcp_echoserver_tim7_isr(void);
void w2_timer_tick(void);   /* TIM6 1ms: 锁存位 -> ch_fifo, 由 TIM6_DAC_IRQHandler 调用 */

#endif /* __TCP_ECHOSERVER */
