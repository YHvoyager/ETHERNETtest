/**
 * @file oled.c
 * @brief 波特律动OLED驱动(SSD1306)
 * @anchor 波特律动(keysking 博哥在学习)
 * @version 1.0
 * @date 2023-08-19
 * @license MIT License
 *
 * @attention
 * 本驱动库针对波特律动·keysking的STM32教程学习套件进行开发
 * 在其他平台或驱动芯片上使用可能需要进行移植
 *
 * @note
 * 使用流程:
 * 1. STM32初始化IIC完成后调用OLED_Init()初始化OLED. 注意STM32启动比OLED上电快, 可等待20ms再初始化OLED
 * 2. 调用OLED_NewFrame()开始绘制新的一帧
 * 3. 调用OLED_DrawXXX()系列函数绘制图形到显存 调用OLED_Printxxx()系列函数绘制文本到显存
 * 4. 调用OLED_ShowFrame()将显存内容显示到OLED
 *
 * @note
 * 为保证中文显示正常 请将编译器的字符集设置为UTF-8
 *
 */
#include "oled.h"
#include "i2c.h"        /* MX_I2C2_Init()：I2C 死锁恢复要用到 */
#include <math.h>
#include <stdlib.h>

/* ===========================================================================
 * 【移植点】I2C 句柄: 本驱动固定使用 I2C1, 也就是 hi2c1
 *
 * 为什么这里自己写一句 extern, 而不 #include "i2c.h"?
 *
 *   - 情况A: CubeMX 勾选了"为每个外设生成 .c/.h", 工程里就有 i2c.c / i2c.h,
 *            hi2c1 的定义在 i2c.c, 声明在 i2c.h;
 *   - 情况B: 没勾选, 工程里根本没有 i2c.c / i2c.h, hi2c1 的定义直接写在 main.c 里,
 *            这时候 #include "i2c.h" 会直接报
 *            fatal error: i2c.h: No such file or directory
 *
 * extern 只是"声明"(告诉编译器这个变量在别处定义), 不是再定义一次,
 * 所以情况A、情况B 里写这一句都不会冲突 —— 拷到任何新建工程都能直接编译。
 * =========================================================================== */
/* ===========================================================================
 * 【本工程移植改动】I2C → 8080 并行口
 *
 * 原来这个驱动走 I2C2（PH4=SCL / PH5=SDA，器件地址 0x78）。现在板上插的是
 * 正点原子的 8080 并口 OLED 模块（7/16 针排座），13 根线全部是 GPIO：
 *
 *   控制线（推挽输出，空闲电平高）
 *     PA15 = RST   复位，低电平有效
 *     PB3  = RD    读选通，本驱动只写不读，恒高
 *     PB4  = RS    0 = 命令 / 1 = 数据
 *     PB7  = CS    片选，低电平有效
 *     PH8  = WR    写选通，下降沿写入，脉宽 ≥ 50ns
 *
 *   数据线 D0..D7
 *     PC6  PC7  PC8  PC9  PC11  PD3  PB8  PB9
 *
 * 关键点：传输层被压缩成一个 OLED_Send()，它收到的仍然是「控制字节 + 负载」，
 * 控制字节 0x00 = 后面全是命令、0x40 = 后面全是显存数据 —— 这正是 I2C 版
 * SSD1306 的协议格式。所以 OLED_Init / OLED_SendCmd / 刷屏状态机 / 所有绘图
 * 函数一行都不用改，只换最底下的字节输出方式。
 *
 * ⚠ I2C2 仍然保留：PCF8574（0x20，管 ETH_RESET）还在那条总线上，
 *   MX_I2C2_Init() 和 OLED_I2C_Recover() 都还有用。
 * ========================================================================= */

#define OLED_CTRL_CMD   0x00U
#define OLED_CTRL_DATA  0x40U

/* 控制线一律用 BSRR 直接写：8080 是逐字节打时序，HAL_GPIO_WritePin 的函数调用
 * 开销在这里会被放大 1000 倍。BSRR 是原子操作，低 16 位置位、高 16 位清零。 */
#define OLED_CS_HIGH()   do { GPIOB->BSRR = (1U << 7);          } while (0)
#define OLED_CS_LOW()    do { GPIOB->BSRR = (1U << 7)  << 16;   } while (0)
#define OLED_RS_HIGH()   do { GPIOB->BSRR = (1U << 4);          } while (0)
#define OLED_RS_LOW()    do { GPIOB->BSRR = (1U << 4)  << 16;   } while (0)
#define OLED_WR_HIGH()   do { GPIOH->BSRR = (1U << 8);          } while (0)
#define OLED_WR_LOW()    do { GPIOH->BSRR = (1U << 8)  << 16;   } while (0)
#define OLED_RST_HIGH()  do { GPIOA->BSRR = (1U << 15);         } while (0)
#define OLED_RST_LOW()   do { GPIOA->BSRR = (1U << 15) << 16;   } while (0)

/* WR 脉宽延时：180MHz 下这 30 次空转约 0.3~0.5µs，远大于 SSD1306 要求的
 * 50ns；整帧 1064 字节累计约 1ms，可以接受。 */
static inline void OLED_BusDelay(void)
{
  for (volatile uint32_t i = 0U; i < 30U; i++)
  {
    __NOP();
  }
}

/**
 * @brief 把 8 位数据摆到并口数据总线上
 * @note  BSRR 原子置位/清零，不需要读-改-写 ODR，也不会打断别的引脚
 */
static inline void OLED_DataOut(uint8_t dat)
{
  const uint32_t lowMask  = 0x0FU << 6;   /* PC6..PC9 = D0..D3 */
  const uint32_t highMask = 0x03U << 8;   /* PB8,PB9  = D6,D7  */

  uint32_t low  = (uint32_t)(dat & 0x0FU) << 6;
  uint32_t high = (uint32_t)((dat >> 6) & 0x03U) << 8;

  uint32_t setC = low;
  uint32_t rstC = lowMask & ~low;
  uint32_t setB = high;
  uint32_t rstB = highMask & ~high;
  uint32_t setD = 0U;
  uint32_t rstD = 0U;

  if ((dat & 0x10U) != 0U) { setC |= (1U << 11); } else { rstC |= (1U << 11); }  /* D4 -> PC11 */
  if ((dat & 0x20U) != 0U) { setD |= (1U << 3);  } else { rstD |= (1U << 3);  }  /* D5 -> PD3  */

  GPIOC->BSRR = setC | (rstC << 16);
  GPIOB->BSRR = setB | (rstB << 16);
  GPIOD->BSRR = setD | (rstD << 16);
}

/**
 * @brief 往 8080 口写一个字节
 * @param dat    数据
 * @param isData 1 = 显存数据（RS=1），0 = 命令（RS=0）
 */
static inline void OLED_WriteByte(uint8_t dat, uint8_t isData)
{
  OLED_DataOut(dat);
  if (isData != 0U) { OLED_RS_HIGH(); } else { OLED_RS_LOW(); }
  OLED_CS_LOW();
  OLED_WR_LOW();
  OLED_BusDelay();
  OLED_WR_HIGH();
  OLED_CS_HIGH();
}

/**
 * @brief 配置 8080 并口用到的 13 根 GPIO，并让总线进入空闲态
 * @note  照抄正点原子例程的电平：CS/RD/WR/RS 全高，RST 由调用者打脉冲
 */
static void OLED_ParallelGpioInit(void)
{
  GPIO_InitTypeDef gpio = {0};

  __HAL_RCC_GPIOA_CLK_ENABLE();
  __HAL_RCC_GPIOB_CLK_ENABLE();
  __HAL_RCC_GPIOC_CLK_ENABLE();
  __HAL_RCC_GPIOD_CLK_ENABLE();
  __HAL_RCC_GPIOH_CLK_ENABLE();

  gpio.Mode  = GPIO_MODE_OUTPUT_PP;
  gpio.Pull  = GPIO_NOPULL;
  gpio.Speed = GPIO_SPEED_FREQ_VERY_HIGH;

  gpio.Pin = GPIO_PIN_15;                                                   /* RST  */
  HAL_GPIO_Init(GPIOA, &gpio);
  gpio.Pin = GPIO_PIN_3 | GPIO_PIN_4 | GPIO_PIN_7 | GPIO_PIN_8 | GPIO_PIN_9; /* RD RS CS D6 D7 */
  HAL_GPIO_Init(GPIOB, &gpio);
  gpio.Pin = GPIO_PIN_6 | GPIO_PIN_7 | GPIO_PIN_8 | GPIO_PIN_9 | GPIO_PIN_11; /* D0..D3 D4 */
  HAL_GPIO_Init(GPIOC, &gpio);
  gpio.Pin = GPIO_PIN_3;                                                    /* D5   */
  HAL_GPIO_Init(GPIOD, &gpio);
  gpio.Pin = GPIO_PIN_8;                                                    /* WR   */
  HAL_GPIO_Init(GPIOH, &gpio);

  OLED_CS_HIGH();
  OLED_RS_HIGH();
  OLED_WR_HIGH();
  HAL_GPIO_WritePin(GPIOB, GPIO_PIN_3, GPIO_PIN_SET);   /* RD 恒高（只写不读） */
  OLED_RST_HIGH();
}

// OLED参数
#define OLED_PAGE 8            // OLED页数
#define OLED_ROW 8 * OLED_PAGE // OLED行数
#define OLED_COLUMN 128        // OLED列数

// 显存
uint8_t OLED_GRAM[OLED_PAGE][OLED_COLUMN];

/* ===========================================================================
 * 【本工程新增】非阻塞刷屏的状态
 *
 * 原版 OLED_ShowFrame() 是一口气同步发 8 页（约 92ms），把主循环里的 lwIP
 * 饿死。这里把它拆成"每调一次推进一页"的状态机，由 main() 的 while(1) 驱动。
 *
 * 注意 s_flush_buf 只有 129 字节，**不是** 8 页共用的整屏缓冲：
 * 每页发送前从 OLED_GRAM 现拷一份，所以显存可以在传输途中被安全改写
 * （用整屏缓冲的话，中途 NewFrame + 绘制会把正在发的数据改掉）。
 * =========================================================================== */
static uint8_t  s_flush_buf[OLED_COLUMN + 1];
static uint8_t  s_flush_active  = 0U;   /* 1 = 后台正在刷屏 */
static uint8_t  s_flush_page    = 0U;
/* 【语义已变】被中途打断、改为"从头重刷"的帧数。
 * 不再是"被丢掉的帧"——那些帧的内容仍在 OLED_GRAM 里，只是从头又刷了一遍。
 * 这个计数现在只用来观察"发送速率是否超过刷屏速率"，不表示画面丢了内容。 */
static uint32_t s_flush_dropped = 0U;

// ========================== 底层通信函数 ==========================

/* 【本工程改动】把 HAL_MAX_DELAY 换成有限超时 + 失败后总线恢复
 *
 * 为什么必须改：
 *   原版这里是 HAL_MAX_DELAY（无限等待）。I2C2 上挂着**两个**从机 ——
 *   SSD1306（OLED，0x78）和 PCF8574（0x20，管 ETH_RESET）。复位/上电时
 *   SSD1306 可能正处于"发 ACK"的中途，复位后把 SDA 钳在低电平不放；
 *   这时 HAL_I2C_Master_Transmit(HAL_MAX_DELAY) 会**永远等不到**总线空闲。
 *
 *   后果不是"刷屏慢"，而是**主循环彻底卡死**：OLED_FlushPoll() 在
 *   main() 的 while(1) 里，它一卡，MX_LWIP_Process() 就再也跑不到 ——
 *   板子在网络上"看起来活着"（lwIP 的收发由中断驱动），但除了 ping
 *   什么都不应，屏幕定格。实测现象就是"上电能动，复位后不动"。
 *
 * 恢复办法（标准 I2C 总线解锁流程）：
 *   1. 反初始化 I2C2，把 SCL/SDA 释放回 GPIO，总线不再被外设驱动；
 *   2. 手动打 9 个 SCL 脉冲 —— 从机（SSD1306）看到时钟就会把剩下的
 *      数据位/ACK 位吐完，然后释放 SDA；
 *   3. 发一个 STOP 条件，把总线状态机复位；
 *   4. 重新 MX_I2C2_Init() 拿回外设。
 * ========================================================================= */
void OLED_I2C_Recover(void)
{
  GPIO_InitTypeDef gpio = {0};
  uint8_t i;

  HAL_I2C_DeInit(&hi2c2);

  /* SCL=PH4, SDA=PH5，开漏 + 内部上拉（模块上通常还有 4.7k 外部上拉） */
  __HAL_RCC_GPIOH_CLK_ENABLE();
  gpio.Pin   = GPIO_PIN_4 | GPIO_PIN_5;
  gpio.Mode  = GPIO_MODE_OUTPUT_OD;
  gpio.Pull  = GPIO_PULLUP;
  gpio.Speed = GPIO_SPEED_FREQ_VERY_HIGH;
  HAL_GPIO_Init(GPIOH, &gpio);
  HAL_GPIO_WritePin(GPIOH, GPIO_PIN_4 | GPIO_PIN_5, GPIO_PIN_SET);
  HAL_Delay(1);

  /* 9 个时钟脉冲：足够把一个卡在半途的字节（8 位数据 + 1 位 ACK）走完 */
  for (i = 0U; i < 9U; i++)
  {
    HAL_GPIO_WritePin(GPIOH, GPIO_PIN_4, GPIO_PIN_RESET);
    HAL_Delay(1);
    HAL_GPIO_WritePin(GPIOH, GPIO_PIN_4, GPIO_PIN_SET);
    HAL_Delay(1);
  }

  /* STOP 条件：SDA 在 SCL 为高时由低变高 */
  HAL_GPIO_WritePin(GPIOH, GPIO_PIN_5, GPIO_PIN_RESET);
  HAL_Delay(1);
  HAL_GPIO_WritePin(GPIOH, GPIO_PIN_4, GPIO_PIN_SET);
  HAL_Delay(1);
  HAL_GPIO_WritePin(GPIOH, GPIO_PIN_5, GPIO_PIN_SET);
  HAL_Delay(1);

  /* 把引脚交还给 I2C2 */
  MX_I2C2_Init();
}

/**
 * @brief 向OLED发送一笔数据（8080 并口版）
 * @param data 长度 ≥ 2：data[0] 是控制字节（0x00=命令 / 0x40=显存数据），
 *             data[1..len-1] 是要写进 SSD1306 的内容
 * @note  并口没有应答、没有超时、不会死锁，所以不像 I2C 版那样需要
 *        OLED_I2C_Recover() 兜底；整帧 1064 字节约 1ms，同步发完即可。
 */
void OLED_Send(uint8_t *data, uint8_t len)
{
  uint8_t isData;
  uint8_t i;

  if ((data == NULL) || (len < 2U))
  {
    return;
  }

  isData = (data[0] == OLED_CTRL_DATA) ? 1U : 0U;

  for (i = 1U; i < len; i++)
  {
    OLED_WriteByte(data[i], isData);
  }
}

/**
 * @brief 向OLED发送指令
 */
void OLED_SendCmd(uint8_t cmd)
{
  static uint8_t sendBuffer[2] = {0};
  sendBuffer[1] = cmd;
  OLED_Send(sendBuffer, 2);
}

// ========================== OLED驱动函数 ==========================

/**
 * @brief 初始化OLED (SSD1306)
 * @note 此函数是移植本驱动时的重要函数 将本驱动库移植到其他驱动芯片时应根据实际情况修改此函数
 */
void OLED_Init()
{
  /* 【8080 并口改动】先把 13 根线配成推挽输出，再打一个硬件复位脉冲。
   * 正点原子例程要求 RST 低 ≥ 100ms 后拉高，模块内部电荷泵才会重新就绪。
   * 注意：cubeMX 里没配这 13 个脚也照样能亮，因为这里全配了一遍。 */
  OLED_ParallelGpioInit();

  OLED_RST_LOW();
  HAL_Delay(100);
  OLED_RST_HIGH();
  HAL_Delay(100);

  OLED_SendCmd(0xAE); /*关闭显示 display off*/

  OLED_SendCmd(0x20);
  OLED_SendCmd(0x10);

  OLED_SendCmd(0xB0);

  OLED_SendCmd(0xC8);

  OLED_SendCmd(0x00);
  OLED_SendCmd(0x10);

  OLED_SendCmd(0x40);

  OLED_SendCmd(0x81);

  OLED_SendCmd(0xDF);
  OLED_SendCmd(0xA1);

  OLED_SendCmd(0xA6);
  OLED_SendCmd(0xA8);

  OLED_SendCmd(0x3F);

  OLED_SendCmd(0xA4);

  OLED_SendCmd(0xD3);
  OLED_SendCmd(0x00);

  OLED_SendCmd(0xD5);
  OLED_SendCmd(0xF0);

  OLED_SendCmd(0xD9);
  OLED_SendCmd(0x22);

  OLED_SendCmd(0xDA);
  OLED_SendCmd(0x12);

  OLED_SendCmd(0xDB);
  OLED_SendCmd(0x20);

  OLED_SendCmd(0x8D);
  OLED_SendCmd(0x14);

  /* 【本工程改动】原版这里是 OLED_ShowFrame()。但本工程的 OLED_ShowFrame()
   * 已经改成异步：只发第一页的换页命令就返回，剩下 7 页要等主循环里的
   * OLED_FlushPoll() 来推。开机时 main() 还没进主循环，这里若用异步版，
   * 屏上就只有第一页有内容 —— 而且 s_flush_active 会一直挂着，导致紧接着
   * 的主循环第一次 OLED_ShowFrame() 被当成"上一帧没发完"直接丢掉。
   * 初始化阶段必须发完再往下走，所以用阻塞版。 */
  OLED_NewFrame();
  OLED_ShowFrameBlocking();

  OLED_SendCmd(0xAF); /*开启显示 display ON*/
}

/**
 * @brief 开启OLED显示
 */
void OLED_DisPlay_On()
{
  OLED_SendCmd(0x8D); // 电荷泵使能
  OLED_SendCmd(0x14); // 开启电荷泵
  OLED_SendCmd(0xAF); // 点亮屏幕
}

/**
 * @brief 关闭OLED显示
 */
void OLED_DisPlay_Off()
{
  OLED_SendCmd(0x8D); // 电荷泵使能
  OLED_SendCmd(0x10); // 关闭电荷泵
  OLED_SendCmd(0xAE); // 关闭屏幕
}

/**
 * @brief 设置颜色模式 黑底白字或白底黑字
 * @param ColorMode 颜色模式COLOR_NORMAL/COLOR_REVERSED
 * @note 此函数直接设置屏幕的颜色模式
 */
void OLED_SetColorMode(OLED_ColorMode mode)
{
  if (mode == OLED_COLOR_NORMAL)
  {
    OLED_SendCmd(0xA6); // 正常显示
  }
  if (mode == OLED_COLOR_REVERSED)
  {
    OLED_SendCmd(0xA7); // 反色显示
  }
}

// ========================== 显存操作函数 ==========================

/**
 * @brief 清空显存 绘制新的一帧
 */
void OLED_NewFrame()
{
  memset(OLED_GRAM, 0, sizeof(OLED_GRAM));
}

/**
 * @brief 将当前显存显示到屏幕上
 * @note 此函数是移植本驱动时的重要函数 将本驱动库移植到其他驱动芯片时应根据实际情况修改此函数
 * @note 【本工程改动】原版这里是**同步**发送，8 页 × 129 字节 @100kHz 要
 *       约 92ms，期间主循环完全停摆（lwIP 收不到包、心跳间隔抖到 1100ms+）。
 *       现在拆成两步，本函数只把 8 页排成一条链交给后台传输，**立即返回**。
 *       实际发送由 OLED_FlushPoll() 在 main() 主循环里推进。
 *       要恢复原版行为（阻塞发完）就调 OLED_ShowFrameBlocking()。
 */
void OLED_ShowFrame()
{
  /* 【本工程改动】"忙"时不再丢弃新帧，而是**从头重刷**。
   *
   * 原来是"s_flush_active 为真就 s_flush_dropped++ 然后 return"。这个策略
   * 有个隐蔽的致命伤：调用方（framebuf.c 的 fb_show()）是**先 memcpy 好
   * OLED_GRAM，再调本函数**的。所以被丢弃的不是"新一帧"，而是"正在刷的
   * 那一帧的后半截"—— 屏幕会定格成"上一帧的前几页 + 新帧的后几页"的
   * 撕裂画面，而且永远落后半帧。
   *
   * 重刷的代价只是那一页可能重复发一次（一页 129 字节 @400kHz 约 3ms），
   * 却保证了屏幕上看到的永远是**某一帧的完整内容**。
   *
   * ⚠ 注意这里不重置 s_flush_page 也没关系 —— 下面重新从 0 开始排，
   *   重复发出的页只是被同一份新数据覆盖，不会画错。 */
  if (s_flush_active != 0U)
  {
    s_flush_dropped++;
  }

  s_flush_page   = 0U;
  s_flush_active = 1U;


  /* 立刻发第一页 —— 这样调用者返回时总线上已经有数据在动，
   * 不需要等第一次 OLED_FlushPoll()。 */
  {
    static uint8_t pageCmd[4] = {0x00, 0xB0, 0x00, 0x10};
    pageCmd[1] = (uint8_t)(0xB0 + 0);
    OLED_Send(pageCmd, 4);
  }
}

/**
 * @brief 推进 OLED 后台刷屏状态机（**非阻塞**，放主循环里反复调）
 * @note  状态机：第 N 页 换页命令(带内嵌延时) -> 第 N 页数据 -> 第 N+1 页 ...
 *        每调一次只推进一小步，最长阻塞约 2.8ms（129 字节 @100kHz）。
 * @return 1 = 正在传输中；0 = 空闲
 */
uint8_t OLED_FlushPoll(void)
{
  uint8_t page;

  if (s_flush_active == 0U)
  {
    return 0U;
  }

  /* 【8080 并口版】一次调用把剩下的页全部发完就返回。
   *
   * 为什么不再"一次一页"？I2C 版那么做是因为一页要 2.8ms，8 页 22ms 会把
   * lwIP 饿死，只能切成小步让主循环有机会收包。而现在整帧 1064 字节走
   * 并口只要约 1ms —— 比主循环转一圈（约 10ms）还短，拆开反而把一帧拖成
   * 8 圈 × 10ms = 80ms，帧率被主循环节奏卡在 12fps。
   *
   * 所以这里整帧发完，帧率上限回到"主循环多久转一圈"，实测能到 20fps 以上，
   * 而且不会出现"上帧前几页 + 新帧后几页"的撕裂。 */
  for (page = s_flush_page; page < OLED_PAGE; page++)
  {
    static uint8_t pageCmd[4] = {0x00, 0xB0, 0x00, 0x10};
    pageCmd[1] = (uint8_t)(0xB0 + page);
    OLED_Send(pageCmd, 4);

    s_flush_buf[0] = OLED_CTRL_DATA;
    memcpy(s_flush_buf + 1, OLED_GRAM[page], OLED_COLUMN);
    OLED_Send(s_flush_buf, OLED_COLUMN + 1);
  }

  s_flush_page   = 0U;
  s_flush_active = 0U;
  return 0U;
}

/**
 * @brief 阻塞式刷屏（原版行为，整屏一次发完）
 * @note  只在必须"发完再往下走"的场合用：开机画面、OLED INIT。
 *        平时不要用 —— 它会让 lwIP 停摆约 92ms。
 */
void OLED_ShowFrameBlocking(void)
{
  static uint8_t sendBuffer[OLED_COLUMN + 1];
  sendBuffer[0] = 0x40;
  for (uint8_t i = 0; i < OLED_PAGE; i++)
  {
    OLED_SendCmd(0xB0 + i); // 设置页地址
    OLED_SendCmd(0x00);     // 设置列地址低4位
    OLED_SendCmd(0x10);     // 设置列地址高4位
    memcpy(sendBuffer + 1, OLED_GRAM[i], OLED_COLUMN);
    OLED_Send(sendBuffer, OLED_COLUMN + 1);
  }
}

/**
 * @brief 上一帧是否还在后台发送中
 */
uint8_t OLED_FlushBusy(void)
{
  return s_flush_active;
}

/**
 * @brief 因上一帧未发完而被丢弃的帧数（调优/排查用）
 */
uint32_t OLED_FlushDropped(void)
{
  uint32_t n = s_flush_dropped;
  s_flush_dropped = 0U;
  return n;
}

/**
 * @brief 设置一个像素点
 * @param x 横坐标
 * @param y 纵坐标
 * @param color 颜色
 */
void OLED_SetPixel(uint8_t x, uint8_t y, OLED_ColorMode color)
{
  if (x >= OLED_COLUMN || y >= OLED_ROW)
    return;
  if (!color)
  {
    OLED_GRAM[y / 8][x] |= 1 << (y % 8);
  }
  else
  {
    OLED_GRAM[y / 8][x] &= ~(1 << (y % 8));
  }
}

/**
 * @brief 设置显存中一字节数据的某几位
 * @param page 页地址
 * @param column 列地址
 * @param data 数据
 * @param start 起始位
 * @param end 结束位
 * @param color 颜色
 * @note 此函数将显存中的某一字节的第start位到第end位设置为与data相同
 * @note start和end的范围为0-7, start必须小于等于end
 * @note 此函数与OLED_SetByte_Fine的区别在于此函数只能设置显存中的某一真实字节
 */
void OLED_SetByte_Fine(uint8_t page, uint8_t column, uint8_t data, uint8_t start, uint8_t end, OLED_ColorMode color)
{
  static uint8_t temp;
  if (page >= OLED_PAGE || column >= OLED_COLUMN)
    return;
  if (color)
    data = ~data;

  temp = data | (0xff << (end + 1)) | (0xff >> (8 - start));
  OLED_GRAM[page][column] &= temp;
  temp = data & ~(0xff << (end + 1)) & ~(0xff >> (8 - start));
  OLED_GRAM[page][column] |= temp;
  // 使用OLED_SetPixel实现
  // for (uint8_t i = start; i <= end; i++) {
  //   OLED_SetPixel(column, page * 8 + i, !((data >> i) & 0x01));
  // }
}

/**
 * @brief 设置显存中的一字节数据
 * @param page 页地址
 * @param column 列地址
 * @param data 数据
 * @param color 颜色
 * @note 此函数将显存中的某一字节设置为data的值
 */
void OLED_SetByte(uint8_t page, uint8_t column, uint8_t data, OLED_ColorMode color)
{
  if (page >= OLED_PAGE || column >= OLED_COLUMN)
    return;
  if (color)
    data = ~data;
  OLED_GRAM[page][column] = data;
}

/**
 * @brief 设置显存中的一字节数据的某几位
 * @param x 横坐标
 * @param y 纵坐标
 * @param data 数据
 * @param len 位数
 * @param color 颜色
 * @note 此函数将显存中从(x,y)开始向下数len位设置为与data相同
 * @note len的范围为1-8
 * @note 此函数与OLED_SetByte_Fine的区别在于此函数的横坐标和纵坐标是以像素为单位的, 可能出现跨两个真实字节的情况(跨页)
 */
void OLED_SetBits_Fine(uint8_t x, uint8_t y, uint8_t data, uint8_t len, OLED_ColorMode color)
{
  uint8_t page = y / 8;
  uint8_t bit = y % 8;
  if (bit + len > 8)
  {
    OLED_SetByte_Fine(page, x, data << bit, bit, 7, color);
    OLED_SetByte_Fine(page + 1, x, data >> (8 - bit), 0, len + bit - 1 - 8, color);
  }
  else
  {
    OLED_SetByte_Fine(page, x, data << bit, bit, bit + len - 1, color);
  }
  // 使用OLED_SetPixel实现
  // for (uint8_t i = 0; i < len; i++) {
  //   OLED_SetPixel(x, y + i, !((data >> i) & 0x01));
  // }
}

/**
 * @brief 设置显存中一字节长度的数据
 * @param x 横坐标
 * @param y 纵坐标
 * @param data 数据
 * @param color 颜色
 * @note 此函数将显存中从(x,y)开始向下数8位设置为与data相同
 * @note 此函数与OLED_SetByte的区别在于此函数的横坐标和纵坐标是以像素为单位的, 可能出现跨两个真实字节的情况(跨页)
 */
void OLED_SetBits(uint8_t x, uint8_t y, uint8_t data, OLED_ColorMode color)
{
  uint8_t page = y / 8;
  uint8_t bit = y % 8;
  OLED_SetByte_Fine(page, x, data << bit, bit, 7, color);
  if (bit)
  {
    OLED_SetByte_Fine(page + 1, x, data >> (8 - bit), 0, bit - 1, color);
  }
}

/**
 * @brief 设置一块显存区域
 * @param x 起始横坐标
 * @param y 起始纵坐标
 * @param data 数据的起始地址
 * @param w 宽度
 * @param h 高度
 * @param color 颜色
 * @note 此函数将显存中从(x,y)开始的w*h个像素设置为data中的数据
 * @note data的数据应该采用列行式排列
 */
void OLED_SetBlock(uint8_t x, uint8_t y, const uint8_t *data, uint8_t w, uint8_t h, OLED_ColorMode color)
{
  uint8_t fullRow = h / 8; // 完整的行数
  uint8_t partBit = h % 8; // 不完整的字节中的有效位数
  for (uint8_t i = 0; i < w; i++)
  {
    for (uint8_t j = 0; j < fullRow; j++)
    {
      OLED_SetBits(x + i, y + j * 8, data[i + j * w], color);
    }
  }
  if (partBit)
  {
    uint16_t fullNum = w * fullRow; // 完整的字节数
    for (uint8_t i = 0; i < w; i++)
    {
      OLED_SetBits_Fine(x + i, y + (fullRow * 8), data[fullNum + i], partBit, color);
    }
  }
  // 使用OLED_SetPixel实现
  // for (uint8_t i = 0; i < w; i++) {
  //   for (uint8_t j = 0; j < h; j++) {
  //     for (uint8_t k = 0; k < 8; k++) {
  //       if (j * 8 + k >= h) break; // 防止越界(不完整的字节
  //       OLED_SetPixel(x + i, y + j * 8 + k, !((data[i + j * w] >> k) & 0x01));
  //     }
  //   }
  // }
}

// ========================== 图形绘制函数 ==========================
/**
 * @brief 绘制一条线段
 * @param x1 起始点横坐标
 * @param y1 起始点纵坐标
 * @param x2 终止点横坐标
 * @param y2 终止点纵坐标
 * @param color 颜色
 * @note 此函数使用Bresenham算法绘制线段
 */
void OLED_DrawLine(uint8_t x1, uint8_t y1, uint8_t x2, uint8_t y2, OLED_ColorMode color)
{
  static uint8_t temp = 0;
  if (x1 == x2)
  {
    if (y1 > y2)
    {
      temp = y1;
      y1 = y2;
      y2 = temp;
    }
    for (uint8_t y = y1; y <= y2; y++)
    {
      OLED_SetPixel(x1, y, color);
    }
  }
  else if (y1 == y2)
  {
    if (x1 > x2)
    {
      temp = x1;
      x1 = x2;
      x2 = temp;
    }
    for (uint8_t x = x1; x <= x2; x++)
    {
      OLED_SetPixel(x, y1, color);
    }
  }
  else
  {
    // Bresenham直线算法
    int16_t dx = x2 - x1;
    int16_t dy = y2 - y1;
    int16_t ux = ((dx > 0) << 1) - 1;
    int16_t uy = ((dy > 0) << 1) - 1;
    int16_t x = x1, y = y1, eps = 0;
    dx = abs(dx);
    dy = abs(dy);
    if (dx > dy)
    {
      for (x = x1; x != x2; x += ux)
      {
        OLED_SetPixel(x, y, color);
        eps += dy;
        if ((eps << 1) >= dx)
        {
          y += uy;
          eps -= dx;
        }
      }
    }
    else
    {
      for (y = y1; y != y2; y += uy)
      {
        OLED_SetPixel(x, y, color);
        eps += dx;
        if ((eps << 1) >= dy)
        {
          x += ux;
          eps -= dy;
        }
      }
    }
  }
}

/**
 * @brief 绘制一个矩形
 * @param x 起始点横坐标
 * @param y 起始点纵坐标
 * @param w 矩形宽度
 * @param h 矩形高度
 * @param color 颜色
 */
void OLED_DrawRectangle(uint8_t x, uint8_t y, uint8_t w, uint8_t h, OLED_ColorMode color)
{
  OLED_DrawLine(x, y, x + w, y, color);
  OLED_DrawLine(x, y + h, x + w, y + h, color);
  OLED_DrawLine(x, y, x, y + h, color);
  OLED_DrawLine(x + w, y, x + w, y + h, color);
}

/**
 * @brief 绘制一个填充矩形
 * @param x 起始点横坐标
 * @param y 起始点纵坐标
 * @param w 矩形宽度
 * @param h 矩形高度
 * @param color 颜色
 */
void OLED_DrawFilledRectangle(uint8_t x, uint8_t y, uint8_t w, uint8_t h, OLED_ColorMode color)
{
  for (uint8_t i = 0; i < h; i++)
  {
    OLED_DrawLine(x, y + i, x + w, y + i, color);
  }
}

/**
 * @brief 绘制一个三角形
 * @param x1 第一个点横坐标
 * @param y1 第一个点纵坐标
 * @param x2 第二个点横坐标
 * @param y2 第二个点纵坐标
 * @param x3 第三个点横坐标
 * @param y3 第三个点纵坐标
 * @param color 颜色
 */
void OLED_DrawTriangle(uint8_t x1, uint8_t y1, uint8_t x2, uint8_t y2, uint8_t x3, uint8_t y3, OLED_ColorMode color)
{
  OLED_DrawLine(x1, y1, x2, y2, color);
  OLED_DrawLine(x2, y2, x3, y3, color);
  OLED_DrawLine(x3, y3, x1, y1, color);
}

/**
 * @brief 绘制一个填充三角形
 * @param x1 第一个点横坐标
 * @param y1 第一个点纵坐标
 * @param x2 第二个点横坐标
 * @param y2 第二个点纵坐标
 * @param x3 第三个点横坐标
 * @param y3 第三个点纵坐标
 * @param color 颜色
 */
void OLED_DrawFilledTriangle(uint8_t x1, uint8_t y1, uint8_t x2, uint8_t y2, uint8_t x3, uint8_t y3, OLED_ColorMode color)
{
  uint8_t a = 0, b = 0, y = 0, last = 0;
  if (y1 > y2)
  {
    a = y2;
    b = y1;
  }
  else
  {
    a = y1;
    b = y2;
  }
  y = a;
  for (; y <= b; y++)
  {
    if (y <= y3)
    {
      OLED_DrawLine(x1 + (y - y1) * (x2 - x1) / (y2 - y1), y, x1 + (y - y1) * (x3 - x1) / (y3 - y1), y, color);
    }
    else
    {
      last = y - 1;
      break;
    }
  }
  for (; y <= b; y++)
  {
    OLED_DrawLine(x2 + (y - y2) * (x3 - x2) / (y3 - y2), y, x1 + (y - last) * (x3 - x1) / (y3 - last), y, color);
  }
}

/**
 * @brief 绘制一个圆
 * @param x 圆心横坐标
 * @param y 圆心纵坐标
 * @param r 圆半径
 * @param color 颜色
 * @note 此函数使用Bresenham算法绘制圆
 */
void OLED_DrawCircle(uint8_t x, uint8_t y, uint8_t r, OLED_ColorMode color)
{
  int16_t a = 0, b = r, di = 3 - (r << 1);
  while (a <= b)
  {
    OLED_SetPixel(x - b, y - a, color);
    OLED_SetPixel(x + b, y - a, color);
    OLED_SetPixel(x - a, y + b, color);
    OLED_SetPixel(x - b, y - a, color);
    OLED_SetPixel(x - a, y - b, color);
    OLED_SetPixel(x + b, y + a, color);
    OLED_SetPixel(x + a, y - b, color);
    OLED_SetPixel(x + a, y + b, color);
    OLED_SetPixel(x - b, y + a, color);
    a++;
    if (di < 0)
    {
      di += 4 * a + 6;
    }
    else
    {
      di += 10 + 4 * (a - b);
      b--;
    }
    OLED_SetPixel(x + a, y + b, color);
  }
}

/**
 * @brief 绘制一个填充圆
 * @param x 圆心横坐标
 * @param y 圆心纵坐标
 * @param r 圆半径
 * @param color 颜色
 * @note 此函数使用Bresenham算法绘制圆
 */
void OLED_DrawFilledCircle(uint8_t x, uint8_t y, uint8_t r, OLED_ColorMode color)
{
  int16_t a = 0, b = r, di = 3 - (r << 1);
  while (a <= b)
  {
    for (int16_t i = x - b; i <= x + b; i++)
    {
      OLED_SetPixel(i, y + a, color);
      OLED_SetPixel(i, y - a, color);
    }
    for (int16_t i = x - a; i <= x + a; i++)
    {
      OLED_SetPixel(i, y + b, color);
      OLED_SetPixel(i, y - b, color);
    }
    a++;
    if (di < 0)
    {
      di += 4 * a + 6;
    }
    else
    {
      di += 10 + 4 * (a - b);
      b--;
    }
  }
}

/**
 * @brief 绘制一个椭圆
 * @param x 椭圆中心横坐标
 * @param y 椭圆中心纵坐标
 * @param a 椭圆长轴
 * @param b 椭圆短轴
 */
void OLED_DrawEllipse(uint8_t x, uint8_t y, uint8_t a, uint8_t b, OLED_ColorMode color)
{
  int xpos = 0, ypos = b;
  int a2 = a * a, b2 = b * b;
  int d = b2 + a2 * (0.25 - b);
  while (a2 * ypos > b2 * xpos)
  {
    OLED_SetPixel(x + xpos, y + ypos, color);
    OLED_SetPixel(x - xpos, y + ypos, color);
    OLED_SetPixel(x + xpos, y - ypos, color);
    OLED_SetPixel(x - xpos, y - ypos, color);
    if (d < 0)
    {
      d = d + b2 * ((xpos << 1) + 3);
      xpos += 1;
    }
    else
    {
      d = d + b2 * ((xpos << 1) + 3) + a2 * (-(ypos << 1) + 2);
      xpos += 1, ypos -= 1;
    }
  }
  d = b2 * (xpos + 0.5) * (xpos + 0.5) + a2 * (ypos - 1) * (ypos - 1) - a2 * b2;
  while (ypos > 0)
  {
    OLED_SetPixel(x + xpos, y + ypos, color);
    OLED_SetPixel(x - xpos, y + ypos, color);
    OLED_SetPixel(x + xpos, y - ypos, color);
    OLED_SetPixel(x - xpos, y - ypos, color);
    if (d < 0)
    {
      d = d + b2 * ((xpos << 1) + 2) + a2 * (-(ypos << 1) + 3);
      xpos += 1, ypos -= 1;
    }
    else
    {
      d = d + a2 * (-(ypos << 1) + 3);
      ypos -= 1;
    }
  }
}

/**
 * @brief 绘制一张图片
 * @param x 起始点横坐标
 * @param y 起始点纵坐标
 * @param img 图片
 * @param color 颜色
 */
void OLED_DrawImage(uint8_t x, uint8_t y, const Image *img, OLED_ColorMode color)
{
  OLED_SetBlock(x, y, img->data, img->w, img->h, color);
}

// ================================ 文字绘制 ================================

/**
 * @brief 绘制一个ASCII字符
 * @param x 起始点横坐标
 * @param y 起始点纵坐标
 * @param ch 字符
 * @param font 字体
 * @param color 颜色
 */
void OLED_PrintASCIIChar(uint8_t x, uint8_t y, char ch, const ASCIIFont *font, OLED_ColorMode color)
{
  OLED_SetBlock(x, y, font->chars + (ch - ' ') * (((font->h + 7) / 8) * font->w), font->w, font->h, color);
}

/**
 * @brief 绘制一个ASCII字符串
 * @param x 起始点横坐标
 * @param y 起始点纵坐标
 * @param str 字符串
 * @param font 字体
 * @param color 颜色
 */
void OLED_PrintASCIIString(uint8_t x, uint8_t y, char *str, const ASCIIFont *font, OLED_ColorMode color)
{
  uint8_t x0 = x;
  while (*str)
  {
    OLED_PrintASCIIChar(x0, y, *str, font, color);
    x0 += font->w;
    str++;
  }
}

/**
 * @brief 获取UTF-8编码的字符长度
 */
uint8_t _OLED_GetUTF8Len(char *string)
{
  if ((string[0] & 0x80) == 0x00)
  {
    return 1;
  }
  else if ((string[0] & 0xE0) == 0xC0)
  {
    return 2;
  }
  else if ((string[0] & 0xF0) == 0xE0)
  {
    return 3;
  }
  else if ((string[0] & 0xF8) == 0xF0)
  {
    return 4;
  }
  return 0;
}

/**
 * @brief 绘制字符串
 * @param x 起始点横坐标
 * @param y 起始点纵坐标
 * @param str 字符串
 * @param font 字体
 * @param color 颜色
 *
 * @note 为保证字符串中的中文会被自动识别并绘制, 需:
 * 1. 编译器字符集设置为UTF-8
 * 2. 使用波特律动LED取模工具生成字模(https://led.baud-dance.com)
 */
/**
 * @brief 绘制字符串
 * @param x 起始点横坐标
 * @param y 起始点纵坐标
 * @param str 字符串
 * @param font 字体
 * @param color 颜色
 *
 * @note 为保证字符串中的中文会被自动识别并绘制, 需:
 * 1. 编译器字符集设置为UTF-8
 * 2. 使用波特律动LED取模工具生成字模(https://led.baud-dance.com)
 */
void OLED_PrintString(uint8_t x, uint8_t y, char *str, const Font *font, OLED_ColorMode color)
{
  uint16_t i = 0;                                       // 字符串索引
  uint8_t oneLen = (((font->h + 7) / 8) * font->w) + 4; // 一个字模占多少字节
  uint8_t found;                                        // 是否找到字模
  uint8_t utf8Len;                                      // UTF-8编码长度
  uint8_t *head;                                        // 字模头指针
  while (str[i])
  {
    found = 0;
    utf8Len = _OLED_GetUTF8Len(str + i);
    if (utf8Len == 0)
      break; // 有问题的UTF-8编码

    // 寻找字符  TODO 优化查找算法, 二分查找或者hash
    for (uint8_t j = 0; j < font->len; j++)
    {
      head = (uint8_t *)(font->chars) + (j * oneLen);
      if (memcmp(str + i, head, utf8Len) == 0)
      {
        OLED_SetBlock(x, y, head + 4, font->w, font->h, color);
        // 移动光标
        x += font->w;
        i += utf8Len;
        found = 1;
        break;
      }
    }

    // 若未找到字模,且为ASCII字符, 则缺省显示ASCII字符
    if (found == 0)
    {
      if (utf8Len == 1)
      {
        OLED_PrintASCIIChar(x, y, str[i], font->ascii, color);
        // 移动光标
        x += font->ascii->w;
        i += utf8Len;
      }
      else
      {
        OLED_PrintASCIIChar(x, y, ' ', font->ascii, color);
        x += font->ascii->w;
        i += utf8Len;
      }
    }
  }
}
