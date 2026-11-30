"""I/O 노드 운전 콘솔 — 돌아가고 있는 I/O 노드(실보드·relay-only·--sim 모두)에 ZeroMQ 로 명령을 보내고 텔레메트리를 본다.
AI 노드 없이 사람이 터미널에서 밸브·펌프·운전허가를 직접 다루는 시운전 도구. 접속 중에는 하트비트를 계속 보내고(워치독),
종료·Ctrl+C 때 SAFE 를 보낸다.

  python -m cmysim.io_ctl --io-ip 127.0.0.1 status            텔레메트리 한 번
  python -m cmysim.io_ctl --io-ip 127.0.0.1 watch             1 초마다
  python -m cmysim.io_ctl --io-ip 127.0.0.1 shell             대화형 (아래 명령)
  python -m cmysim.io_ctl --io-ip 127.0.0.1 run script.txt    스크립트 실행 (한 줄에 한 명령, sleep N 가능)

shell / script 명령
  arm                      노드 무장 (RUN). 밸브·펌프 명령 전에 필요
  enable on|off            운전 허가 (펌프 Pause 접점)
  valve XV-101 open|close  솔레노이드
  pulse P-101 120          펄스 펌프 연속 운전 120 spm (0 = 정지)
  dose P-101 50 [120]      스트로크 50 회를 120 spm 으로 (I/O 노드가 세고 끝냄)
  prime P-101 30 [spm]     밸브 열기 + 허가 + dose 를 한 번에 (라인 채우기)
  wait P-101 [timeout]     dose 가 끝날 때까지 대기
  scale P-101 0.5          실시간 속도 배율 (0~1.5)
  hold P-101 on|off        일시 보류 / 재개
  stop P-101               이번 투입 취소
  stir 300                 교반기 rpm
  status | sleep 2 | safe | q
"""
from __future__ import annotations
import argparse, sys, threading, time

PUMPS = ("P-101", "P-102", "P-103", "P-104")
VALVE_OF = {"P-101": "XV-101", "P-102": "XV-102", "P-103": "XV-103", "P-104": "XV-104"}


def fmt_status(t: dict | None) -> str:
    if not t:
        return "(텔레메트리 없음 — I/O 노드가 켜져 있고 --io-ip/포트가 맞는지 확인)"
    lines = [f"t={t.get('t')} s  mode={t.get('mode')}  run_enable={'ON' if t.get('run_enable') else 'OFF'}  "
             f"p={t.get('pressure_bar')} bar  T={t.get('temp_C')} °C  pH={t.get('ph')}  est_V={t.get('est_volume_mL')} mL  alarms={t.get('alarms')}"]
    v = t.get("valves", {}); lines.append("valves: " + "  ".join(f"{k} {'열림' if o else '닫힘'}" for k, o in v.items()))
    for pid, p in (t.get("pumps") or {}).items():
        lines.append(f"{pid}: {p.get('mode','?'):6s} spm={p.get('spm')}  strokes={p.get('strokes')}  dosed={p.get('dosed_mL')} mL  "
                     f"{'DOSING 남은 ' + str(p.get('remaining')) if p.get('dosing') else 'idle'}  scale={p.get('scale')}  hold={p.get('hold')}")
    for pid, p in (t.get("pulse_pumps") or {}).items():
        if pid not in (t.get("pumps") or {}):
            lines.append(f"{pid}: pulse spm={p.get('spm')} strokes={p.get('strokes')} {'DOSING' if p.get('dosing') else 'idle'}")
    return "\n".join(lines)


class Console:
    """bus: send_cmd()/latest() 를 가진 객체 (ZmqBus('ai') 또는 시험용 nodes.Bus). tick: 시험에서 I/O 노드를 돌리는 콜백."""

    def __init__(self, bus, heartbeat=True, tick=None, out=print):
        self.bus, self.tick, self.out = bus, tick, out
        self._stop = threading.Event()
        self._hb = None
        if heartbeat:
            self._hb = threading.Thread(target=self._heartbeat, daemon=True); self._hb.start()

    def _heartbeat(self):
        while not self._stop.is_set():
            try:
                self.bus.send_cmd(dict(cmd="heartbeat", t=time.time()))
            except Exception:
                pass
            self._stop.wait(0.2)

    def close(self, safe=True):
        self._stop.set()
        if safe:
            try:
                self.bus.send_cmd(dict(cmd="safe"))
            except Exception:
                pass

    def _tick(self):
        """시험 모드(tick 콜백): 하트비트 스레드가 없으므로 틱마다 하트비트를 먼저 보낸다(워치독 1 s)."""
        if self.tick:
            if self._hb is None:
                self.bus.send_cmd(dict(cmd="heartbeat", t=time.time()))
            self.tick()

    def tele(self):
        self._tick()
        return self.bus.latest()

    def send(self, **msg):
        self.bus.send_cmd(msg)
        self._tick()

    def wait_dose(self, pid, timeout=600.0, poll=0.2):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            t = self.tele()
            p = (t or {}).get("pumps", {}).get(pid) or (t or {}).get("pulse_pumps", {}).get(pid)
            if p is not None and not p.get("dosing"):
                return True
            if (t or {}).get("mode") == "SAFE":
                self.out("⚠ I/O 노드가 SAFE 로 바뀌어 대기를 중단합니다"); return False
            time.sleep(poll) if not self.tick else None
            if self.tick and time.monotonic() - t0 > 5:   # 시험 모드에서는 틱으로만 진행
                return False
        self.out(f"⚠ {pid} 투입이 {timeout:.0f} s 안에 끝나지 않음"); return False

    def do(self, line: str) -> bool:
        """한 줄 실행. False 면 종료 요청."""
        w = line.strip().split()
        if not w or w[0].startswith("#"):
            return True
        c, a = w[0].lower(), w[1:]
        try:
            if c in ("q", "quit", "exit"):
                return False
            elif c == "status":
                self.out(fmt_status(self.tele()))
            elif c == "arm":
                self.send(cmd="arm"); self.out("arm → RUN")
            elif c == "enable":
                self.send(cmd="run_enable", on=(a[0].lower() in ("on", "1", "true"))); self.out(f"run_enable {a[0]}")
            elif c == "valve":
                self.send(cmd="valve", id=a[0].upper(), open=(a[1].lower() == "open")); self.out(f"{a[0].upper()} {a[1]}")
            elif c == "pulse":
                self.send(cmd="pulse_rate", id=a[0].upper(), spm=float(a[1])); self.out(f"{a[0].upper()} {a[1]} spm")
            elif c == "dose":
                spm = float(a[2]) if len(a) > 2 else 120.0
                self.send(cmd="pulse_dose", id=a[0].upper(), strokes=int(a[1]), spm=spm); self.out(f"{a[0].upper()} {a[1]} 스트로크 @ {spm:g} spm")
            elif c == "prime":
                pid = a[0].upper(); spm = float(a[2]) if len(a) > 2 else 120.0
                self.send(cmd="arm"); self.send(cmd="run_enable", on=True); self.send(cmd="valve", id=VALVE_OF[pid], open=True)
                self.send(cmd="pulse_dose", id=pid, strokes=int(a[1]), spm=spm); self.out(f"prime {pid}: {VALVE_OF[pid]} 열고 {a[1]} 스트로크 @ {spm:g} spm")
            elif c == "wait":
                ok = self.wait_dose(a[0].upper(), float(a[1]) if len(a) > 1 else 600.0); self.out("끝남" if ok else "미완료")
            elif c == "scale":
                self.send(cmd="rate_scale", id=a[0].upper(), factor=float(a[1]))
            elif c == "hold":
                self.send(cmd="hold", id=a[0].upper(), on=(a[1].lower() in ("on", "1", "true")))
            elif c == "stop":
                self.send(cmd="stop", id=a[0].upper())
            elif c == "stir":
                self.send(cmd="stirrer_rpm", rpm=float(a[0]))
            elif c == "safe":
                self.send(cmd="safe"); self.out("SAFE")
            elif c == "sleep":
                (time.sleep(float(a[0])) if not self.tick else [self._tick() for _ in range(int(float(a[0]) * 10))])
            elif c == "help":
                self.out(__doc__)
            else:
                self.out(f"모르는 명령: {c}  (help)")
        except (IndexError, ValueError, KeyError) as e:
            self.out(f"입력 오류: {line!r} → {e}")
        return True


def main(argv=None):
    ap = argparse.ArgumentParser(prog="io_ctl", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--io-ip", default="127.0.0.1"); ap.add_argument("--cmd-port", type=int, default=5555); ap.add_argument("--tele-port", type=int, default=5556)
    ap.add_argument("--no-safe", action="store_true", help="종료 때 SAFE 를 보내지 않음")
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("status"); sp.add_parser("watch"); sp.add_parser("shell")
    p = sp.add_parser("run"); p.add_argument("script")
    p = sp.add_parser("cmd"); p.add_argument("words", nargs="+", help='예: cmd valve XV-101 open')
    a = ap.parse_args(argv)
    from .zmq_bridge import ZmqBus
    bus = ZmqBus("ai", io_ip=a.io_ip, cmd_port=a.cmd_port, tele_port=a.tele_port)
    con = Console(bus, heartbeat=(a.cmd != "status"))
    time.sleep(0.5)
    try:
        if a.cmd == "status":
            print(fmt_status(con.tele()))
        elif a.cmd == "watch":
            while True:
                print("\033[2J\033[H" + fmt_status(con.tele())); time.sleep(1.0)
        elif a.cmd == "cmd":
            con.do(" ".join(a.words)); time.sleep(0.3); print(fmt_status(con.tele()))
        elif a.cmd == "run":
            for line in open(a.script, encoding="utf-8"):
                print(">", line.rstrip())
                if not con.do(line): break
            print(fmt_status(con.tele()))
        elif a.cmd == "shell":
            print("I/O 노드 콘솔. help 로 명령 목록, q 로 종료(SAFE).")
            while True:
                try:
                    line = input("io> ")
                except EOFError:
                    break
                if not con.do(line): break
    except KeyboardInterrupt:
        pass
    finally:
        con.close(safe=not a.no_safe and a.cmd != "status")
        if a.cmd != "status": print("종료: SAFE 전송")
    return 0


if __name__ == "__main__":
    sys.exit(main())
