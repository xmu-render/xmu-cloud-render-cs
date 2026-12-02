#!/usr/bin/env python3
"""Generate a standalone, implementation-only cross-GPU technical deck."""
from pathlib import Path

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.util import Inches, Pt

OUT = Path(__file__).resolve().parents[1] / 'reports/gpu3-render-gpu4-encode'
prs = Presentation()
prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
BG, PANEL, TEXT, ACCENT, MUTED = '101B2D', '192A40', 'EAF0F8', '47C7EF', '9FB3CD'


def text(s, x, y, w, h, content, size=22, color=TEXT, code=False):
    box = s.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    tf = box.text_frame
    tf.word_wrap = True
    for i, line in enumerate(content.split('\n')):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.text = line
        p.font.name = 'DejaVu Sans Mono' if code else 'Noto Sans CJK SC'
        p.font.size = Pt(size)
        p.font.color.rgb = RGBColor.from_string(color)
        p.space_after = Pt(8 if code else 15)
    return box


def slide(title, subtitle, source):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    s.background.fill.solid()
    s.background.fill.fore_color.rgb = RGBColor.from_string(BG)
    text(s, .65, .35, 12.1, .7, title, 30, ACCENT)
    text(s, .7, 1.12, 12, .65, subtitle, 15, MUTED)
    text(s, .7, 6.85, 11.8, .45, source, 10, MUTED)
    text(s, 12.1, 6.85, .6, .4, f'{len(prs.slides):02}', 12, ACCENT)
    return s


def columns(title, subtitle, body, code, source):
    s = slide(title, subtitle, source)
    text(s, .75, 1.95, 5.65, 4.65, body, 21)
    shape = s.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE,
        Inches(6.65), Inches(1.85), Inches(5.95), Inches(4.75))
    shape.fill.solid()
    shape.fill.fore_color.rgb = RGBColor.from_string(PANEL)
    shape.line.fill.background()
    text(s, 6.85, 2.08, 5.55, 4.3, code, 16, code=True)
    return s


def body(title, subtitle, content, source):
    s = slide(title, subtitle, source)
    text(s, .8, 1.95, 11.7, 4.65, content, 23)
    return s


body('GPU 3 渲染 / GPU 4 编码：实现结构',
     'UE4.27 · Linux · Vulkan → CUDA → NVENC → WebRTC',
     'GPU 3：Vulkan 渲染与原有 CUDA 外部显存导入\n'
     '主机：可复用 pinned DRAM，连接两个设备的 CUDA context\n'
     'GPU 4：独立 CUDA array 与 NVENC H.264 编码会话\n'
     '接入点：EncoderNVENC 输入缓冲层，不重写 WebRTC 发送链路\n'
     '实现性质：同步 D2H + H2D；不是 P2P，也不是跨卡零拷贝',
     '实现文件：NVENC_EncoderH264.cpp / .h；scripts/ue.sh')

columns('01 / 原链路与跨卡改造边界',
        '保持 Vulkan ↔ CUDA 同卡互操作；只在 NVENC 输入阶段分离设备',
        '原 CUDA context 根据 Vulkan 设备 UUID 创建，必须保留在渲染 GPU。\n'
        'GPU 3 的 CUDA array 不能直接当作 GPU 4 的本地输入资源。\n'
        '新增目标卡资源并复制像素，而不是只替换 NVENC context。',
        'GPU 3 Vulkan texture\n'
        '  -> exported memory FD\n'
        '  -> GPU 3 CUDA array\n'
        '  -> pinned host memory\n'
        '  -> GPU 4 CUDA array\n'
        '  -> GPU 4 NVENC\n'
        '  -> OnEncodedPacket\n'
        '  -> WebRTC',
        '原始互操作：PixelStreaming/Private/VideoCapturerContext.cpp')

columns('02 / 物理设备与 API 枚举编号映射',
        '输入编号采用 nvidia-smi；不直接假定 Vulkan / CUDA ordinal 与物理编号相同',
        '渲染卡：查询物理 GPU UUID，再匹配 vulkaninfo 的 deviceUUID。\n'
        '编码卡：查询 PCI Bus ID，交给 CUDA 查找目标设备。\n'
        '目标设备不可见或地址无效时失败，不自动改回同卡编码。',
        'RENDER_GPU=3\nENCODE_GPU=4\n\n'
        'GPU UUID -> Vulkan adapter\n'
        '-graphicsadapter=<adapter>\n\n'
        'PCI -> CUDA device\n'
        '-NVENCEncoderPCIBusID=\n'
        '  0000:98:00.0',
        '设备映射入口：scripts/ue.sh::configure_streaming_gpus()')

columns('03 / Vulkan 显存导入 CUDA',
        '沿用原插件：同一物理 GPU 上的共享显存，不是一次 CPU 像素复制',
        '创建可共享 Vulkan 纹理，通过 opaque FD 导出显存。\n'
        '在渲染卡 context 下导入 external memory，映射 mipmapped array。\n'
        '取得 mip 0 的 CUarray，作为跨卡复制的源资源。',
        'vkGetMemoryFdKHR(...)\n\n'
        'cuImportExternalMemory(...)\n\n'
        'cuExternalMemoryGetMapped\n'
        '  MipmappedArray(...)\n\n'
        'cuMipmappedArrayGetLevel(\n'
        '  &mappedArray, mipArray, 0)',
        'VideoCapturerContext.cpp::SetBackbufferTextureCUDAVulkan()')

columns('04 / 拆分渲染与编码上下文',
        '在 FVideoEncoderNVENC_H264::Setup() 中选择编码设备',
        'RenderDevice 保存输入帧工厂的原 CUDA context。\n'
        'cuCtxGetDevice 获取源设备；cuDeviceGetByPCIBusId 定位目标。\n'
        '设备不同时，通过现有 CUDA 模块取得目标 context。\n'
        '未指定新参数或源、目标相同时，继续使用原同卡路径。',
        '// Simplified setup\n'
        'RenderDevice = inputContext;\n'
        'EncoderDevice = inputContext;\n\n'
        'bCrossGPU = Source != Target;\n'
        'if (bCrossGPU)\n'
        '  EncoderDevice =\n'
        '    GetCudaContextForDevice(\n'
        '      Target);',
        'NVENC_EncoderH264.cpp::Setup()；右侧为逻辑简化示意')

columns('05 / 每个在途缓冲区的资源布局',
        'FInputOutput 增加目标 array 与锁页内存；不是所有帧共用一份中转资源',
        'InputTexture：GPU 3 上原始 CUDA array。\n'
        'TransferHost：跨 context 可用的 pinned host allocation。\n'
        'TransferArray：GPU 4 上创建的 CUDA array。\n'
        '沿用 ARGB 输入约定：4 通道、每通道 uint8；并非通用格式转换器。',
        'FInputOutput\n'
        '  InputTexture   // source\n'
        '  TransferHost   // pinned\n'
        '  TransferArray  // target\n'
        '  RegisteredInput\n'
        '  MappedInput\n'
        '  OutputBitstream\n\n'
        'HostBytes = W * H * 4',
        'NVENC_EncoderH264.h::FInputOutput；.cpp::RegisterInputTexture()')

columns('06 / 分配目标显存与 pinned DRAM',
        '资源分配在 GPU 4 context 下执行；随编码缓冲区复用',
        '目标 CUDA array 尺寸与输入帧一致。\n'
        'cuMemHostAlloc 使用 PORTABLE 标志，让两个 context 都可使用。\n'
        '分配失败返回错误并清理缓冲，不提交无效编码输入。',
        'Desc.Width = W;\n'
        'Desc.Height = H;\n'
        'Desc.Format =\n'
        '  CU_AD_FORMAT_UNSIGNED_INT8;\n'
        'Desc.NumChannels = 4;\n'
        'cuArrayCreate(&Array, &Desc);\n\n'
        'cuMemHostAlloc(&Host, W*H*4,\n'
        '  CU_MEMHOSTALLOC_PORTABLE);',
        'NVENC_EncoderH264.cpp::RegisterInputTexture()；代码为分配核心片段')

columns('07 / D2H：渲染卡 array → 主机',
        'CopyCrossGPU() 第一阶段；二维复制显式指定行宽与主机 pitch',
        '源类型为 CU_MEMORYTYPE_ARRAY，目标为 HOST。\n'
        'WidthInBytes = W × 4，Height = H，dstPitch = W × 4。\n'
        '切入 RenderDevice context 执行同步 cuMemcpy2D，完成后再上传。',
        'Copy.srcArray = InputTexture;\n'
        'Copy.dstHost = TransferHost;\n'
        'Copy.WidthInBytes = W * 4;\n'
        'Copy.dstPitch = W * 4;\n'
        'Copy.Height = H;\n\n'
        'cuCtxPushCurrent(renderCtx);\n'
        'result = cuMemcpy2D(&Copy);\n'
        'cuCtxPopCurrent(nullptr);',
        'NVENC_EncoderH264.cpp::CopyCrossGPU()；右侧省略 memoryType 等初始化')

columns('08 / H2D：主机 → 编码卡 array',
        '仅当 D2H 成功才执行第二阶段；目标资源属于 EncoderDevice',
        '源类型改为 HOST，目标改为 ARRAY。\n'
        'srcPitch = W × 4；目标使用 TransferArray。\n'
        '两次同步复制完成后才进入 NVENC 提交流程。\n'
        '当前未使用 cuMemcpy2DAsync、CUDA event 或复制重叠。',
        'Copy.srcHost = TransferHost;\n'
        'Copy.dstArray = TransferArray;\n'
        'Copy.WidthInBytes = W * 4;\n'
        'Copy.srcPitch = W * 4;\n'
        'Copy.Height = H;\n\n'
        'cuCtxPushCurrent(encodeCtx);\n'
        'result = cuMemcpy2D(&Copy);\n'
        'cuCtxPopCurrent(nullptr);',
        'NVENC_EncoderH264.cpp::CopyCrossGPU()；右侧省略 memoryType 等初始化')

columns('09 / 将 GPU 4 资源接入 NVENC',
        'NVENC 会话绑定 GPU 4 context；注册资源必须来自目标卡',
        'resourceType 保持 CUDAARRAY，bufferFormat 沿用 ARGB。\n'
        '跨卡模式把注册地址改为 TransferArray，不再注册源 array。\n'
        'H.264 输出仍进入原有 OnEncodedPacket 回调，保留帧时间戳和 WebRTC 链路。',
        'resourceToRegister =\n'
        '  Buffer.TransferArray;\n\n'
        'nvEncRegisterResource(...)\n'
        'nvEncMapInputResource(...)\n'
        'nvEncEncodePicture(...)\n'
        'nvEncLockBitstream(...)\n'
        'OnEncodedPacket(...)',
        'NVENC_EncoderH264.cpp::RegisterInputTexture() / Encode() / ProcessFramesFunc()')

body('10 / 缓冲区复用与释放顺序',
     '复用原有 IdleBuffers / PendingEncodes；新增跨卡资源随编码缓冲区存活',
     '① Obtain 源帧引用；按源纹理查找空闲编码缓冲。\n'
     '② 无可复用缓冲时分配资源；尺寸变化时销毁旧缓冲并重新创建。\n'
     '③ 每次取到缓冲后执行跨卡复制，再映射输入、提交编码队列。\n'
     '④ 输出处理后释放源帧引用，编码缓冲回到 IdleBuffers。\n'
     '⑤ 销毁时注销 NVENC 输入、处理输出资源，再释放目标 array / pinned DRAM。',
     'NVENC_EncoderH264.cpp::GetOrCreateBuffer() / ProcessFramesFunc() / DestroyBuffer()')

columns('11 / TaskB 读回与编码链路解耦',
        '原 TaskB 是独立诊断队列，不是当前跨卡编码的数据来源',
        'TaskB 使用 FRHIGPUTextureReadback 将纹理复制到 CPU TArray。\n'
        '其固定长度队列没有编码消费者，默认开启会造成重复读回。\n'
        '新增 RenderThreadSafe 控制变量，默认关闭；开启仅用于独立诊断。',
        'PixelStreaming.TaskBReadback\n'
        '  default: 0\n\n'
        'if (enabled)\n'
        '  ProcessCompletedReadbacks();\n\n'
        'if (enabled)\n'
        '  SubmitReadback(...);\n\n'
        '// NVENC does not use queue',
        'PixelStreaming/Private/VideoCapturer.cpp；右侧为调用示意')

body('12 / 同步边界与工程限制',
     '区分本次新增的传输保证与沿用原插件的同步机制',
     '跨卡阶段：D2H 完成 → H2D 完成 → NVENC 提交，使用同步 CUDA API。\n'
     '渲染阶段：Vulkan 写入与 CUDA 读取仍沿用原插件机制，本次未重构。\n'
     '格式边界：沿用现有 4 Bpp ARGB 路径，未增加 HDR / NV12 通用转换。\n'
     '性能边界：复制发生在输入缓冲获取路径，可能阻塞编码提交调用线程。\n'
     '资源边界：新增资源按缓冲复用，但 context 管理仍依赖原 CUDA 模块。',
     '实现边界：同步跨卡主机中转；不宣称异步流水、P2P 或跨卡外部显存直用')

body('13 / 数据量与可优化方向',
     '以下为像素有效负载计算，不是传输耗时或 PCIe 带宽实测',
     '720p：1280 × 720 × 4 = 3,686,400 B ≈ 3.52 MiB / 帧。\n'
     '30 FPS：D2H ≈ 105.5 MiB/s；H2D ≈ 105.5 MiB/s；合计约 211 MiB/s。\n'
     '4K / 30 FPS：两次复制合计约 1.85 GiB/s，尚未计入其他开销。\n'
     '优化方向：独立传输流水、CUDA stream/event、限定在途帧数与背压。\n'
     'P2P 需先检查拓扑与访问能力，不能假设两张 RTX 3090 一定可直传。',
     '计算：2 × Width × Height × 4 × FPS；优化项尚未在当前实现中启用')

OUT.mkdir(parents=True, exist_ok=True)
path = OUT / 'GPU3渲染_GPU4编码_纯技术细节.pptx'
prs.save(path)
print(path)
