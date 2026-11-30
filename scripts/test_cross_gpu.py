#!/usr/bin/env python3
"""Real UE -> NVENC -> WebRTC decode smoke test; isolates its own processes/ports."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import time

import websockets
from aiortc import RTCPeerConnection, RTCSessionDescription, RTCRtpSender, RTCConfiguration
from aiortc.sdp import candidate_from_sdp

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'reports' / 'gpu3-render-gpu4-encode'


async def run(seconds):
    OUT.mkdir(parents=True, exist_ok=True)
    sockets = [socket.socket(), socket.socket()]
    for sock in sockets:
        sock.bind(('127.0.0.1', 0))
    http_port, streamer_port = [sock.getsockname()[1] for sock in sockets]
    for sock in sockets:
        sock.close()
    config = OUT / 'signalling-config.json'
    config.write_text(json.dumps(dict(UseFrontend=False, UseMatchmaker=False,
        UseHTTPS=False, UseAuthentication=False, LogToFile=False, LogVerbose=False,
        HttpPort=http_port, StreamerPort=streamer_port, PublicIp='127.0.0.1')))
    server_log = open(OUT / 'signalling.log', 'w')
    ue_log = open(OUT / 'launch.log', 'w')
    server = subprocess.Popen(['node', 'cirrus.js', '--configFile', str(config)],
        cwd=ROOT / 'PixelStreamingInfrastructure-UE4.27/SignallingWebServer',
        stdout=server_log, stderr=subprocess.STDOUT)
    ue = None
    pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    tasks = []
    result = dict(render_gpu=3, encode_gpu=4, frames=0, samples=[], errors=[])
    start = None

    @pc.on('track')
    def track_received(track):
        async def consume():
            nonlocal start
            if track.kind != 'video':
                return
            while True:
                frame = await track.recv()
                now = time.monotonic()
                if start is None:
                    start = now
                    frame.to_image().save(OUT / 'decoded-frame.png')
                result['frames'] += 1
                result['resolution'] = [frame.width, frame.height]
                result['decode_span_s'] = now - start
        tasks.append(asyncio.create_task(consume()))

    async def sample():
        while True:
            proc = await asyncio.create_subprocess_exec('nvidia-smi', '-i', '3,4',
                '--query-gpu=index,utilization.gpu,utilization.encoder,memory.used',
                '--format=csv,noheader,nounits', stdout=asyncio.subprocess.PIPE)
            output, _ = await proc.communicate()
            result['samples'].append(dict(t=time.time(), csv=output.decode().strip()))
            await asyncio.sleep(1)

    try:
        await asyncio.sleep(2)
        env = dict(os.environ, PIXEL_STREAMING_URL=f'ws://127.0.0.1:{streamer_port}')
        # Use the normal launcher and a wrapper to add bounded test settings.
        wrapper = OUT / 'editor-wrapper.sh'
        wrapper.write_text('#!/bin/bash\nexec "' + str(ROOT / 'UE4.27/Engine/Binaries/Linux/UE4Editor') +
            '" "$@" -unattended -nosound -ResX=1280 -ResY=720 -ForceRes -ExecCmds="t.MaxFPS 30" -abslog="' + str(OUT / 'unreal.log') + '"\n')
        wrapper.chmod(0o755)
        env['UNREAL_EDITOR'] = str(wrapper)
        ue = subprocess.Popen(['bash', 'scripts/ue.sh', 'pixel-editor'], cwd=ROOT,
            env=env, stdout=ue_log, stderr=subprocess.STDOUT)
        for _ in range(180):
            if ue.poll() is not None:
                raise RuntimeError(f'UE exited early: {ue.returncode}')
            if 'Streamer connected' in (OUT / 'signalling.log').read_text():
                break
            await asyncio.sleep(1)
        else:
            raise TimeoutError('UE signalling connection timed out')
        async with websockets.connect(f'ws://127.0.0.1:{http_port}') as ws:
            video = pc.addTransceiver('video', direction='recvonly')
            video.setCodecPreferences([c for c in RTCRtpSender.getCapabilities('video').codecs
                if c.mimeType.lower() == 'video/h264'])
            pc.addTransceiver('audio', direction='recvonly')
            pc.createDataChannel('cirrus')
            await pc.setLocalDescription(await pc.createOffer())
            (OUT / 'offer.sdp').write_text(pc.localDescription.sdp)
            await ws.send(json.dumps(dict(type='offer', sdp=pc.localDescription.sdp)))

            async def signal():
                async for raw in ws:
                    msg = json.loads(raw)
                    if msg['type'] == 'answer':
                        (OUT / 'answer.sdp').write_text(msg['sdp'])
                        await pc.setRemoteDescription(RTCSessionDescription(msg['sdp'], 'answer'))
                    elif msg['type'] == 'iceCandidate':
                        c = msg['candidate']
                        candidate = candidate_from_sdp(c['candidate'].removeprefix('candidate:'))
                        candidate.sdpMid = c['sdpMid']
                        candidate.sdpMLineIndex = c['sdpMLineIndex']
                        await pc.addIceCandidate(candidate)
            tasks.extend([asyncio.create_task(signal()), asyncio.create_task(sample())])
            await asyncio.sleep(seconds)
            result['connection_state'] = pc.connectionState
            result['fps'] = round((result['frames'] - 1) / max(result.get('decode_span_s', 0), 0.001), 2)
            result['passed'] = result['frames'] >= 60 and pc.connectionState == 'connected'
            gpu_samples = {3: [], 4: []}
            for sample in result['samples']:
                for line in sample['csv'].splitlines():
                    fields = [v.strip() for v in line.split(',')]
                    if len(fields) == 4:
                        gpu_samples[int(fields[0])].append(int(fields[2]))
            result['encoder_util_peak'] = {str(k): max(v, default=0) for k, v in gpu_samples.items()}
            log = (OUT / 'unreal.log').read_text()
            result['device_binding_verified'] = ('render CUDA=3 encoder CUDA=4 PCI=0000:98:00.0' in log)
            result['passed'] = (result['passed'] and result['device_binding_verified']
                and result['encoder_util_peak']['4'] > 0
                and result['encoder_util_peak']['3'] == 0
                and '[CrossGPU] Transfer failed' not in log)
    except Exception as exc:
        result['errors'].append(str(exc))
        result['passed'] = False
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await pc.close()
        for proc in (ue, server):
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    await asyncio.to_thread(proc.wait, 20)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    await asyncio.to_thread(proc.wait)
        server_log.close()
        ue_log.close()
        (OUT / 'result.json').write_text(json.dumps(result, indent=2))
    print(json.dumps({k: v for k, v in result.items() if k != 'samples'}, indent=2))
    return result['passed']


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--seconds', type=int, default=40)
    args = parser.parse_args()
    raise SystemExit(0 if asyncio.run(run(args.seconds)) else 1)
