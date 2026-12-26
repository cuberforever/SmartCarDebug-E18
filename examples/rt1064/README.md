# RT1064 示例

可直接构建的示例位于 [E18 工程](../../E18/README.md)。查看[应用入口](../../E18/user/src/main.c)和[板级端口](../../E18/code/port/rt1064/README.md)。示例共用正式源码，不需要再生成覆盖工程。

默认提供 `imu_gyro_dps`、`imu_q` 和欧拉角的模拟值。设置 `E18_DEMO_IMU=0` 可切回原有 FFT/FIR 演示。两套 CMSIS 配置均会重新生成构建身份和 LOG 目录，操作见 [RT1064 附录](../../docs/porting/rt1064.txt)。应用触发默认关闭。
