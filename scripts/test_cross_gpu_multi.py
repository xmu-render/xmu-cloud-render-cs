#!/usr/bin/env python3
"""Run concurrent UE → NVENC → WebRTC decode tests against local signalling servers."""
import argparse
import asyncio
import json
import os
import re
import shlex
import socket
import subprocess
import time
import traceback
from pathlib import Path

import websockets
from aiortc import RTCPeerConnection, RTCSessionDescription, RTCRtpSender, RTCConfiguration
from aiortc.sdp import candidate_from_sdp


ROOT = Path(__file__).resolve().parents[1]
PRELOAD = Path(__file__).with_name('test_cross_gpu_localhost.js')
SIGNAL_DIR = ROOT / 'PixelStreamingInfrastructure-UE4.27/SignallingWebServer'
EDITOR = ROOT / 'UE4.27/Engine/Binaries/Linux/UE4Editor'


class Instance:
    def __init__(self, number, out, native_gpu=None):
        self.number = number
        self.native_gpu = native_gpu
        self.folder = out / f'instance-{number}'
        self.folder.mkdir()
        self.data = dict(instance=number, frames=0, max_frame_gap_s=0, errors=[])
        self.last_frame = None
        self.pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.tasks = []
        self.ue = self.server = None
        self.pc.on('track', self.on_track)

    def launch(self, sockets):
        http_port, streamer_port = [sock.getsockname()[1] for sock in sockets]
        self.player_url = f'ws://127.0.0.1:{http_port}'
        cfg = self.folder / 'signalling-config.json'
        cfg.write_text(json.dumps(dict(UseFrontend=False, UseMatchmaker=False,
            UseHTTPS=False, UseAuthentication=False, LogToFile=False, LogVerbose=False,
            HttpPort=http_port, StreamerPort=streamer_port, PublicIp='127.0.0.1')))
        for sock in sockets:
            sock.close()
        wrapper = self.folder / 'editor-wrapper.sh'
        settings = ['-unattended', '-nosound', '-ForceRes', f'-UserDir={self.folder / "user"}',
                    f'-abslog={self.folder / "unreal.log"}']
        if self.native_gpu is None:
            settings += ['-ResX=1280', '-ResY=720', '-ExecCmds=t.MaxFPS 30']
        else:
            settings += ['-ResX=1920', '-ResY=1080', '-ExecCmds=t.MaxFPS 60',
                         '-PixelStreamingWebRTCMaxFps=60', '-PixelStreamingUseBackBufferSize',
                         '-PixelStreamingWebRTCDegradationPreference=MAINTAIN_RESOLUTION']
        # ue.sh maps Vulkan by GPU UUID. Omit the encoder override for the stock same-device path.
        wrapper.write_text('#!/bin/bash\n' +
            ('args=()\nfor arg in "$@"; do\n  [[ "$arg" == -NVENCEncoderPCIBusID=* ]] || args+=("$arg")\ndone\n'
             if self.native_gpu is not None else 'args=("$@")\n') +
            f'exec {shlex.quote(str(EDITOR))} "${{args[@]}}" {shlex.join(settings)}\n')
        wrapper.chmod(0o755)
        with (self.folder / 'signalling.log').open('wb') as log:
            self.server = subprocess.Popen(['node', '-r', str(PRELOAD),
                'cirrus.js', '--configFile', str(cfg)], cwd=SIGNAL_DIR, stdout=log,
                stderr=subprocess.STDOUT)
        with (self.folder / 'launch.log').open('wb') as log:
            self.ue = subprocess.Popen(['bash', 'scripts/ue.sh', 'pixel-editor'],
                cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                env=dict(os.environ,
                    RENDER_GPU=str(self.native_gpu if self.native_gpu is not None else 3),
                    ENCODE_GPU=str(self.native_gpu if self.native_gpu is not None else 4),
                    XDG_CACHE_HOME=str(self.folder / 'cache'), UNREAL_EDITOR=str(wrapper),
                    PIXEL_STREAMING_URL=f'ws://127.0.0.1:{streamer_port}'))
        self.data['ue_pid'] = self.ue.pid

    def check_processes(self):
        for name, proc in [('UE', self.ue), ('signalling', self.server)]:
            if proc.poll() is not None:
                raise RuntimeError(f'{name} exited unexpectedly (code {proc.returncode})')

    def on_track(self, track):
        if track.kind == 'video':
            self.tasks.append(asyncio.create_task(self.decode(track)))

    async def decode(self, track):
        while True:
            frame = await track.recv()
            now = time.monotonic()
            if self.last_frame is None:
                self.data['resolution'] = [frame.width, frame.height]
            else:
                self.data['max_frame_gap_s'] = max(self.data['max_frame_gap_s'], now - self.last_frame)
            if self.native_gpu is not None and (frame.width, frame.height) != (1920, 1080):
                size = [frame.width, frame.height]
                if size not in self.data.setdefault('unexpected_resolutions', []):
                    self.data['unexpected_resolutions'].append(size)
            self.last_frame = now
            self.data['frames'] += 1

    async def connect(self):
        while 'Streamer connected' not in (self.folder / 'signalling.log').read_text(errors='replace'):
            self.check_processes()
            await asyncio.sleep(0.25)
        self.ws = await websockets.connect(self.player_url)
        video = self.pc.addTransceiver('video', direction='recvonly')
        video.setCodecPreferences([c for c in RTCRtpSender.getCapabilities('video').codecs
                                   if c.mimeType.lower() == 'video/h264'])
        self.pc.addTransceiver('audio', direction='recvonly')
        self.pc.createDataChannel('cirrus')
        await self.pc.setLocalDescription(await self.pc.createOffer())
        await self.ws.send(json.dumps(dict(type='offer', sdp=self.pc.localDescription.sdp)))
        self.tasks.append(asyncio.create_task(self.signal()))
        while self.last_frame is None:
            self.check_processes()
            self.check_tasks()
            await asyncio.sleep(0.1)
        print(f'Instance {self.number} (UE PID {self.ue.pid}) decoding video', flush=True)

    def check_tasks(self):
        for task in self.tasks:
            if task.done():
                task.result()
                raise RuntimeError('A WebRTC task ended unexpectedly')

    async def signal(self):
        async for raw in self.ws:
            msg = json.loads(raw)
            if msg['type'] == 'answer':
                await self.pc.setRemoteDescription(RTCSessionDescription(msg['sdp'], 'answer'))
            elif msg['type'] == 'iceCandidate':
                ice = msg['candidate']
                candidate = candidate_from_sdp(ice['candidate'].removeprefix('candidate:'))
                candidate.sdpMid = ice['sdpMid']
                candidate.sdpMLineIndex = ice['sdpMLineIndex']
                await self.pc.addIceCandidate(candidate)

    async def prepare(self):
        try:
            await asyncio.wait_for(self.connect(), timeout=150)
        except Exception as error:
            self.data['errors'].append(f'Startup: {type(error).__name__}: {error}')
            print(f'Instance {self.number}: {self.data["errors"][-1]}', flush=True)

    def capture_status(self):
        self.data['ue_exit_before_cleanup'] = self.ue.poll() if self.ue else None
        self.data['connection_state_before_cleanup'] = self.pc.connectionState
        log_file = self.folder / 'unreal.log'
        log = log_file.read_text(errors='replace') if log_file.exists() else ''
        self.data['device_binding_verified'] = 'render CUDA=3 encoder CUDA=4 PCI=0000:98:00.0' in log
        self.data['failure_log_lines'] = [line.strip() for line in log.splitlines() if re.search(
            r'Fatal error:|Critical error:|Assertion failed:|SIGSEGV|[Cc]aught signal|\[CrossGPU\] Transfer failed|LogEncoderNVENC: Error:', line)]

    async def cleanup(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if hasattr(self, 'ws'):
            await self.ws.close()
        await self.pc.close()
        for name, proc in [('ue', self.ue), ('signalling', self.server)]:
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    await asyncio.to_thread(proc.wait, 25)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    await asyncio.to_thread(proc.wait)
            if proc:
                self.data[f'{name}_exit_after_cleanup'] = proc.returncode


async def capture_gpu(out, gpu_ids='3,4', ramp=None):
    with (out / 'gpu.csv').open('w', buffering=1) as log:
        prefix = 'target_tasks,phase,' if ramp is not None else ''
        log.write(prefix + 'epoch,gpu,memory.used (MiB),utilization.gpu (%),utilization.encoder (%),encoder.sessions\n')
        while True:
            stage = f'{ramp["target"]},{ramp["phase"]},' if ramp is not None else ''
            proc = await asyncio.create_subprocess_exec('nvidia-smi', '-i', gpu_ids,
                '--query-gpu=index,memory.used,utilization.gpu,utilization.encoder,encoder.stats.sessionCount',
                '--format=csv,noheader,nounits', stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
            try:
                raw, error = await proc.communicate()
            except asyncio.CancelledError:
                if proc.returncode is None:
                    proc.kill()
                await proc.wait()
                raise
            if proc.returncode:
                raise RuntimeError(error.decode(errors='replace').strip() or raw.decode().strip())
            timestamp = time.time()
            for line in raw.decode().strip().splitlines():
                log.write(f'{stage}{timestamp:.3f},{line}\n')
            await asyncio.sleep(1)


async def main(out, count, seconds):
    out.mkdir(parents=True, exist_ok=False)
    instances = [Instance(number, out) for number in range(1, count + 1)]
    result = dict(instances=count, requested_seconds=seconds, simultaneous_seconds=0,
                  render_gpu=3, encode_gpu=4)
    ports = []
    gpu = asyncio.create_task(capture_gpu(out))
    try:
        for _ in range(2 * count):
            port = socket.socket()
            ports.append(port)
            port.bind(('127.0.0.1', 0))
        for index, instance in enumerate(instances):
            instance.launch(ports[2 * index:2 * index + 2])
        await asyncio.gather(*(instance.prepare() for instance in instances))
        ready = [i for i in instances if not i.data['errors']]
        baselines = {i.number: i.data['frames'] for i in ready}
        start = time.monotonic()
        print(f'{len(ready)}/{count} streaming; starting {seconds}s observation', flush=True)
        while ready and time.monotonic() - start < seconds:
            await asyncio.sleep(0.25)
            for i in ready:
                try:
                    i.check_processes()
                    i.check_tasks()
                    if i.pc.connectionState != 'connected' or time.monotonic() - i.last_frame > 5:
                        raise RuntimeError('WebRTC disconnected or no decoded frames for >5s')
                except Exception as error:
                    message = f'Observation: {type(error).__name__}: {error}'
                    if message not in i.data['errors']:
                        i.data['errors'].append(message)
            if len(ready) == count and not any(i.data['errors'] for i in ready):
                result['simultaneous_seconds'] = round(time.monotonic() - start, 3)
        elapsed = time.monotonic() - start
        for i in ready:
            i.data['observation_frames'] = i.data['frames'] - baselines[i.number]
            i.data['observation_fps'] = round(i.data['observation_frames'] / elapsed, 2)
    except Exception:
        result['harness_error'] = traceback.format_exc()
    finally:
        for port in ports:
            port.close()
        gpu.cancel()
        [gpu_error] = await asyncio.gather(gpu, return_exceptions=True)
        if isinstance(gpu_error, Exception):
            result['gpu_sampling_error'] = str(gpu_error)
        for i in instances:
            i.capture_status()
        await asyncio.gather(*(i.cleanup() for i in instances))
        result['results'] = [i.data for i in instances]
        result['passed'] = 'harness_error' not in result and result['simultaneous_seconds'] >= seconds and all(
            not i.data['errors'] and not i.data['failure_log_lines'] and i.data['device_binding_verified']
            and i.data['ue_exit_before_cleanup'] is None for i in instances)
        (out / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(json.dumps(result, indent=2), flush=True)
    return result['passed']


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('out', type=Path, help='Path to a new output directory')
    parser.add_argument('count', type=int, help='Number of concurrent UE instances')
    parser.add_argument('seconds', type=int, help='Observation time after the first frames')
    args = parser.parse_args()
    if args.count < 1 or args.seconds < 1:
        parser.error('count and seconds must be positive')
    raise SystemExit(0 if asyncio.run(main(args.out.resolve(), args.count, args.seconds)) else 1)
