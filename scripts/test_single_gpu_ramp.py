#!/usr/bin/env python3
"""Measure a cumulative ramp of native 1080p60 Pixel Streaming tasks on one GPU."""
import argparse
import asyncio
import csv
import json
import re
import socket
import subprocess
import time
from pathlib import Path

from test_cross_gpu_multi import Instance, capture_gpu


CRASH = re.compile(r'Fatal error:|Critical error:|Assertion failed:|SIGSEGV|Caught signal', re.I)
DEVICE_OOM = re.compile(r'VK_ERROR_OUT_OF_DEVICE_MEMORY|Out of video memory|Out of device memory', re.I)
ALLOCATION_ERROR = re.compile(r'Out of memory|OUT_OF_(?:HOST_)?MEMORY|NV_ENC_ERR_OUT_OF_MEMORY', re.I)


async def capture_frames(out, instances, ramp):
    previous = {}
    with (out / 'fps.csv').open('w', newline='', buffering=1) as file:
        writer = csv.writer(file, lineterminator='\n')
        writer.writerow(['target_tasks', 'phase', 'epoch', 'instance', 'decoded_frames_total',
                         'decoded_fps', 'ue_exit_code', 'webrtc_state'])
        while True:
            now = time.monotonic()
            for instance in instances:
                frames = instance.data['frames']
                last = previous.get(instance.number)
                fps = round((frames - last[1]) / (now - last[0]), 2) if last else None
                previous[instance.number] = (now, frames)
                writer.writerow([ramp['target'], ramp['phase'], f'{time.time():.3f}',
                                 instance.number, frames, fps, instance.ue.poll() if instance.ue else None,
                                 instance.pc.connectionState])
            await asyncio.sleep(1)


def classify(instance):
    instance.capture_status()
    log_path = instance.folder / 'unreal.log'
    log = log_path.read_text(errors='replace') if log_path.exists() else ''
    data = instance.data
    data['native_encoder_path'] = '-NVENCEncoderPCIBusID=' not in log and '[CrossGPU]' not in log
    data.pop('device_binding_verified')
    data['render_cuda_contexts'] = [int(gpu) for gpu in re.findall(r'Attempting to create CUDA context on GPU Device (\d+)', log)]
    data['crash_markers'] = [line for line in log.splitlines() if CRASH.search(line)]
    data['device_oom_markers'] = [line for line in log.splitlines() if DEVICE_OOM.search(line)]
    data['allocation_error_markers'] = [line for line in log.splitlines()
                                        if ALLOCATION_ERROR.search(line) and not DEVICE_OOM.search(line)]


def check_streams(instances, stage):
    for instance in instances:
        error = None
        try:
            instance.check_processes()
            if instance.last_frame is not None:
                instance.check_tasks()
                if instance.pc.connectionState != 'connected' or time.monotonic() - instance.last_frame > 5:
                    raise RuntimeError('WebRTC disconnected or no decoded video for >5 seconds')
        except Exception as exc:
            error = str(exc) or type(exc).__name__
        if error:
            stage['issues'][instance.number] = error


async def add_instance(out, number, gpu):
    instance = Instance(number, out, native_gpu=gpu)
    with socket.socket() as http, socket.socket() as streamer:
        http.bind(('127.0.0.1', 0))
        streamer.bind(('127.0.0.1', 0))
        instance.launch([http, streamer])
    return instance


async def run(out, gpu, count, seconds):
    baseline = subprocess.check_output(['nvidia-smi', '-i', str(gpu),
        '--query-gpu=name,pci.bus_id,memory.used,memory.total,encoder.stats.sessionCount,driver_version',
        '--format=csv,noheader,nounits'], text=True, timeout=10)
    name, pci, used, total, sessions, driver = [field.strip() for field in baseline.strip().split(',')]
    if int(sessions):
        raise RuntimeError(f'GPU {gpu} already has {sessions} NVENC sessions; select an idle GPU')
    out.mkdir(parents=True, exist_ok=False)
    instances = []
    ramp = dict(target=0, phase='baseline')
    result = dict(gpu=gpu, gpu_name=name, gpu_pci=pci, driver=driver,
                  baseline_memory_mib=int(used), total_memory_mib=int(total),
                  resolution=[1920, 1080], target_fps=60, requested_stages=count,
                  stage_seconds=seconds, stages=[])
    samplers = [asyncio.create_task(capture_gpu(out, str(gpu), ramp)),
                asyncio.create_task(capture_frames(out, instances, ramp))]
    try:
        await asyncio.sleep(1)
        for number in range(1, count + 1):
            stage = dict(target_tasks=number, issues={})
            result['stages'].append(stage)
            ramp.update(target=number, phase='startup')
            print(f'Stage {number}/{count}: starting UE task {number}', flush=True)
            instance = await add_instance(out, number, gpu)
            instances.append(instance)
            prepare = asyncio.create_task(instance.prepare())
            try:
                while not prepare.done():
                    check_streams(instances[:-1], stage)
                    await asyncio.wait({prepare}, timeout=0.25)
                await prepare
            finally:
                if not prepare.done():
                    prepare.cancel()
                    await asyncio.gather(prepare, return_exceptions=True)
            if instance.data['errors']:
                stage['issues'][number] = instance.data['errors'][-1]
            ramp['phase'] = 'observation'
            start = time.monotonic()
            starting_frames = [i.data['frames'] for i in instances]
            while time.monotonic() - start < seconds:
                check_streams(instances, stage)
                await asyncio.sleep(0.25)
            check_streams(instances, stage)
            elapsed = time.monotonic() - start
            stage['observation_seconds'] = round(elapsed, 3)
            stage['decoded_fps'] = [round((i.data['frames'] - before) / elapsed, 2)
                                    for i, before in zip(instances, starting_frames)]
            print(f'Stage {number}: {stage["decoded_fps"]} FPS; issues: {stage["issues"]}', flush=True)
    finally:
        ramp['phase'] = 'cleanup'
        try:
            for instance in instances:
                classify(instance)
        finally:
            await asyncio.gather(*(i.cleanup() for i in instances), return_exceptions=True)
            for sampler in samplers:
                sampler.cancel()
            result['sampling_errors'] = [str(exc) for exc in await asyncio.gather(*samplers, return_exceptions=True)
                                         if isinstance(exc, Exception)]
            result['instances'] = [i.data for i in instances]
            gpu_path = out / 'gpu.csv'
            if gpu_path.exists():
                with gpu_path.open(newline='') as file:
                    samples = list(csv.DictReader(file))
                for stage in result['stages']:
                    rows = [row for row in samples if int(row['target_tasks']) == stage['target_tasks']
                            and row['phase'] != 'cleanup']
                    observation = [row for row in rows if row['phase'] == 'observation']
                    for key, column, source in [
                        ('peak_memory_mib', 'memory.used (MiB)', rows),
                        ('peak_steady_memory_mib', 'memory.used (MiB)', observation),
                        ('peak_gpu_util_pct', 'utilization.gpu (%)', observation),
                        ('peak_encoder_util_pct', 'utilization.encoder (%)', observation),
                        ('peak_encoder_sessions', 'encoder.sessions', observation),
                    ]:
                        stage[key] = max((int(row[column]) for row in source if row[column].strip().isdigit()),
                                         default=None)
                    stage['observation_gpu_samples'] = len(observation)
            (out / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('out', type=Path, help='New directory for results and logs')
    parser.add_argument('--gpu', type=int, default=3)
    parser.add_argument('--count', type=int, default=6)
    parser.add_argument('--seconds', type=int, default=30, help='Observation seconds per stage')
    args = parser.parse_args()
    if args.gpu < 0 or args.count < 1 or args.seconds < 1:
        parser.error('Pass a nonnegative GPU index and positive count and seconds')
    asyncio.run(run(args.out.resolve(), args.gpu, args.count, args.seconds))
