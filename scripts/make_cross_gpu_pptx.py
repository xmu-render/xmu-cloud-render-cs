#!/usr/bin/env python3
"""Generate a Chinese presentation from measured smoke-test artifacts."""
import json
from pathlib import Path
from pptx import Presentation
from pptx.util import Inches, Pt
from pptx.dml.color import RGBColor

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'reports/gpu3-render-gpu4-encode'
data = json.loads((OUT / 'result.json').read_text())
prs = Presentation()
prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
BG, WHITE, BLUE = '101B2D', 'EAF0F8', '47C7EF'


def textbox(slide, x, y, w, h, text, size=24, color=WHITE):
    box = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    tf = box.text_frame
    tf.word_wrap = True
    for i, line in enumerate(text.split('\n')):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.text = line
        p.font.name = 'Noto Sans CJK SC'
        p.font.size = Pt(size)
        p.font.color.rgb = RGBColor.from_string(color)
        p.space_after = Pt(18)


def slide(title, body):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    s.background.fill.solid()
    s.background.fill.fore_color.rgb = RGBColor.from_string(BG)
    textbox(s, .7, .45, 12, .8, title, 32, BLUE)
    textbox(s, .8, 1.65, 11.7, 5.2, body)
    textbox(s, .8, 7.05, 12, .3, f'UE 4.27 · Pixel Streaming · 2026-11-16                       {len(prs.slides):02}', 11)
    return s


slide('GPU 3 渲染 · GPU 4 编码',
      '现有云渲染逻辑改造与实机测试\n'
      '目标：UE Vulkan 在 GPU 3 渲染，GPU 4 NVENC 输出 H.264\n'
      '编号约定：以 nvidia-smi 的零起始物理编号为准\n'
      f'端到端解码测试：{"通过" if data["passed"] else "未通过（详见测试记录）"}')
slide('为什么不能只改启动参数',
      '原流程：渲染纹理 → 同卡 CUDA 共享 → 同卡 NVENC → WebRTC\n'
      '已有 TaskB：异步读回 DRAM 队列，但没有跨卡编码消费者\n'
      '只改变 CUDA 上下文会把 GPU 3 资源错误地注册给 GPU 4\n'
      '本次实现：在编码缓冲区内完成跨设备传输，保留 WebRTC 回调链路')
slide('新数据链路：兼容优先的跨卡实现',
      'GPU 3 Vulkan 渲染 → 同卡 CUDA array\n'
      '→ 可复用 pinned DRAM → GPU 4 专属 CUDA array\n'
      '→ GPU 4 NVENC H.264 → WebRTC → 接收端真实解码\n'
      '每个在途缓冲区独立拥有中转资源；编码结束后才复用\n'
      '同步拷贝保证传输完成后才编码；当前不是 P2P / 零拷贝方案')
slide('设备绑定与代码改动',
      'scripts/ue.sh：默认 RENDER_GPU=3，ENCODE_GPU=4\n'
      '通过 UUID 将 nvidia-smi GPU 映射到 Vulkan adapter\n'
      '编码卡按 PCI Bus ID 绑定，避免 CUDA 可见设备重编号影响\n'
      'EncoderNVENC：分离渲染/编码上下文，分配、复制、释放跨卡缓冲\n'
      'TaskB 诊断读回默认关闭，避免重复读回和无消费者队列开销')
slide('实机环境与测试方法',
      '服务器：7 × NVIDIA GeForce RTX 3090；驱动 580.178.04\n'
      'GPU 3 PCI：0000:57:00.0；GPU 4 PCI：0000:98:00.0\n'
      'UE4Editor -game -RenderOffScreen；目标 1280×720 / 30 FPS\n'
      '本机独立信令端口 + aiortc H.264 接收器（不是模拟帧）\n'
      '保存 UE 日志、信令日志、SDP、GPU 采样和解码截图')
samples = {3: [], 4: []}
for sample in data.get('samples', []):
    for line in sample['csv'].splitlines():
        parts = line.split(',')
        try:
            idx, gpu, enc, mem = map(lambda x: float(x.strip()), parts)
            samples[int(idx)].append((gpu, enc, mem))
        except (ValueError, KeyError):
            pass
body = (f'结果：{"通过" if data["passed"] else "未通过"}；连接状态：{data.get("connection_state", "未知")}\n'
        f'真实解码帧数：{data["frames"]}；分辨率：{data.get("resolution", "未知")}\n'
        f'解码接收区间：{data.get("decode_span_s", 0):.2f} 秒；平均接收帧率：{data.get("fps", 0)} FPS\n')
for idx, rows in samples.items():
    if rows:
        body += f'GPU {idx}：GPU 利用率峰值 {max(r[0] for r in rows):.0f}% / NVENC 峰值 {max(r[1] for r in rows):.0f}% / 显存峰值 {max(r[2] for r in rows):.0f} MiB\n'
body += '说明：短时本机功能测试，不代表生产负载或网络时延评估。'
slide('测试结果：由 result.json 自动生成', body)
if (OUT / 'decoded-frame.png').exists():
    s = slide('端到端解码画面', '')
    s.shapes.add_picture(str(OUT / 'decoded-frame.png'), Inches(1.7), Inches(1.4), width=Inches(9.6))
slide('运行与复现',
      '构建：bash scripts/ue.sh build\n'
      '启动信令：bash scripts/ue.sh pixel-server\n'
      '启动渲染：bash scripts/ue.sh pixel-editor\n'
      '自动测试：python3 scripts/test_cross_gpu.py --seconds 40\n'
      '独立打包运行前必须重新 build / cook / package；旧包不会自动更新')
slide('限制与后续优化',
      '当前验证的是源码引擎 game 模式，不等同于独立打包版本验收\n'
      'DRAM 中转包含 D2H + H2D 同步拷贝，会增加带宽和处理时延\n'
      '720p BGRA 每帧约 3.52 MiB；30 FPS 双向有效负载约 211 MiB/s\n'
      '后续可评估异步流水、CUDA event 和 P2P（须先验证拓扑支持）\n'
      '仍需长稳、分辨率切换、多客户端和 WAN 延迟专项测试')
prs.save(OUT / 'GPU3渲染_GPU4编码_测试报告.pptx')
print(OUT / 'GPU3渲染_GPU4编码_测试报告.pptx')
