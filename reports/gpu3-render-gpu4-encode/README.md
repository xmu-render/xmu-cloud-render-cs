# GPU 3 渲染 / GPU 4 NVENC 编码

## 改造

- GPU 编号采用 `nvidia-smi` 零起始物理编号。
- `scripts/ue.sh` 默认 `RENDER_GPU=3 ENCODE_GPU=4`，按 UUID 映射 Vulkan adapter，按 PCI Bus ID 选择编码设备。
- `EncoderNVENC` 保留 GPU 3 的纹理导入上下文，在 GPU 4 建立编码上下文；每个编码缓冲独立拥有 pinned host staging 和目标 CUDA array。
- 数据链路：GPU 3 Vulkan → GPU 3 CUDA array → pinned DRAM → GPU 4 CUDA array → GPU 4 NVENC → WebRTC。
- 同步 D2H/H2D 保证提交 NVENC 前数据可用。未实现 P2P、零拷贝或异步传输流水。
- 原 TaskB 额外读回默认关闭，可通过 `PixelStreaming.TaskBReadback 1` 开启独立诊断；跨卡编码不消费该诊断队列。
- 不指定 `-NVENCEncoderPCIBusID` 时保留原同卡行为；指定渲染卡本身时不分配跨卡中转资源。

## 构建和启动

```bash
bash scripts/ue.sh build
bash scripts/ue.sh pixel-server
# 另一个终端
RENDER_GPU=3 ENCODE_GPU=4 bash scripts/ue.sh pixel-editor
```

需要 `nvidia-smi`、`vulkaninfo` 和 Python 3.9+（启动脚本映射 UUID）。
本次实测使用 UE4Editor 的 `-game` 模式。旧独立游戏包不会随 Editor 模块重编译而更新；独立打包运行前需重新构建、cook、package。

## 自动测试和 PPTX

```bash
python3 -m pip install aiortc websockets python-pptx
python3 scripts/test_cross_gpu.py --seconds 40
python3 scripts/make_cross_gpu_pptx.py
```

测试使用独立临时端口，启动并清理自己的信令和 UE 进程，不停止已有服务。
H.264 接收端真实解码，保存首帧 PNG；每秒采样 GPU 3、4 的 GPU/NVENC 利用率和显存。
通过条件包括：连接成功、解码至少 60 帧、UE 日志设备绑定正确、GPU 4 NVENC 采样非零、GPU 3 NVENC 采样为零、没有跨卡传输失败。
共享服务器上若 GPU 3 同时有其他编码进程，最后一项利用率判据可能导致假阴性。

## 证据文件

- `result.json`：帧数、帧率、连接状态、设备绑定检查、GPU 原始采样。
- `unreal.log`：设备、NVENC 初始化和编码包日志。
- `launch.log`：物理 GPU 到 Vulkan adapter / PCI ID 的映射。
- `signalling.log`、`offer.sdp`、`answer.sdp`：实际协商记录。
- `decoded-frame.png`：真实 H.264 解码画面。
- `GPU3渲染_GPU4编码_测试报告.pptx`：由上述数据生成的中文汇报。
- 引擎构建日志：`Saved/ScriptLogs/cross-gpu-build-final.log`。

## 验证边界

这是本机 720p/30FPS 短时功能验收，不是生产稳定性、WAN 时延或性能提升证明。
接收端帧率不等于端到端时延。还需长稳、多客户端、动态分辨率、4K 和打包版本测试。
