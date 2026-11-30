# Pixel Streaming 多实例并发测试

沿用 GPU 3 渲染、GPU 4 NVENC 编码。每个 UE 实例使用独立信令端口，接入一个本机 WebRTC 客户端实际解码 H.264。所有实例出首帧后，再开始计时。分辨率是 1280×720，UE 上限为 30 FPS。

| 并发实例 | 同时出流时长 | 每路平均接收帧率 | 崩溃或断流 |
| --- | ---: | ---: | --- |
| [4](4-instances/result.json) | 90.027 s | 29.92–29.95 FPS | 无 |
| [7](7-instances/result.json) | 90.157 s | 29.96–30.00 FPS | 无 |

7 实例的 [GPU 采样](7-instances/gpu.csv)记录到 GPU 3/4 显存峰值分别为 6,834/3,517 MiB，GPU 4 NVENC 利用率峰值为 41%。4 实例的 GPU 采样未完整记录，两轮均无有效的会话数采样。测试结束后的退出码来自脚本主动清理测试进程。

## 复跑

在已有可用 UE4Editor、信令服务依赖以及 `aiortc`、`websockets` 的环境中运行：

```bash
python3 scripts/test_cross_gpu_multi.py Saved/ScriptLogs/multi-instance-7-run 7 90
```

目标目录必须不存在。复跑脚本通过 `nvidia-smi --query-gpu` 将编码会话总数写入 `gpu.csv`；实例日志、配置与缓存保留在输出目录。
