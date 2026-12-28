## Aurora 12.3.8270
- 1574mhz gpu was added to mariko
- 64 LUT emc was added (33mhz! step mode)
- The dvb table still uses 32 lut
- Timings were significantly improved for erista and mariko
- Mariko timings should now be proper up to 3500mhz (although 3400mhz is likely the limit)
- Erista timings were significantly improved and are now essentially almost perfect
- I could not get 2133RL working, I tried for hours and it simply did not work
- For that reason, only up to 1866L is available on erista
- however the new 1866RL should still be orders of magnitudes better than the old 2133RL
- Marikos default vddq was raised from 600 to 640
- Pcv uart logging was added for debugging
## Status-Monitor-Overlay 1.7.8
- 新增: sysclk rgltr 电压读数支持
## sys-clk 3.6.0
- 移除: cpu vmin
- 新增: rgltr 电压读数
- 新增: GPU 1574 支持
## WIZBOX 3.0.8
- 优化: 调整部分菜单项名称
- 修复: 合集取消收藏现在在退出后能正确刷新列表
## Arcane 4.1.7
- 新增: 触控开关设置, 可在 WIZBOX 系统后台菜单设置
