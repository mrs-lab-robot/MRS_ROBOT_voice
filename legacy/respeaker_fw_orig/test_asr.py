#!/usr/bin/env python3
"""录音 10 秒并用 Vosk 中文模型识别，打印中间结果和最终文本"""
import json, os, re, subprocess, sys, time
import vosk

SECS = float(sys.argv[1]) if len(sys.argv) > 1 else 10.0
out = subprocess.run(["arecord","-l"], capture_output=True, text=True).stdout
card = None
for line in out.splitlines():
    if re.search(r"reSpeaker XVF3800", line, re.I):
        card = re.search(r"card (\d+):", line).group(1); break
if card is None: sys.exit("找不到 reSpeaker 声卡")

vosk.SetLogLevel(-1)
model = vosk.Model(os.path.expanduser("~/vosk/vosk-model-small-cn-0.22"))
rec = vosk.KaldiRecognizer(model, 16000)
rec.SetWords(True)

p = subprocess.Popen(["arecord","-D","plughw:%s,0"%card,"-c","1","-r","16000","-f","S16_LE","-t","raw","-q"],
                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
print("开始听 %.0f 秒，请说话..." % SECS, flush=True)
t0 = time.time()
while time.time() - t0 < SECS:
    data = p.stdout.read(4000)
    if not data: break
    if rec.AcceptWaveform(data):
        r = json.loads(rec.Result())
        if r.get("text"): print("  [句子] %s" % r["text"], flush=True)
    else:
        r = json.loads(rec.PartialResult())
        if r.get("partial"): print("  [实时] %s" % r["partial"], flush=True)
p.terminate(); p.wait()
print("最终: %s" % json.loads(rec.FinalResult()).get("text",""))
